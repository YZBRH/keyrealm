"""Cloudflare API Token / Global API Key 验证插件（plugins/cloud/ 类别下的独立子插件）。

自带全部实现：支持 token 与 global 两种认证模式，调用只读的
/user 或 /user/tokens/verify 接口，不产生任何资源变更。
仅从框架层 backend.plugin_sdk 复用通用工具。

操作（凭据完整时提供）：
- ``list_zones``（列表）站点列表，行内可下钻 ``list_dns_records``（DNS 记录）
  或打开 ``set_dns_record``（新增记录）并自动带站点；
- ``list_dns_records``（列表）指定站点的 DNS 记录，行内 ``set_dns_record``（修改记录）；
- ``set_dns_record``（表单，写操作）记录 ID 留空 = 新增，填写 = 修改该记录。

参考文档：https://developers.cloudflare.com/api/resources/user/subresources/tokens/methods/verify/
参考文档：https://developers.cloudflare.com/api/resources/user/methods/get/
"""
from __future__ import annotations

import re
from typing import Any, Optional

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, make_client, safe_json

# Cloudflare API 基地址
API_BASE = "https://api.cloudflare.com/client/v4"

# ``errors[].code`` 中明确表示「凭据无效 / 认证失败」的业务码（不是权限不足）：
#   1000  Invalid API Token
#   10000 Authentication error
#   6003  Invalid request headers（认证头缺失或格式错误）
#   9103  Unknown X-Auth-Key or X-Auth-Email
# 只有这些码（或 success:false 的可解析 JSON）才允许判 invalid；其余 401/403 归为
# 无法确认（WAF / 反向代理常见的空体或 HTML 响应）。
_INVALID_CREDENTIAL_CODES = frozenset({"1000", "10000", "6003", "9103"})


def _field(data: dict, key: str) -> str:
    """安全取值：转字符串并去首尾空白。"""
    value = (data or {}).get(key)
    if value is None:
        return ""
    return str(value).strip()


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def _error_codes(payload: dict) -> set:
    """提取响应 ``errors[].code``（统一转成字符串），用于识别明确的凭据错误码。"""
    codes = set()
    errors = payload.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict) and item.get("code") is not None:
                codes.add(str(item["code"]).strip())
    return codes


def _invalid(payload: dict) -> VerifyResult:
    """可解析 JSON 明确否定凭据时构造 invalid 结果。"""
    errors = payload.get("errors")
    detail = ""
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        detail = str(errors[0].get("message") or "").strip()
    message = "凭证无效" if not detail else f"凭证无效: {detail}"
    return VerifyResult(status="invalid", message=message)


def _use_global(data: dict) -> Optional[bool]:
    """判定凭据模式：True=Global API Key，False=API Token，None=未提供可用凭据。

    显式 auth_mode 优先；未选择时按已填字段推断。
    """
    auth_mode = _field(data, "auth_mode").lower()
    api_token = _field(data, "api_token")
    email = _field(data, "email")
    global_key = _field(data, "global_api_key")

    if auth_mode == "global":
        return True
    if auth_mode == "token":
        return False
    if api_token:
        return False
    if email and global_key:
        return True
    return None


def validate(data):
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]
    errors: list[str] = []

    use_global = _use_global(data)
    if use_global is None:
        errors.append("请选择认证方式，并填写对应的凭据（API Token，或 Email + Global API Key）")
    elif use_global:
        if not _field(data, "email"):
            errors.append("Global API Key 模式下 Email 不能为空")
        if not _field(data, "global_api_key"):
            errors.append("Global API Key 模式下 Global API Key 不能为空")
    elif not _field(data, "api_token"):
        errors.append("API Token 模式下 API Token 不能为空")

    return errors


