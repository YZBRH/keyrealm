"""备份 / 恢复：导出为单个 JSON 文件，可选加密（默认）或明文。

- **加密导出**：敏感字段直接沿用库中密文（`data_encrypted`），全程不落明文，
  但只能用**同一主密码**导入。
- **明文导出**：敏感字段以明文写入文件（敏感，慎用），可在任意主密码的库上导入。

导入是**填充式**的：以当前库（本质是各插件的 `fields_schema`）为蓝本，把备份条目里的值
往这个蓝本里填。因此条目要满足三条才导得进去（不满足即整条判失败，见下）：

1. 插件**存在且启用**——缺插件或插件被禁用都不导（禁用即功能闸门关闭，导进去也用不了）；
2. 备份里的字段**都能在当前插件里找到**——多出未知字段说明两边同构性已经不成立，
   与其猜它的含义，不如让用户自己看一眼。**保留键例外**（`_proxy_mode` / `_proxy_id` /
   `_tls_version`，见 `preset_store.RESERVED_KEYS`）：它们是凭据数据的一部分、却不由任何
   manifest 字段声明，不豁免的话**每条经表单存过的凭据都会因 `_proxy_mode` 被判失败**；
3. 插件的**必填字段在备份里有着落**——备份里没有、且插件也没给默认值的必填项，
   填进去就是一条注定验证失败的凭据。反之，插件新增的**选填**字段一律留空，
   这正是「库扩增后新列留空」的落点。

判定失败的条目不会被写入，但会逐条记下原因，并落到 `data/logs/` 下两份文件：
完整导入日志（含成功条目，敏感值脱敏）与导入失败日志（仅失败条目，**含明文**，供人工比对）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from . import data_upgrades
from . import database as db
from . import plugin_manager
from . import preset_store
from . import proxy_store
from .crypto import decrypt, decrypt_dict, encrypt, encrypt_dict, mask_secret
from .logger import LOG_DIR

FORMAT = "credential-vault-backup"
VERSION = 3      # v3：MCP Token 不再单列（它现在是 settings 里的两条键，随 settings 段搬运）

# 不进 settings 段的键：
# - `schema_version` 是**结构**版本，跟着库走不合适；
# - `salt` / `verify_token` 归入 `vault` 段——**加密导出的可独立还原全靠它**：
#   没有 salt，即使原库丢了、主密码也对，也派生不出那把 key，密文永远是密文。
_SETTINGS_EXCLUDE = {"schema_version", "salt", "verify_token"}

# 「值本身是密文」的设置项：导出原样带；导入时要用**源 key** 解开、再用**当前 key** 重加密，
# 否则换库后这个值就是一段解不开的废密文。
_ENCRYPTED_SETTINGS = ("update_token",)

# v1 时代只备份这几个偏好键；v2 起 `settings` 段是全量，读取时仍兼容老文件的 `prefs`
_LEGACY_PREF_KEYS = ("verify_proxy", "global_proxy_id", "log_level", "close_action", "auto_lock_minutes")

# 返回给界面的失败条数上限（日志文件里是全量；IPC 载荷没必要跟着条目数一起涨）
_MAX_REPORTED_FAILURES = 200


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sensitive_keys(credential_type: str, schema: Optional[list] = None) -> set:
    """该类型声明为 sensitive 的字段名。``schema`` 由调用方缓存后传入，省去重复查库。"""
    if schema is None:
        record = db.get_plugin_by_type(credential_type)
        schema = (record or {}).get("fields_schema", [])
    return {f.get("key") for f in schema if isinstance(f, dict) and f.get("sensitive")}


def _dedupe_key(credential_type: str, data: dict, schema: Optional[list] = None) -> tuple:
    """一条凭据的「身份」，用于重复判定。

    默认取**敏感字段的值 + 目标字段**（主机 / 端点 / 项目等）——同一个密码用在不同主机上
    是两条独立凭据，不能当成重复跳过。敏感值为空的情况很常见（插件压根没有敏感字段，或
    这条凭据没填任何敏感字段），此时敏感身份是空集：要么所有条目都算重复（会丢数据），
    要么都不算（导入两次就翻一倍）。所以**拿不到敏感身份就退化为整条记录做身份**——
    完全相同才算重复，这正是「重复导入同一份备份不出双份」需要的语义。
    """
    sens = _sensitive_keys(credential_type, schema)
    if any(data.get(k) for k in sens):
        return plugin_manager.identity_key(credential_type, data, schema)
    return tuple(sorted(f"{k}={data[k]}" for k in data if data.get(k)))


def _field_visible(field: dict, values: dict) -> bool:
    """字段此刻该不该显示（manifest 的 ``show_if`` 条件显隐）。

    与前端 `frontend/src/utils/format.js` 的 `fieldVisible` 逐字同义——两边判据若不一致，
    会出现「表单里必填的字段导入时却不算数」这种对不上的怪事。
    条件形如 ``{"kind": "app"}`` 或 ``{"auth_mode": ["api_key", "chatgpt"]}``。
    """
    cond = field.get("show_if")
    if not isinstance(cond, dict) or not cond:
        return True
    for key, want in cond.items():
        allowed = want if isinstance(want, list) else [want]
        if not any(str(values.get(key, "") or "") == str(v) for v in allowed):
            return False
    return True


def _prepare_entry(schema: list, data: dict) -> tuple:
    """按当前插件的字段表规整一条备份数据，返回 ``(effective, errors)``。

    - 备份里有、字段表里没有的键 → 记错误（未知字段）；**保留键除外**（见下）；
    - 字段表里有、备份里没有的键 → 留空；**必填项**若带 default 则用 default 补上
      （插件后加的「模式选择」这类字段就是这种形态：备份里没有，但默认值让它依然可用）；
    - 补完默认值后再逐个核对必填项，仍为空的就是错误。

    ``effective`` 即使存在错误也照常返回，供失败日志把「原样 + 补过的默认值」一并打印。
    """
    keys = {f.get("key") for f in schema if f.get("key")}
    errors: list[str] = []

    # 保留键（代理 / TLS 版本）不是 manifest 字段，但确实属于凭据数据——从「未知字段」里豁免。
    unknown = sorted(k for k in data if k not in keys and k not in preset_store.RESERVED_KEYS)
    if unknown:
        errors.append("备份中的字段在当前插件中不存在：" + "、".join(unknown))

    effective = dict(data)
    # 两遍：先按字段表顺序补默认值（后面的字段可能依赖前面刚补上的值判 show_if），
    # 再统一核对必填。字段表通常一次就够，第二遍是给「条件字段也带默认值」留的余量。
    for _ in range(2):
        for f in schema:
            key = f.get("key")
            if not key or not f.get("required") or f.get("default") is None:
                continue
            if str(effective.get(key, "") or "").strip():
                continue
            if not _field_visible(f, effective):
                continue
            effective[key] = f["default"]

    missing = [
        f.get("label") or f.get("key")
        for f in schema
        if f.get("required")
        and _field_visible(f, effective)
        and not str(effective.get(f.get("key"), "") or "").strip()
    ]
    if missing:
        errors.append("缺少必填字段：" + "、".join(str(m) for m in missing))

    return effective, errors


_MISSING = object()


def _plugin_cached(credential_type: str, cache: dict) -> tuple:
    """按类型缓存 ``(plugin_record, fields_schema)``。

    导入一条凭据会多次需要同一张字段表（取敏感字段、填充默认值、去重身份、取值校验）。
    每次都走 ``db.get_plugin_by_type`` 等于**逐条**查库并重新 json 解析 manifest——大库
    几千条时这是纯粹的重复劳动。一次导入内插件表不会变，缓存到本次调用结束即可。
    """
    hit = cache.get(credential_type, _MISSING)
    if hit is _MISSING:
        record = db.get_plugin_by_type(credential_type)
        hit = (record, (record or {}).get("fields_schema") or [])
        cache[credential_type] = hit
    return hit


def _load_export_rows() -> list[tuple]:
    """导出用的凭据行（只取导出真正需要的列）。

    不复用 ``db.list_credentials()``：那条通用查询还会 JOIN 分组、解析 ``status_detail``，
    而导出一个字段都用不到它们。大库导出时这几步是按条数线性放大的纯浪费。
    返回 ``(id, name, credential_type, group_id, data_encrypted, data_plain)``，
    其中 ``data_plain`` 已解析为 dict。排序与 ``list_credentials`` 默认值一致（``updated_at DESC``）。
    """
    with db._lock:
        rows = db.get_conn().execute(
            "SELECT id, name, credential_type, group_id, data_encrypted, data_plain "
            "FROM credentials ORDER BY updated_at DESC"
        ).fetchall()
    # 直接用 sqlite3.Row 下标取列再转 tuple：比逐行 dict(row) 少一层拷贝，几千行时可见。
    return [
        (row[0], row[1], row[2], row[3], row[4], json.loads(row[5] or "{}"))
        for row in rows
    ]


def _fname_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _mask_value(value: Any) -> str:
    """完整日志里的字段值：敏感值走脱敏，其余照原样（它们本就以明文存在 data_plain 里）。"""
    return mask_secret(str(value))


def _write_import_logs(records: list[dict], *, encrypted: bool, source: str,
                       counts: dict) -> tuple:
    """写出完整导入日志与（有失败时的）失败日志，返回 ``(log_path, failed_log_path)``。

    日志是**普通文本文件**（与运行日志同目录），不用 logging：它是一次性的、条目化的审计记录，
    混进滚动日志只会把两者都搅浑。失败日志含明文，故以 0600 权限落盘。
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = _fname_stamp()
    log_path = LOG_DIR / f"import_{stamp}.log"
    failed_path = LOG_DIR / f"import_{stamp}_failed.log"

    head = [
        "Keyrealm 备份导入日志",
        f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"源文件：{source or '（未记录）'}",
        f"备份加密：{'是' if encrypted else '否'}",
        f"条目总数：{counts['total']}　成功：{counts['imported']}　"
        f"重复跳过：{counts['duplicate']}　失败：{counts['failed']}",
        "",
        "说明：本日志中敏感字段已脱敏（保留首尾少量字符用于辨识）。",
        "      需要明文比对请查看同目录下的导入失败日志。",
        "",
        "=" * 78,
        "",
    ]
    # 逐条写出而非先拼成一个大字符串：几万条时 join 出的整串本身就是几十 MB 的峰值内存。
    with open(log_path, "w", encoding="utf-8") as f:
        f.write("\n".join(head))
        f.write("\n")
        for rec in records:
            f.write(_render_record(rec, masked=True))
            f.write("\n")
    _restrict(log_path)

    if not counts["failed"]:
        return str(log_path), None

    failed_head = [
        "Keyrealm 备份导入失败日志",
        f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"源文件：{source or '（未记录）'}",
        f"失败条数：{counts['failed']}",
        "",
        "⚠ 本文件包含未脱敏的凭据明文，仅用于人工比对与手动处理，请勿外传，用后请删除。",
        "",
        "=" * 78,
        "",
    ]
    with open(failed_path, "w", encoding="utf-8") as f:
        f.write("\n".join(failed_head))
        f.write("\n")
        for rec in records:
            if rec["status"] != "failed":
                continue
            f.write(_render_record(rec, masked=False))
            f.write("\n")
    _restrict(failed_path)
    return str(log_path), str(failed_path)


