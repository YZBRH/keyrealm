"""「匿名对象存储」插件（plugins/storage/ 类别）——对**公开桶**做未签名探测与浏览。

与同类的 ``s3`` 插件互补：``s3`` 用签名凭据访问**自己的**存储；本插件**不带任何凭据**，
直接以**未签名请求**判定目标桶是否允许匿名访问，并浏览/下载其中内容。

覆盖任意 HTTP（S3 兼容）桶：阿里云 OSS / 腾讯 COS / 华为 OBS / AWS S3 / 百度 BOS / MinIO …
——输入就是桶的根地址，与厂商无关（虚拟主机式与路径式都支持）。

本插件提供的操作（``actions``，**全部未签名**）：

- ``list_objects``     匿名列举（能列出来即「公开可列」；右键可下载）
- ``download_object``  匿名读取单个对象（能读到即「公开可读」）
- ``download_prefix``  把某前缀下的对象匿名打包下载
- ``write_probe``      **匿名写探测**：PUT 一个临时探针对象后立即 DELETE，判定「公开可写」

``verify`` 语义 = 「该桶是否允许匿名列举」：200 → valid；403 → invalid（私有）；404 → invalid（不存在）。

**代理 / 超时 / TLS 版本**由框架的 ``make_client()`` 统一施加：``auto`` 下握手在连接阶段
失败会自动回退 TLS 1.2 重试一次，TLS 版本按「凭据 > 插件预设 > 类别预设 > 全局默认」解析。

参考文档：https://docs.aws.amazon.com/AmazonS3/latest/API/API_ListObjectsV2.html
"""
from __future__ import annotations

import os
import shutil
import tempfile
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import quote, urlsplit

from backend.plugin_sdk import VerifyResult, log, make_client

import storage_s3v4 as s3v4
from storage_common import (
    Cancelled,
    child_raw_text,
    child_text,
    download_with_progress,
    human_size,
    redact,
    remove_quietly,
    truthy,
    xml_error,
    xml_findall,
    xml_root,
    xml_text,
)

_PAGE_SIZE = 50
_ENUM_PAGE = 1000
MAX_ZIP_OBJECTS = 1000
MAX_ZIP_BYTES = 512 * 1024 * 1024
_ZIP_WORKERS = 8

# 探针对象：唯一 + 可识别（万一删不掉，用户一眼能认出来）
_PROBE_PREFIX = ".keyrealm-write-probe-"
_PROBE_BODY = b"keyrealm-write-probe\n"

_DENIED_CODES = {"AccessDenied", "AllAccessDisabled"}
_NOT_FOUND_CODES = {"NoSuchBucket", "NoSuchKey"}


# ── URL 处理 ──────────────────────────────────────────────

def _short(text: Any, limit: int = 200) -> str:
    return " ".join(str(text or "").split())[:limit]


def _base_url(data: dict) -> tuple[str, str]:
    """归一化桶根地址：去查询串/片段/尾斜杠，缺 scheme 补 https。返回 ``(base, 原因)``。"""
    raw = str((data or {}).get("url") or "").strip()
    if not raw:
        return "", "桶地址为空"
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except Exception:  # noqa: BLE001
        return "", "桶地址格式不合法"
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return "", "桶地址只支持 http / https"
    if not parts.netloc:
        return "", "桶地址缺少主机"
    path = (parts.path or "").rstrip("/")
    return f"{scheme}://{parts.netloc}{path}", ""


def _list_url(base: str, params: dict) -> str:
    return f"{base}/?{s3v4.canonical_query(params)}"


def _quote_key(key: str) -> str:
    """对象 key → URL 路径片段：按 ``/`` 分段、**单次** RFC3986 编码。

    对象 key 是**字面量**：``/a/b.txt`` 与 ``a/b.txt`` 是两个不同对象，因此这里
    **保留前导 ``/``**（首段为空串），不能当成「路径前缀」剥掉。

    恰好为 ``.`` / ``..`` 的独立路径段把点编码成 ``%2E``，否则 URL 规范化会把
    ``a/../b`` 折叠成 ``/b``，请求落到别的对象上。普通段内的点（``file.txt``、
    ``a..b.txt``）保持原样。与 ``plugins/storage/s3`` 的同名函数保持一致。
    """
    parts = []
    for segment in key.split("/"):
        if segment in (".", ".."):
            parts.append(segment.replace(".", "%2E"))
        else:
            parts.append(quote(segment, safe="-_.~"))
    return "/".join(parts)