@guarded
def verify(data):
    use_global = _use_global(data)
    if use_global is None:
        return VerifyResult(
            status="invalid",
            message="未提供可用的 Cloudflare 凭据（需要 API Token，或 Email + Global API Key）",
        )

    if use_global:
        email = _field(data, "email")
        global_key = _field(data, "global_api_key")
        if not email or not global_key:
            return VerifyResult(
                status="invalid", message="Global API Key 模式需要同时填写 Email 与 Global API Key"
            )
        url = f"{API_BASE}/user"
        headers = {"X-Auth-Email": email, "X-Auth-Key": global_key}
        mode = "global"
    else:
        api_token = _field(data, "api_token")
        if not api_token:
            return VerifyResult(status="invalid", message="API Token 模式下 API Token 不能为空")
        url = f"{API_BASE}/user/tokens/verify"
        headers = {"Authorization": f"Bearer {api_token}"}
        mode = "token"

    with make_client() as client:
        resp = client.get(url, headers=headers)

    status = resp.status_code
    payload = safe_json(resp)
    parsed = payload is not None
    if parsed:
        success = payload.get("success")
        result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    else:
        success = None
        result = {}

    # 5xx 是网关/上游故障：success:false / 401 / 403 都不据此判 invalid
    if status >= 500:
        return _unconfirmed(status, body_snippet(resp))

    # success:true 必须同时是 2xx 且 result 为可解析对象；200 HTML / {} 不可信
    if success is True and 200 <= status < 300 and result:
        # token 模式下只回 token 的 id：Token 是否有效已经由列表的「状态」列表达，
        # 附加信息里再重复一遍 status 属于冗余，故不再输出 token_status。
        info: dict[str, Any] = {}
        if mode == "token":
            if result.get("id"):
                info["token_id"] = result["id"]
        else:
            if result.get("email"):
                info["email"] = result["email"]
            if result.get("id"):
                info["user_id"] = result["id"]
        return VerifyResult(status="valid", message="凭证有效", account_info=info or None)

    # 只有可解析 JSON 才谈得上「凭据无效」：
    # - success:false 是业务层明确否定；
    # - 或命中明确表示凭据无效 / 认证失败的业务码。
    # 空体 / HTML 的 401/403 通常来自 WAF / 反向代理，不能据此否定凭据。
    if parsed:
        if success is False or _error_codes(payload) & _INVALID_CREDENTIAL_CODES:
            return _invalid(payload)

    return _unconfirmed(status, body_snippet(resp))


# ── 可选操作：站点 / DNS 记录（查询只读，记录维护为写操作）──

class _ActionError(Exception):
    """操作边界内可预期的失败：消息直接反馈给用户（调用前已做密钥净化）。"""


def _cf_headers(data: dict) -> Optional[dict]:
    """按凭据模式构造认证头；凭据不完整时返回 None（绝不回显密钥）。"""
    use_global = _use_global(data)
    if use_global is None:
        return None
    if use_global:
        email = _field(data, "email")
        global_key = _field(data, "global_api_key")
        if not email or not global_key:
            return None
        return {"X-Auth-Email": email, "X-Auth-Key": global_key}
    api_token = _field(data, "api_token")
    if not api_token:
        return None
    return {"Authorization": f"Bearer {api_token}"}


def _secrets(data: dict) -> tuple[str, ...]:
    """本凭据中的全部秘密字段，用于错误文本净化。"""
    return (_field(data, "api_token"), _field(data, "global_api_key"))


def _redact(text: str, *secrets: str) -> str:
    """把可能出现在接口返回中的密钥替换掉，任何路径都不回显凭据。

    只替换长度 ≥ 6 的密钥：与 backend/api.py 的净化口径一致，否则短密钥
    会把域名、记录值里的常见字符整片打码成 ``***``。
    """
    for secret in secrets:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "***")
    return text


def _api_error(payload: dict, status: int) -> str:
    """从 Cloudflare 响应提取错误描述（只取 message，不带请求 URL）。"""
    errors = payload.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        detail = str(errors[0].get("message") or "").strip()
        if detail:
            return detail
    return f"HTTP {status}"


def _is_zone_id(value: str) -> bool:
    """Cloudflare Zone ID 为 32 位十六进制串，可据此省掉一次名称解析。"""
    return len(value) == 32 and all(c in "0123456789abcdefABCDEF" for c in value)


# 记录 ID 会原样拼进 URL 路径：只允许安全字符，避免 ``/``、``..``、``?`` 等
# 改写请求路径或注入查询串。
_RECORD_ID_RE = re.compile(r"[A-Za-z0-9_-]+")


def _valid_record_id(record_id: str) -> bool:
    """判断记录 ID 是否能安全地作为一个 URL 路径段。"""
    return bool(_RECORD_ID_RE.fullmatch(record_id))


def _ok_status(status: int) -> bool:
    """只有 2xx 才允许把响应体当作业务结果。"""
    return 200 <= status < 300


def _ttl(value: str) -> int:
    """TTL 解析：1=自动；非法值或越界回落到 1（自动）。"""
    try:
        ttl = int(value)
    except (TypeError, ValueError):
        return 1
    return ttl if ttl == 1 or 60 <= ttl <= 86400 else 1