def _restrict(path) -> None:
    """尽力把日志文件权限收成仅属主可读写（Windows 上 chmod 基本无效，忽略即可）。"""
    try:
        os.chmod(path, 0o600)
    except Exception:  # noqa: BLE001
        pass


def _render_record(rec: dict, *, masked: bool) -> str:
    lines = [f"[{rec['index']}] {rec['name'] or '（无名称）'}"
             f"　类型：{rec['credential_type'] or '（缺失）'}"
             f"　分组：{rec['group'] or '（未分组）'}"]
    lines.append(f"    结果：{_STATUS_TEXT.get(rec['status'], rec['status'])}")
    for reason in rec.get("reasons") or []:
        lines.append(f"    - {reason}")
    data = rec.get("data") or {}
    known_sensitive: Optional[set] = rec.get("sensitive")
    if data:
        lines.append("    字段：")
        for key in sorted(data):
            value = data[key]
            # 完整日志要脱敏；但「哪些字段算敏感」来自插件字段表——插件没装上就没有字段表，
            # 这时**一律脱敏**（拿不准就不要落明文，这正是失败日志存在的理由）。
            if masked and (known_sensitive is None or key in known_sensitive):
                shown = _mask_value(value)
            else:
                shown = str(value)
            lines.append(f"      {key} = {shown}")
    else:
        lines.append("    字段：（无）")
    lines.append("")
    return "\n".join(lines)