def _object_url(base: str, key: str) -> str:
    """对象的未签名 URL：key **只编码一次**，斜杠保留，``.``/``..`` 段转义。"""
    return f"{base}/{_quote_key(key)}"


def _client(data: dict):
    """代理 / 超时 / TLS 版本由框架统一施加，这里只决定是否关证书校验。"""
    if truthy(data.get("skip_tls_verify")):
        log("已对该凭据关闭 TLS 证书校验（skip_tls_verify=true）")
        return make_client(verify=False)
    return make_client()


def _failure(resp) -> str:
    code, message = xml_error(resp.text or "")
    detail = message or code or f"HTTP {resp.status_code}"
    return f"请求失败：{detail}"


# ── 校验 / 验证 ───────────────────────────────────────────

def validate(data) -> list[str]:
    """服务端兜底校验（``required`` 只在前端拦）。"""
    data = data or {}
    base, error = _base_url(data)
    if error:
        return [error]
    raw = str(data.get("url") or "")
    if "@" in raw.split("://", 1)[-1].split("/", 1)[0]:
        return ["桶地址不支持用户名密码（userinfo），请去掉 @ 前的部分"]
    if "?" in raw:
        return ["桶地址不要带查询串——若这是预签名 URL，它不属于「匿名桶」，请去掉 ? 之后的参数"]
    return []


def verify(data) -> VerifyResult:
    data = data or {}
    errors = validate(data)
    if errors:
        return VerifyResult(status="invalid", message="；".join(errors))
    base, error = _base_url(data)
    if error:
        return VerifyResult(status="error", message=error)
    log(f"匿名探测对象存储桶 {base}")
    try:
        with _client(data) as client:
            resp = client.get(_list_url(base, {"list-type": "2", "max-keys": "1"}))
    except Exception as exc:  # noqa: BLE001 - 边界兜底
        return VerifyResult(status="error", message=f"连接失败：{type(exc).__name__}")

    root = xml_root(resp.text or "")
    if resp.status_code == 200 and root is not None and _local(root) == "ListBucketResult":
        return VerifyResult(status="valid", message="匿名可列举（公开桶）",
                            account_info={"anonymous_list": "允许"})
    if resp.status_code == 200 and (root is None or _local(root) != "ListBucketResult"):
        # 200 但根元素不是 `ListBucketResult`：多半打到了**站点首页 / 网关页**而不是对象存储端点
        # （响应是良构 XML 也一样——HTML 页面同样能被解析，只是根元素叫 `html`）。
        # 最常见的原因是**端点或路径写错**——服务端会把它当普通路径，返回站点页面。
        return VerifyResult(status="error", message=(
            "该地址返回的不是 S3 列举结果（像**站点页面 / 网关页**而非对象存储端点）："
            "请核对**端点与路径**——路径式是 https://<域>/<桶>，虚拟主机式是 https://<桶>.<域>；"
            "路径写错时服务端会把它当普通路径、返回站点页面。"))
    if resp.status_code == 403:
        # 只有响应体是 S3 XML Error 且错误码明确表示拒绝匿名访问时，才是「桶存在但私有」
        # 的证据；HTML / 空正文 / 其它错误码可能来自 WAF 或代理，不能据此断言桶存在。
        code, _message = xml_error(resp.text or "")
        if code in _DENIED_CODES:
            return VerifyResult(status="invalid",
                                message=f"桶存在但未开放匿名列举（{code}）")
        return VerifyResult(status="error", message=(
            "HTTP 403 但响应不是 S3 XML 拒绝证据（可能是 WAF / 代理拦截），无法确认桶状态"
            + (f"（错误码 {code}）" if code else "")))
    if resp.status_code == 404:
        code, _message = xml_error(resp.text or "")
        detail = code if code in _NOT_FOUND_CODES else "HTTP 404"
        return VerifyResult(status="invalid", message=f"桶不存在或地址有误（{detail}）")
    # 5xx / 401 / 其它状态一律按 HTTP 状态判 error：正文里的 XML 错误码不能改变结论
    # （例如 500 + <Code>AccessDenied</Code> 不是「桶存在但私有」的证据）。
    return VerifyResult(status="error", message=f"未预期响应：HTTP {resp.status_code}：{_short(resp.text)}")