def _resolve_zone(client, headers: dict, zone: str) -> tuple[str, str]:
    """把站点名称解析为 (zone_id, zone_name)；入参已是 Zone ID 时直接返回。"""
    if _is_zone_id(zone):
        return zone, ""
    resp = client.get(f"{API_BASE}/zones", headers=headers, params={"name": zone, "per_page": 1})
    # 先判 HTTP 状态：非 2xx 时即使正文 success:true / result 完整也不可信。
    if not _ok_status(resp.status_code):
        raise _ActionError(f"查询站点失败：{_api_error(safe_json(resp) or {}, resp.status_code)}")
    payload = safe_json(resp) or {}
    if payload.get("success") is not True:
        raise _ActionError(f"查询站点失败：{_api_error(payload, resp.status_code)}")
    result = payload.get("result")
    if not isinstance(result, list) or not result:
        raise _ActionError(f"未找到站点：{zone}")
    item = result[0] if isinstance(result[0], dict) else {}
    zone_id = str(item.get("id") or "")
    if not zone_id:
        raise _ActionError(f"未找到站点：{zone}")
    # zone_id 会原样拼进后续请求 URL 路径：上游返回非法值时立即中止，
    # 不把任意字符串带进请求路径。
    if not _is_zone_id(zone_id):
        raise _ActionError("站点响应中的 Zone ID 格式异常（应为 32 位十六进制），已中止请求")
    return zone_id, str(item.get("name") or zone)


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据完整时提供站点 / DNS 记录查看与维护）。"""
    if _cf_headers(data or {}) is None:
        return []
    return [
        {
            "id": "list_zones",
            "name": "站点列表",
            "kind": "list",
            "columns": [
                {"key": "name", "label": "站点", "mono": True},
                {"key": "status", "label": "状态", "width": 110},
                {"key": "plan", "label": "套餐", "width": 130},
            ],
            "row_actions": [
                {"id": "list_dns_records", "label": "解析", "params": {"zone": "$row.name"}},
                {"id": "set_dns_record", "label": "新增", "params": {"zone": "$row.name"}},
            ],
            "empty_text": "该账号下没有站点",
        },
        {
            "id": "list_dns_records",
            "name": "DNS 记录",
            "kind": "list",
            "columns": [
                {"key": "name", "label": "记录名", "mono": True},
                {"key": "record_type", "label": "类型", "type": "tag", "width": 90},
                {"key": "content", "label": "记录值", "mono": True},
                {"key": "ttl", "label": "TTL", "width": 80},
                {"key": "proxied_text", "label": "代理", "width": 80},
            ],
            # 行内「修改」把该记录预填进 set_dns_record 表单（id / zone / proxied 不在列里，仅供模板取值）
            "row_actions": [
                {
                    "id": "set_dns_record",
                    "label": "修改",
                    "params": {
                        "zone": "$row.zone",
                        "record_id": "$row.id",
                        "record_type": "$row.record_type",
                        "name": "$row.name",
                        "content": "$row.content",
                        "ttl": "$row.ttl",
                        "proxied": "$row.proxied",
                    },
                },
            ],
            "empty_text": "该站点下没有 DNS 记录",
        },
        {
            "id": "set_dns_record",
            "name": "新增 / 修改 DNS 记录",
            "kind": "form",
            "submit": "提交",
            "write": True,
            "fields": [
                {
                    "key": "zone",
                    "label": "站点",
                    "type": "text",
                    "placeholder": "站点名称 或 Zone ID",
                    "required": True,
                },
                {
                    "key": "record_id",
                    "label": "记录 ID",
                    "type": "text",
                    "placeholder": "留空=新增；从记录行「修改」进入时自动填写",
                },
                {
                    "key": "record_type",
                    "label": "记录类型",
                    "type": "select",
                    "options": ["A", "AAAA", "CNAME", "TXT", "MX", "NS", "SRV"],
                    "default": "A",
                },
                {
                    "key": "name",
                    "label": "记录名",
                    "type": "text",
                    "placeholder": "完整记录名，如 www.example.com",
                    "required": True,
                },
                {"key": "content", "label": "记录值", "type": "text", "placeholder": "如 1.2.3.4", "required": True},
                {"key": "ttl", "label": "TTL", "type": "text", "default": "1", "placeholder": "1=自动，或 60-86400"},
                {
                    "key": "proxied",
                    "label": "代理",
                    "type": "select",
                    "options": ["false", "true"],
                    "default": "false",
                },
            ],
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：站点 / DNS 记录列表（读），新增 / 修改 DNS 记录（写）。"""
    data = data or {}
    params = params or {}
    secrets = _secrets(data)
    try:
        headers = _cf_headers(data)
        if headers is None:
            return {"ok": False, "error": "凭据不完整，无法调用 Cloudflare API"}

        if action_id == "list_zones":
            with make_client() as client:
                resp = client.get(f"{API_BASE}/zones", headers=headers, params={"per_page": 50})
            if not _ok_status(resp.status_code):
                raise _ActionError(_api_error(safe_json(resp) or {}, resp.status_code))
            payload = safe_json(resp) or {}
            if payload.get("success") is not True:
                raise _ActionError(_api_error(payload, resp.status_code))
            zones = payload.get("result") if isinstance(payload.get("result"), list) else []
            rows = []
            for zone in zones:
                if not isinstance(zone, dict):
                    continue
                plan = zone.get("plan")
                rows.append({
                    "name": str(zone.get("name") or ""),
                    "status": str(zone.get("status") or ""),
                    "plan": str(plan.get("name") or "") if isinstance(plan, dict) else "",
                })
            return {"ok": True, "rows": rows, "total": len(rows)}

        if action_id in ("list_dns_records", "set_dns_record"):
            zone_input = _field(params, "zone")
            if not zone_input:
                return {"ok": False, "error": "请填写站点名称或 Zone ID（或从站点列表行内的「解析」进入）"}

            # record_id 会拼进 PUT 路径：先校验，非法时连站点解析请求都不发。
            record_id = _field(params, "record_id") if action_id == "set_dns_record" else ""
            if record_id and not _valid_record_id(record_id):
                return {
                    "ok": False,
                    "error": "记录 ID 含非法字符，仅允许字母、数字、下划线与连字符",
                }

            with make_client() as client:
                zone_id, zone_name = _resolve_zone(client, headers, zone_input)

                if action_id == "list_dns_records":
                    resp = client.get(
                        f"{API_BASE}/zones/{zone_id}/dns_records",
                        headers=headers,
                        params={"per_page": 100},
                    )
                    if not _ok_status(resp.status_code):
                        raise _ActionError(_api_error(safe_json(resp) or {}, resp.status_code))
                    payload = safe_json(resp) or {}
                    if payload.get("success") is not True:
                        raise _ActionError(_api_error(payload, resp.status_code))
                    records = payload.get("result") if isinstance(payload.get("result"), list) else []
                    rows = []
                    for record in records:
                        if not isinstance(record, dict):
                            continue
                        proxied = bool(record.get("proxied"))
                        rows.append({
                            "name": str(record.get("name") or ""),
                            "record_type": str(record.get("type") or "").upper(),
                            "content": str(record.get("content") or ""),
                            "ttl": str(record.get("ttl", "")),
                            "proxied_text": "是" if proxied else "否",
                            # id / zone / proxied 不进列，供行内「修改」回填
                            "id": str(record.get("id") or ""),
                            "zone": zone_name or zone_id,
                            "proxied": "true" if proxied else "false",
                        })
                    return {"ok": True, "rows": rows, "total": len(rows)}

                # set_dns_record：record_id 留空=新增（POST），填写=修改（PUT）
                record_type = (_field(params, "record_type") or "A").upper()
                name = _field(params, "name")
                content = _field(params, "content")
                if not name or not content:
                    return {"ok": False, "error": "记录名与记录值不能为空"}
                body: dict[str, Any] = {
                    "type": record_type,
                    "name": name,
                    "content": content,
                    "ttl": _ttl(_field(params, "ttl")),
                }
                # proxied 仅对 A/AAAA/CNAME 生效，其它类型带上会被接口直接拒绝
                if record_type in ("A", "AAAA", "CNAME"):
                    body["proxied"] = _field(params, "proxied").lower() == "true"

                record_id = _field(params, "record_id")
                if record_id:
                    resp = client.put(
                        f"{API_BASE}/zones/{zone_id}/dns_records/{record_id}",
                        headers=headers,
                        json=body,
                    )
                    verb = "修改"
                else:
                    resp = client.post(
                        f"{API_BASE}/zones/{zone_id}/dns_records",
                        headers=headers,
                        json=body,
                    )
                    verb = "新增"
                # 写操作同样先看 HTTP 状态：非 2xx 一律失败，正文 success:true 不作数。
                if not _ok_status(resp.status_code):
                    raise _ActionError(
                        f"{verb}DNS 记录失败：{_api_error(safe_json(resp) or {}, resp.status_code)}"
                    )
                payload = safe_json(resp) or {}
                if payload.get("success") is not True:
                    raise _ActionError(f"{verb}DNS 记录失败：{_api_error(payload, resp.status_code)}")
                result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
                return {
                    "ok": True,
                    "output": f"{verb}DNS 记录成功：{record_type} {name} → {content}（id={result.get('id', '')}）",
                }

        return {"ok": False, "error": "未知操作"}
    except _ActionError as exc:
        return {"ok": False, "error": _redact(str(exc), *secrets)}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底，绝不抛出
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def get_display_summary(data):
    """凭据列表中的简短展示文本（不回显任何敏感字段）。"""
    data = data or {}
    # 展示用推断：显式 global 或「只填了 Global API Key」都按 global 展示
    auth_mode = _field(data, "auth_mode").lower()
    is_global = auth_mode == "global" or (
        auth_mode != "token"
        and bool(_field(data, "global_api_key"))
        and not _field(data, "api_token")
    )
    mode = "Global API Key" if is_global else "API Token"
    return f"Cloudflare | {mode}"