_STATUS_TEXT = {
    "imported": "已导入",
    "duplicate": "重复，已跳过",
    "failed": "导入失败",
}


def build_backup(
    key: bytes,
    scope: str = "all",
    encrypted: bool = True,
    credential_ids: Optional[list] = None,
) -> dict:
    """构建备份文档。

    - ``scope``：``'all'``（凭据 + 分组 + 偏好设置）/ ``'credentials'``（只有凭据）
    - ``credential_ids``：只导出这些凭据（``None`` = 全部）。**不影响** scope 的语义，
      所以「全部 + 选中若干」与「仅凭据 + 选中若干」的差别仍然只是分组/偏好设置。
    """
    group_rows = db.list_groups()
    groups = {g["id"]: g["name"] for g in group_rows}
    selected: Optional[set] = None
    if credential_ids is not None:
        selected = {int(cid) for cid in credential_ids}

    entries: list[dict] = []
    for cred_id, name, credential_type, group_id, data_encrypted, data_plain in _load_export_rows():
        if selected is not None and cred_id not in selected:
            continue
        entry: dict[str, Any] = {
            "source_id": cred_id,
            "name": name,
            "credential_type": credential_type,
            "group": groups.get(group_id),
            "data_plain": data_plain,
        }
        if encrypted:
            entry["data_encrypted"] = data_encrypted
        else:
            try:
                entry["data"] = decrypt_dict(key, data_encrypted)
            except Exception:
                entry["data"] = {}
        entries.append(entry)

    doc: dict[str, Any] = {
        "format": FORMAT,
        "version": VERSION,
        "created_at": _iso(),
        "scope": scope,
        "encrypted": bool(encrypted),
        "counts": {"credentials": len(entries)},
        "credentials": entries,
    }
    if selected is not None:
        doc["credential_ids"] = sorted(selected)
    # **KDF 材料**：加密导出（无论 scope）都要能独立还原——没有 salt 就无法派生源 key，
    # 跨保险库导入即便知道原主密码也解不开密文。明文导出不需要；scope=all 保持原有形态。
    if scope == "all" or encrypted:
        doc["vault"] = {
            "salt": db.get_setting("salt", ""),
            "verify_token": db.get_setting("verify_token", ""),
        }
    if scope == "all":
        doc["groups"] = [
            {"source_id": g["id"], "name": g["name"],
             "description": g.get("description", ""), "color": g.get("color", "#409EFF")}
            for g in group_rows
        ]
        # **全部设置**（除结构版本与上面归入 vault 的两项）——新增设置项会自动跟着走
        doc["settings"] = {k: v for k, v in db.all_settings().items() if k not in _SETTINGS_EXCLUDE}
        # 代理注册表与类别/插件默认设置。代理**带上 id**（导入侧据此把凭据/预设里引用的
        # `_proxy_id` 改写成本库的 id）；地址与名字照旧，便于人读。
        doc["proxies"] = [
            {"id": p["id"], "name": p["name"], "url": p["url"], "sort_order": p.get("sort_order", 0)}
            for p in db.list_proxies()
        ]
        doc["preset_defaults"] = [
            {"scope": r["scope"], "scope_key": r["scope_key"], "values": r.get("payload") or "{}"}
            for r in db.list_preset_defaults()
        ]
        doc["schedules"] = [_schedule_doc(s) for s in db.list_schedules()]
        doc["mcp_permissions"] = [
            {"tool_name": p["tool_name"], "enabled": bool(p["enabled"])}
            for p in db.list_mcp_permissions()
        ]
        # MCP Token 不再单独成段：它现在就是 settings 里的两条键（`mcp_token_hash` / 前缀），
        # 随下面的 settings 段一起搬运 —— 跨库还原后同一个 bearer token 继续可用。
        doc["plugins_disabled"] = plugin_manager.disabled_types()
    return doc