def _local(node) -> str:
    from storage_common import local_name
    return local_name(node.tag) if node is not None else ""


# ── 操作声明 ──────────────────────────────────────────────

_OBJECT_COLUMNS = [
    {"key": "key", "label": "对象 Key", "mono": True},
    {"key": "type", "label": "类型", "width": 80, "type": "tag"},
    {"key": "size", "label": "大小", "width": 100, "type": "number"},
    {"key": "lastModified", "label": "最后修改", "width": 200},
]

_OBJECT_ROW_ACTIONS = [
    {"id": "list_objects", "label": "进入", "params": {"prefix": "$row.folderPath"}},
    {"id": "download_object", "label": "下载", "params": {"key": "$row.fileKey"}},
    {"id": "download_prefix", "label": "打包下载", "params": {"prefix": "$row.folderPath"}},
]

_PREFIX_FIELD = {"key": "prefix", "label": "前缀", "placeholder": "留空为桶根目录，如 dir/"}
# 「打包下载」必须明确前缀，避免误操作把整个桶打包（表单与 run_action 提示保持一致）。
_DOWNLOAD_PREFIX_FIELD = {
    "key": "prefix", "label": "前缀（文件夹）", "required": True,
    "placeholder": "如 dir/",
    "hint": "填写要打包的文件夹前缀（如 dir/；不支持留空打包整个桶）。",
}


def actions(data: dict) -> list[dict]:
    """声明可用操作（桶地址有效时提供；全部未签名）。"""
    base, error = _base_url(data or {})
    if error:
        return []
    return [
        {
            "id": "list_objects", "name": "匿名浏览对象", "kind": "list",
            "group": "匿名读取", "order": 10,
            "description": "未签名 ListObjectsV2（能列出来即该桶「公开可列」；右键可下载）",
            "columns": _OBJECT_COLUMNS, "fields": [_PREFIX_FIELD],
            "row_actions": _OBJECT_ROW_ACTIONS, "submit": "查询",
            "empty_text": f"该前缀下暂无对象（或该桶不允许匿名列举，仅显示前 {_PAGE_SIZE} 个）",
        },
        {
            "id": "download_object", "name": "匿名下载对象", "kind": "form",
            "group": "匿名读取", "order": 20,
            "description": "未签名读取单个对象（能读到即「公开可读」；弹「另存为」）",
            "fields": [{"key": "key", "label": "对象 Key", "required": True,
                        "placeholder": "如 dir/file.txt"}],
            "save_to": {"key": "path", "default_name": "$row.fileName"},
            "progress": True, "submit": "下载",
        },
        {
            "id": "download_prefix", "name": "匿名打包下载（zip）", "kind": "form",
            "group": "匿名读取", "order": 30,
            "description": (
                f"把该前缀下的对象匿名拉取后打成一个 zip（最多 {MAX_ZIP_OBJECTS} 个 / "
                f"{human_size(MAX_ZIP_BYTES)}，超出会明确报错而不静默截断）"
            ),
            "fields": [_DOWNLOAD_PREFIX_FIELD],
            "save_to": {"key": "path", "default_name": "$row.folderName"},
            "progress": True, "submit": "打包下载",
        },
        {
            "id": "write_probe", "name": "匿名写探测", "kind": "form",
            "group": "写入探测", "order": 90, "write": True,
            "description": "**会在目标桶写入**一个临时探针对象并立即删除，用于判定是否允许匿名写入",
            "confirm": (
                "将在目标桶（桶根或指定前缀下）匿名写入一个临时探针对象"
                "（名如 .keyrealm-write-probe-xxxxxxxx）并**立即删除**，用于判定该桶是否允许未签名写入。\n"
                "这是对**远端数据的写入操作**——请确认目标桶在你的授权范围内。\n"
                "若删除失败，该对象会保留，结果里会给出它的完整地址供你手动清理。是否继续？"
            ),
            "fields": [{"key": "prefix", "label": "写入位置（前缀）",
                        "placeholder": "留空 = 桶根", "hint": "探针对象写在这下面，随后立即删除。"}],
            "submit": "开始探测",
        },
    ]