def _schedule_doc(s: dict) -> dict:
    """定时计划的可搬运表示（**不带** last_run_at / next_run_at——那两个是运行态派生值）。"""
    return {
        "source_id": s.get("id"),
        "name": s.get("name"),
        "trigger_type": s.get("trigger_type"),
        "trigger_args": s.get("trigger_args") or {},
        "target_scope": s.get("target_scope") or "all",
        "target_id": s.get("target_id"),
        "credential_ids": s.get("credential_ids") or [],
        "enabled": bool(s.get("enabled")),
    }


_INSERT_CREDENTIAL_SQL = """INSERT INTO credentials
    (name, credential_type, group_id, data_encrypted, data_plain, created_at, updated_at)
    VALUES (?,?,?,?,?,?,?)"""

# 导入按块批量落库而不是逐条 ``db.create_credential``：后者每条都要 commit 一次并回读整行
# （回读结果导入根本不使用）。几千条规模下 commit 的 I/O 与回读的 JSON 解析是主要开销。
_FLUSH_CHUNK = 1000


def _flush_credentials(pending: list[tuple], refs: list[dict]) -> None:
    """把累积的待插入行（单个事务）写入，随后清空列表。"""
    if not pending:
        return
    with db._lock:
        conn = db.get_conn()
        try:
            if refs:
                # 同一事务中逐行取真实 ID，不假设自增值连续。块内重复项共享引用。
                for row, ref in zip(pending, refs, strict=True):
                    ref["id"] = conn.execute(_INSERT_CREDENTIAL_SQL, row).lastrowid
            else:
                conn.executemany(_INSERT_CREDENTIAL_SQL, pending)
            conn.commit()
        except Exception:
            conn.rollback()      # 别把半截未提交事务留给后续操作
            raise
        finally:
            pending.clear()
            refs.clear()


def import_backup(key: bytes, doc: dict, dedupe: bool = True, source: str = "",
                  decrypt_key: Optional[bytes] = None,
                  proxy_override: Optional[dict] = None) -> dict:
    """把备份文档**填充式**导入当前库，返回统计与逐条失败原因。

    ``source`` 只用于日志抬头（记一下这份备份是从哪个文件来的），不影响导入逻辑。

    ``decrypt_key``：**解密这份文档用的 key**。缺省 = ``key``（当前库的 key，即同一保险库）。
    文档来自**别的保险库**（v2 起带 ``vault.salt``）时，调用方先用「原主密码 + 文档里的 salt」
    派生出源 key 传进来——这样密文解得开、再用当前库的 key 重新加密写回，跨库还原才成立。
    加密备份解不开时直接抛 ``ValueError`` 中止整个导入（说明拿错了密码/文件，逐条报失败没意义）。

    ``proxy_override``：给**这次导入的每一条凭据**统一指定出口（``_proxy_mode`` /
    ``_proxy_id`` 两个保留键；空 dict = 清掉条目自己的代理设置、回到跟随默认）。
    ``None`` = 保留备份条目各自携带的代理设置。
    """
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError("不是有效的 Keyrealm 备份文件")

    encrypted = bool(doc.get("encrypted"))
    src_key = decrypt_key or key                 # 解开文档里密文用的 key
    entries = doc.get("credentials") or []

    # 1) 分组：按名称补建
    created_groups = 0
    group_ids = {}
    name_to_id = {g["name"]: g["id"] for g in db.list_groups()}
    for g in doc.get("groups") or []:
        name = (g.get("name") or "").strip()
        if name and name not in name_to_id:
            ng = db.create_group(name, g.get("description", ""), g.get("color", "#409EFF"))
            name_to_id[name] = ng["id"]
            created_groups += 1
        if name and g.get("source_id") is not None:
            group_ids[str(g["source_id"])] = name_to_id[name]

    # 1.5) 代理注册表与默认设置（仅整库备份带这两个 section）
    #      代理 id 是 **UUID**，跨库稳定 —— 导入时**原样沿用源库 id**，凭据/预设里的引用便自动继续有效。
    #      （老备份里的自增整数 id 沿用不了：新表 id 是 TEXT，那类引用会解析成「未配置」并回落直连，
    #       运行时有 WARNING 点名。）
    created_proxies = 0
    known_ids = {p["id"] for p in db.list_proxies()}
    for item in doc.get("proxies") or []:
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        pid = str(item.get("id") or "").strip()
        if pid and pid in known_ids:
            continue
        # 有 id 就沿用（保证引用不断）；老备份没有 id 则现生成一个，引用只能靠用户重选
        db.create_proxy(str(item.get("name") or url), url, pid or None)
        if pid:
            known_ids.add(pid)
        created_proxies += 1

    for item in doc.get("preset_defaults") or []:
        scope = item.get("scope")
        scope_key = item.get("scope_key")
        if scope == "plugin" and scope_key:
            scope_key = data_upgrades.canonical_type(str(scope_key))
        if scope in ("category", "plugin") and scope_key:
            try:
                values = json.loads(item.get("values") or "{}")
            except Exception:
                continue
            if isinstance(values, dict):
                db.set_preset_defaults(scope, scope_key, values)

    # 2) 现有凭据的敏感值索引（去重）
    # 插件元数据 / 启用状态按类型缓存：一次导入内它们不会变（插件启停的恢复发生在凭据之后）。
    plugin_cache: dict[str, tuple] = {}
    enabled_cache: dict[str, bool] = {}

    existing: dict[str, dict] = {}
    track_ids = doc.get("scope") == "all" and bool(doc.get("schedules"))
    credential_refs = {}
    pending_refs = []
    if dedupe:
        # 只取判重和计划映射需要的列：不解析 data_plain / status_detail，也不 JOIN 分组。
        with db._lock:
            existing_rows = db.get_conn().execute(
                "SELECT id, credential_type, data_encrypted FROM credentials ORDER BY id"
            ).fetchall()
        for cred in existing_rows:
            ct = cred["credential_type"]
            _, schema = _plugin_cached(ct, plugin_cache)
            try:
                data = decrypt_dict(key, cred["data_encrypted"])
            except Exception:
                continue
            existing.setdefault(ct, {}).setdefault(_dedupe_key(ct, data, schema), {"id": cred["id"]})

    imported = skipped_plugin = skipped_dup = failed = 0
    records: list[dict] = []
    pending: list[tuple] = []          # 待批量落库的行（见 _flush_credentials）
    now = _iso()

    for idx, row in enumerate(entries, start=1):
        if not isinstance(row, dict):
            continue
        ct = data_upgrades.canonical_type(str(row.get("credential_type") or ""))
        rec: dict[str, Any] = {
            "index": idx,
            "name": str(row.get("name") or ""),
            "credential_type": ct,
            "group": str(row.get("group") or ""),
            "status": "failed",
            "reasons": [],
            "data": {},
            # None = 该条目还没走到字段表（插件缺失/禁用），此时脱敏按「全都敏感」处理
            "sensitive": None,
        }
        records.append(rec)

        # 取明文：加密备份用主密码解。解不开说明密码不对，整体中止。
        decoded = None
        reuse_blob = False
        if encrypted:
            blob = row.get("data_encrypted")
            if not blob:
                rec["reasons"].append("备份条目缺少加密数据（data_encrypted）")
                failed += 1
                continue
            try:
                data = decrypt_dict(src_key, blob)
            except Exception:
                # 已判定成功、还没落库的行先落盘，保持「出错前的数据已经导入」的既有语义。
                _flush_credentials(pending, pending_refs)
                raise ValueError("备份是加密的，且与提供的密码不匹配，无法导入")
            decoded = data
            reuse_blob = True
        else:
            data = row.get("data") or {}
        rec["data"] = data

        # 填充式导入的蓝本 = 当前插件。插件不认识这条凭据，就无从谈「往哪儿填」。
        plugin, schema = _plugin_cached(ct, plugin_cache)
        if not plugin:
            rec["reasons"].append(f"插件未安装：{ct}")
            skipped_plugin += 1
            failed += 1
            continue
        if ct not in enabled_cache:
            enabled_cache[ct] = plugin_manager.is_plugin_enabled(ct)
        if not enabled_cache[ct]:
            rec["reasons"].append(f"插件已禁用：{plugin.get('name') or ct}（{ct}）")
            skipped_plugin += 1
            failed += 1
            continue

        rec["sensitive"] = {f["key"] for f in schema if f.get("sensitive")}
        # 老格式 → 当前格式（一次性数据升级，规则见 backend/data_upgrades.py）：
        # 先升级再校验，于是导入进来的旧备份直接就是当前格式，插件无需做双格式兼容。
        data = data_upgrades.upgrade_credential(ct, data or {})
        if proxy_override is not None:
            # 导入方可统一指定出口：先清掉条目自带的代理键，再写入覆盖值（空 dict = 清空）
            data = dict(data)
            data.pop(proxy_store.KEY_MODE, None)
            data.pop(proxy_store.KEY_ID, None)
            data.update(proxy_override)
        effective, errors = _prepare_entry(schema, data)
        rec["data"] = effective
        if errors:
            rec["reasons"].extend(errors)
            failed += 1
            continue

        # 字段表形状之外再做一遍取值校验（select 选项 / number 类型）。
        # 未知字段已由 _prepare_entry 报过，这里不重复检查。
        value_errors = plugin_manager.validate_field_values(ct, effective, check_unknown=False)
        if value_errors:
            rec["reasons"].extend(value_errors)
            failed += 1
            continue

        values = _dedupe_key(ct, effective, schema)
        ref = existing.get(ct, {}).get(values) if dedupe and values else None
        if track_ids and row.get("source_id") is not None:
            credential_refs[str(row["source_id"])] = ref if ref is not None else rec
        if ref is not None:
            rec["status"] = "duplicate"
            skipped_dup += 1
            continue

        # 加密导出且数据原样未变（同一把 key、没有统一代理覆盖、升级与默认值都没改动）时
        # 直接复用原密文：解密只是为了判重与校验，再用同一把 key 重新加密一遍没有意义。
        # 跨库导入（src_key != key）或数据确实变了，才必须用当前库的 key 重加密。
        if reuse_blob and effective == decoded and src_key == key and proxy_override is None:
            data_encrypted = blob
        else:
            data_encrypted = encrypt_dict(key, effective)
        pending.append((
            row.get("name") or "（导入）",
            ct,
            name_to_id.get(row.get("group") or ""),
            data_encrypted,
            json.dumps({k: v for k, v in effective.items() if k not in rec["sensitive"]},
                       ensure_ascii=False),
            now, now,
        ))
        if track_ids:
            pending_refs.append(rec)
        if len(pending) >= _FLUSH_CHUNK:
            _flush_credentials(pending, pending_refs)
        if dedupe and values:
            existing.setdefault(ct, {})[values] = rec
        rec["status"] = "imported"
        imported += 1

    # 剩余待落库的行一次写完（正常路径的收尾；异常路径已在抛出前落过盘）
    _flush_credentials(pending, pending_refs)

    # 3) 设置 / 定时计划 / MCP / 插件启停（仅整库范围）
    restored = {"settings": 0, "schedules": 0, "mcp_permissions": 0,
                "plugins_disabled": 0}
    schedule_warnings = []
    if doc.get("scope") == "all":
        restored["settings"] = _import_settings(doc, src_key, key)
        restored["schedules"] = _import_schedules(
            doc, group_ids, {k: v["id"] for k, v in credential_refs.items()}, schedule_warnings)
        restored["mcp_permissions"] = _import_mcp_permissions(doc)
        restored["plugins_disabled"] = _import_plugins_disabled(doc)

    # 4) 落两份日志（无论成败都写完整日志；有失败才多写一份含明文的）
    counts = {
        "total": len(records),
        "imported": imported,
        "duplicate": skipped_dup,
        "failed": failed,
    }
    try:
        log_file, failed_log_file = _write_import_logs(
            records, encrypted=encrypted, source=source, counts=counts
        )
    except Exception as exc:  # noqa: BLE001 - 日志写不出来不该让已入库的数据「白导」
        log_file, failed_log_file = "", ""
        counts["log_error"] = f"导入日志写入失败：{exc}"

    failed_items = [
        {"name": r["name"], "credential_type": r["credential_type"], "reason": "；".join(r["reasons"])}
        for r in records
        if r["status"] == "failed"
    ]

    return {
        "ok": True,
        "encrypted": encrypted,
        "imported": imported,
        # 保持旧键名与旧含义（因插件缺失而没导进去的条数），现在把「插件已禁用」也算进来
        "skipped_plugin": skipped_plugin,
        "skipped_duplicate": skipped_dup,
        "failed_count": failed,
        "failed": failed_items[:_MAX_REPORTED_FAILURES],
        "failed_truncated": max(0, len(failed_items) - _MAX_REPORTED_FAILURES),
        "created_groups": created_groups,
        "created_proxies": created_proxies,
        "restored": restored,
        "skipped_schedules": len(schedule_warnings),
        "schedule_warnings": schedule_warnings[:_MAX_REPORTED_FAILURES],
        "log_error": counts.get("log_error", ""),
        "log_file": log_file,
        "failed_log_file": failed_log_file,
    }