def run_action(action_id: str, params: dict, data: dict, progress=None, should_cancel=None) -> dict:
    """执行操作。除 ``write_probe`` 外全部只读；``progress`` / ``should_cancel`` 为下载钩子。"""
    data = data or {}
    params = params or {}
    try:
        base, error = _base_url(data)
        if error:
            return {"ok": False, "error": error}
        if action_id == "list_objects":
            return _run_list_objects(base, data, params)
        if action_id == "download_object":
            return _run_download_object(base, data, params, progress, should_cancel)
        if action_id == "download_prefix":
            return _run_download_prefix(base, data, params, progress, should_cancel)
        if action_id == "write_probe":
            return _run_write_probe(base, data, params)
        return {"ok": False, "error": "未知操作"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底，绝不抛出
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def stream_action(action_id: str, params: dict, data: dict, on_delta,
                  on_progress=None, should_cancel=None) -> dict:
    if action_id in ("download_object", "download_prefix"):
        return run_action(action_id, params, data, on_progress, should_cancel)
    return run_action(action_id, params, data)


# ── 行构造 ────────────────────────────────────────────────

def _object_row_file(key: str, size_raw: str, modified: str) -> dict:
    return {
        "key": key, "type": "文件",
        "size": int(size_raw) if str(size_raw).isdigit() else size_raw,
        "lastModified": modified,
        "fileKey": key, "fileName": key.rstrip("/").rsplit("/", 1)[-1],
    }


def _object_row_folder(prefix: str) -> dict:
    name = prefix.rstrip("/").rsplit("/", 1)[-1] or "bucket"
    return {"key": prefix, "type": "文件夹", "size": "", "lastModified": "",
            "folderPath": prefix, "folderName": f"{name}.zip"}


# ── 匿名列举 / 下载 ───────────────────────────────────────

def _run_list_objects(base: str, data: dict, params: dict) -> dict:
    prefix = str(params.get("prefix") or "")
    query: dict[str, str] = {"list-type": "2", "delimiter": "/", "max-keys": str(_PAGE_SIZE)}
    if prefix:
        query["prefix"] = prefix
    with _client(data) as client:
        resp = client.get(_list_url(base, query))
    if resp.status_code != 200:
        return {"ok": False, "error": _failure(resp)}

    root = xml_root(resp.text)
    if root is None or _local(root) != "ListBucketResult":
        # 200 但不是 S3 列举结果：门户页 / WAF / 网关页不能被当成「空桶」。
        return {"ok": False, "error": (
            "HTTP 200 但回包不是预期的 S3 ListObjectsV2 XML"
            "（可能是门户页或代理拦截），无法确认列举结果")}
    rows: list[dict] = []
    for node in xml_findall(root, "CommonPrefixes"):
        child = child_raw_text(node, "Prefix")
        if child:
            rows.append(_object_row_folder(child))
    for content in xml_findall(root, "Contents"):
        key = child_raw_text(content, "Key")
        if not key or key.endswith("/"):
            continue
        rows.append(_object_row_file(key, child_text(content, "Size"),
                                     child_text(content, "LastModified")))
    where = prefix or "桶根目录"
    return {"ok": True, "rows": rows, "columns": _OBJECT_COLUMNS,
            "row_actions": _OBJECT_ROW_ACTIONS, "total": len(rows),
            "empty_text": f"该前缀下暂无对象（{where}，仅显示前 {_PAGE_SIZE} 个）",
            "has_more": xml_text(root, "IsTruncated").lower() == "true"}


def _run_download_object(base: str, data: dict, params: dict, progress=None, should_cancel=None) -> dict:
    key = str(params.get("key") or "")
    if not key:
        return {"ok": False, "error": "缺少对象 Key"}
    path = str(params.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "未指定保存路径"}

    with _client(data) as client:
        with client.stream("GET", _object_url(base, key)) as resp:
            if resp.status_code != 200:
                try:
                    resp.read()       # 错误体很小，读出来好给出原因（流式响应未读时取 text 会抛 ResponseNotRead）
                    error = _failure(resp)
                except Exception:     # noqa: BLE001 - 错误体读不出来就退回状态码
                    error = f"请求失败：HTTP {resp.status_code}"
                return {"ok": False, "error": error}
            ok, message = download_with_progress(resp, path, key, progress, should_cancel)
    if not ok:
        return {"ok": False, "error": message}
    return {"ok": True, "output": f"已保存到 {message}"}


def _list_all_objects(client, base: str, prefix: str, limit: int):
    objects: list[tuple[str, int]] = []
    token = ""
    while True:
        query: dict[str, str] = {"list-type": "2", "max-keys": str(_ENUM_PAGE)}
        if prefix:
            query["prefix"] = prefix
        if token:
            query["continuation-token"] = token
        resp = client.get(_list_url(base, query))
        if resp.status_code != 200:
            return objects, False, _failure(resp)
        root = xml_root(resp.text)
        if root is None or _local(root) != "ListBucketResult":
            return objects, False, (
                "HTTP 200 但回包不是预期的 S3 ListObjectsV2 XML"
                "（可能是门户页或代理拦截），无法确认对象列表")
        for content in xml_findall(root, "Contents"):
            key = child_raw_text(content, "Key")
            if not key or key.endswith("/"):
                continue
            size_raw = child_text(content, "Size")
            objects.append((key, int(size_raw) if size_raw.isdigit() else 0))
            if len(objects) > limit:
                return objects, True, ""
        if xml_text(root, "IsTruncated").lower() != "true":
            break
        token = xml_text(root, "NextContinuationToken")
        if not token:
            break
    return objects, False, ""


def _zip_entry_name(key: str, prefix: str) -> str | None:
    """去掉前缀后的相对路径；不安全时返回 None。

    含反斜杠 ``\\`` 的 key 直接拒绝：zip 规范用 ``/``，Windows 解压会把 ``\\`` 也当
    分隔符，归一化后 ``a\\b.txt`` 会与 ``a/b.txt`` 在 zip 里同名。含 ``:`` 的段一律拒绝：
    Windows 会把 ``C:`` / ``C:evil`` 当成盘符或 ADS（备用数据流），即便单独看像合法文件名，
    写进 zip 后在 Windows 上解压也可能落到盘符外或附加流。
    """
    if "\\" in key:
        return None
    # 只按「路径段」去前缀：``dir`` 不应匹配 ``dirty/a.txt``，只匹配 ``dir/...``；
    # 前缀不带尾 ``/`` 时先归一化。根前缀 ``/`` 只去掉一层前导斜杠（``/a`` → ``a``），
    # 但不再 lstrip 吞掉连续空段：``dir//dup.txt`` 去掉 ``dir/`` 后剩余前导空段，
    # 交给下面校验拒绝，避免与 ``dir/dup.txt`` 在 zip 里重名。
    raw_prefix = str(prefix or "")
    stem = raw_prefix.rstrip("/")
    if stem and key.startswith(stem + "/"):
        rel = key[len(stem) + 1:]
    elif stem and key == stem:
        rel = ""
    elif not stem and raw_prefix:
        rel = key[1:] if key.startswith("/") else key
    else:
        rel = key
    parts = rel.split("/")
    if not rel or any(part in ("", ".", "..") or ":" in part for part in parts):
        return None
    return rel


def _run_download_prefix(base: str, data: dict, params: dict, progress=None, should_cancel=None) -> dict:
    path = str(params.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "未指定保存路径"}
    prefix = str(params.get("prefix") or "")
    if not prefix:
        return {"ok": False, "error": (
            "缺少前缀（文件夹）：请填写要打包的文件夹前缀（如 dir/；不支持打包整个桶），"
            "或从对象列表右键点击「打包下载」进入")}

    with _client(data) as client:
        objects, over_limit, list_error = _list_all_objects(client, base, prefix, MAX_ZIP_OBJECTS)
        if list_error:
            return {"ok": False, "error": list_error}
        if over_limit:
            return {"ok": False, "error": (
                f"「{prefix}」下的对象数超过打包上限（{MAX_ZIP_OBJECTS} 个），已枚举前 "
                f"{MAX_ZIP_OBJECTS + 1} 个即停止。请换一个更小的前缀，或逐个下载。")}
        if not objects:
            return {"ok": False, "error": f"「{prefix}」下没有可下载的对象"}

        total = sum(size for _, size in objects)
        if total > MAX_ZIP_BYTES:
            return {"ok": False, "error": (
                f"「{prefix}」下共 {len(objects)} 个对象、{human_size(total)}，"
                f"超过单次打包上限 {human_size(MAX_ZIP_BYTES)}。请换一个更小的前缀，或逐个下载。")}

        tmpdir = tempfile.mkdtemp(prefix="vault_anon_zip_")
        part_path = path + ".part"
        failed: list[str] = []
        skipped: list[str] = []
        written = 0
        written_bytes = 0
        count = len(objects)
        done = 0
        if progress is not None:
            progress(0, count, f"开始打包 {count} 个对象")

        def _fetch(index: int, key: str):
            if should_cancel is not None and should_cancel():
                raise Cancelled
            local = os.path.join(tmpdir, f"{index}.bin")
            try:
                with client.stream("GET", _object_url(base, key)) as resp:
                    if resp.status_code != 200:
                        return key, "", f"{key} (HTTP {resp.status_code})"
                    with open(local, "wb") as handle:
                        for chunk in resp.iter_bytes(65536):
                            if should_cancel is not None and should_cancel():
                                raise Cancelled
                            handle.write(chunk)
            except Cancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                return key, "", f"{key} ({type(exc).__name__})"
            return key, local, ""

        try:
            with ThreadPoolExecutor(max_workers=_ZIP_WORKERS) as pool:
                futures = [pool.submit(_fetch, i, key) for i, (key, _size) in enumerate(objects)]
                with zipfile.ZipFile(part_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                    for future in as_completed(futures):
                        key, local, fetch_error = future.result()
                        if should_cancel is not None and should_cancel():
                            raise Cancelled
                        done += 1
                        if progress is not None:
                            progress(done, count, f"{done}/{count} {key}")
                        if fetch_error:
                            failed.append(fetch_error)
                            continue
                        try:
                            entry = _zip_entry_name(key, prefix)
                            if entry is None:
                                skipped.append(f"{key}（路径不安全）")
                                continue
                            archive.write(local, arcname=entry)
                            written += 1
                            written_bytes += os.path.getsize(local)
                        except Exception as exc:  # noqa: BLE001
                            failed.append(f"{key} ({type(exc).__name__})")
                        finally:
                            try:
                                os.remove(local)
                            except OSError:
                                pass
            if written == 0:
                if skipped and not failed:
                    remove_quietly(part_path)
                    return {"ok": False, "error": "没有可安全写入的对象（键名包含不安全的路径段）"}
                raise RuntimeError("没有对象写入 zip")
            os.replace(part_path, path)
        except Cancelled:
            remove_quietly(part_path)
            return {"ok": False, "error": "打包已取消"}
        except Exception as exc:  # noqa: BLE001
            remove_quietly(part_path)
            detail = f"，失败 {len(failed)} 个" if failed else ""
            return {"ok": False, "error": f"打包失败（{type(exc).__name__}{detail}）"}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    lines = [
        f"已打包 {written} 个对象（{human_size(written_bytes)}）到 {path}",
        f"实际写入字节数（未压缩）：{written_bytes}",
    ]
    if failed:
        lines.append(f"失败 {len(failed)} 个：" + "；".join(failed[:5]) + ("…" if len(failed) > 5 else ""))
    if skipped:
        lines.append(f"跳过 {len(skipped)} 个：" + "；".join(skipped[:5]) + ("…" if len(skipped) > 5 else ""))
    lines.append(f"zip 内为相对「{prefix}」的路径")
    return {"ok": True, "output": "\n".join(lines)}


# ── 匿名写探测 ────────────────────────────────────────────

def _response_header(resp, name: str) -> str:
    """大小写不敏感地取响应头（httpx.Headers 本身不区分大小写，普通 dict 需兜底）。"""
    headers = getattr(resp, "headers", None) or {}
    try:
        value = headers.get(name)
    except Exception:  # noqa: BLE001 - 无 headers 接口
        return ""
    if value is None:
        try:
            items = headers.items()
        except Exception:  # noqa: BLE001
            return ""
        for key, val in items:
            if str(key).lower() == name.lower():
                value = val
                break
    return str(value or "").strip()


# 成功 PUT 可能返回的 S3 结果根元素（PUT Object 通常无正文，部分兼容实现回 XML）
_S3_WRITE_ROOTS = {
    "PutObjectResult", "PostResponse", "CopyObjectResult",
    "CompleteMultipartUploadResult", "InitiateMultipartUploadResult",
}


def _s3_write_confirmed(resp) -> bool:
    """判断 2xx 的 PUT 是否具备 S3 写成功特征，而不是被 WAF / 门户页拦截。

    成功判据（满足其一即可）：

    1. 响应带 ``ETag``，且**不是**明显的 HTML / 门户页——真实 AWS S3 / MinIO
       的 PUT Object 常回 200/204 + ``ETag`` + 空正文，且可能完全没有
       ``Content-Type``，不能因为「没有 XML/octet-stream 形状」就否定；
    2. 无 ``ETag``，但正文是可解析 XML 且根元素属于 S3 写结果
       （部分兼容实现会回 ``PutObjectResult`` 等）。

    **一律排除**：``Content-Type`` 含 ``html``、正文以 ``<!doctype html`` /
    ``<html``（或 ``<body`` / ``<head``）开头、XML 根为 ``html`` 或 ``Error``。
    无 ``ETag`` 且无 S3 写结果 XML 时按「无法确认」处理，不判可写。
    """
    content_type = _response_header(resp, "content-type").lower()
    if "html" in content_type:
        return False

    body = (resp.text or "").lstrip().lower()
    if (body.startswith("<!doctype html") or body.startswith("<html")
            or body.startswith("<body") or body.startswith("<head")
            or "<html" in body[:512]):
        return False

    root = xml_root(resp.text or "")
    name = _local(root) if root is not None else ""
    if name.lower() == "html" or name == "Error":
        return False

    # 真实 S3/MinIO：2xx + ETag（空正文、可能无 Content-Type）即可确认可写。
    if _response_header(resp, "etag"):
        return True

    # 无 ETag 时只认明确的 S3 写结果 XML。
    return name in _S3_WRITE_ROOTS


def _run_write_probe(base: str, data: dict, params: dict) -> dict:
    """匿名 PUT 一个临时探针对象再 DELETE，判定该桶是否允许未签名写入。

    顺序严格 **PUT（2xx 且确认可写）→（确认可写才）DELETE**；2xx 但响应
    不像 S3（HTML / 门户页、缺 ``ETag`` 且无 S3 写结果 XML）按「无法确认」
    处理，不据此判可写，也不去 DELETE。DELETE 只用于清理，不单独作为可写证据。
    """
    # 前缀作为文件夹路径去掉尾部斜杠，避免拼接探针键时出现空段；
    # 保留前导斜杠与中间连续斜杠（按字面对象路径处理，不做 strip）。
    prefix = str(params.get("prefix") or "").rstrip("/")
    key = f"{prefix + '/' if prefix else ''}{_PROBE_PREFIX}{uuid.uuid4().hex}"
    url = _object_url(base, key)

    with _client(data) as client:
        try:
            put = client.request("PUT", url, content=_PROBE_BODY)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"写入请求失败：{type(exc).__name__}"}
        if not (200 <= put.status_code < 300):
            return {"ok": False, "error": (
                f"不支持匿名写入：PUT 被拒（HTTP {put.status_code}）"
                f"{_error_suffix(put)}")}
        if not _s3_write_confirmed(put):
            return {"ok": False, "error": (
                f"无法确认匿名写入：PUT 返回 2xx（HTTP {put.status_code}），"
                "但响应不具备 S3 特征（缺少 ETag，或内容类型/正文不是 S3 写结果），"
                "可能是 WAF 或门户页拦截。"
            )}
        # 已由 S3 特征证明可写 → 立刻删除，避免留下残留
        try:
            delete = client.request("DELETE", url)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": (
                f"**该桶允许匿名写入**（PUT 成功），但删除探针时异常（{type(exc).__name__}）。"
                f"请手动删除：{url}")}
        if delete.status_code in (200, 202, 204):
            return {"ok": True, "output": (
                f"**该桶允许匿名写入**（未签名 PUT 成功），探针对象已删除。\n探针键：{key}")}
        return {"ok": False, "error": (
            f"**该桶允许匿名写入**（PUT 成功），但删除失败（HTTP {delete.status_code}）——"
            f"探针对象可能仍在，请手动删除：\n{url}")}


def _error_suffix(resp) -> str:
    code, message = xml_error(resp.text or "")
    detail = message or code
    return f"：{redact(_short(detail))}" if detail else ""