# ── 整库档的其余 section 恢复（v2）──────────────────────────

def _import_settings(doc: dict, src_key: bytes, key: bytes) -> int:
    """恢复设置项。v2 用 `settings`（**全量**）；v1 老文件只有 `prefs`（少数几个）。"""
    settings = doc.get("settings") if isinstance(doc.get("settings"), dict) else None
    if settings is None:                       # v1 兼容
        prefs = doc.get("prefs") if isinstance(doc.get("prefs"), dict) else {}
        settings = {k: prefs.get(k, "") for k in _LEGACY_PREF_KEYS if k in prefs}
    count = 0
    for k, v in settings.items():
        k = str(k)
        if k in _SETTINGS_EXCLUDE:
            continue                           # 结构版本 / KDF 材料：**绝不覆盖**当前库
        value = str(v if v is not None else "")
        if k in _ENCRYPTED_SETTINGS:
            # 值是密文：先按源 key 解、再按当前 key 重加密，换库后才用得了。
            # 注意这些设置项存的是**原始字符串**的密文（不是 encrypt_dict 的 JSON），故用 decrypt/encrypt。
            try:
                value = encrypt(key, decrypt(src_key, value))
            except Exception:
                continue                       # 解不开就跳过，别塞一段废密文进去
        db.set_setting(k, value)
        count += 1
    return count


def _import_schedules(doc: dict, group_ids=None, credential_ids=None, warnings=None) -> int:
    """恢复定时计划（同名视为已有，不重复建）。"""
    existing = {s.get("name") or "" for s in db.list_schedules()}
    count = 0
    for s in doc.get("schedules") or []:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        if not name or name in existing:
            continue
        target_scope = str(s.get("target_scope") or "all")
        target_id = s.get("target_id")
        # 旧备份没有源 ID，不能假定目标库的同号记录是同一对象。
        ids = s.get("credential_ids") or []
        try:
            if target_scope == "group":
                target_id = (group_ids or {})[str(target_id)]
            if not isinstance(ids, list) or (target_scope == "credentials" and not ids):
                raise ValueError("凭据列表为空或格式不正确")
            ids = list(dict.fromkeys((credential_ids or {})[str(i)] for i in ids))
        except (KeyError, ValueError) as exc:
            if warnings is not None:
                warnings.append(f"计划「{name}」跳过：分组或凭据无法映射（{exc}）")
            continue
        if target_scope == "type" and target_id not in (None, ""):
            target_id = data_upgrades.canonical_type(str(target_id))
        try:
            created = db.create_schedule(
                name=name,
                trigger_type=str(s.get("trigger_type") or "cron"),
                trigger_args=s.get("trigger_args") or {},
                target_scope=target_scope,
                target_id=target_id,
                credential_ids=ids,
            )
            if not s.get("enabled", True):
                db.update_schedule(created["id"], enabled=0)
            existing.add(name)
            count += 1
        except Exception:  # noqa: BLE001
            if warnings is not None:
                warnings.append(f"计划「{name}」恢复失败")
            continue

    return count


def _import_mcp_permissions(doc: dict) -> int:
    count = 0
    for p in doc.get("mcp_permissions") or []:
        name = str((p or {}).get("tool_name") or "").strip()
        if not name:
            continue
        try:
            db.set_mcp_permission(name, bool(p.get("enabled")))
            count += 1
        except Exception:  # noqa: BLE001
            continue
    return count

def _import_plugins_disabled(doc: dict) -> int:
    types = doc.get("plugins_disabled")
    if not isinstance(types, list):
        return 0
    types = [data_upgrades.canonical_type(str(t)) for t in types]
    try:
        plugin_manager.set_disabled(types)
    except Exception:  # noqa: BLE001
        return 0
    return len(types)


def read_backup_file(path: str) -> Optional[dict]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_backup_file(path: str, doc: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
