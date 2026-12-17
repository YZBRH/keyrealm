"""Cursor API Key 验证插件（plugins/api/ 类别下的独立子插件）。

只读校验：``GET {base_url}/v0/me``，``Authorization: Bearer <api_key>``。200 且回包是
含用户 / 账号字段（userEmail / apiKeyName / userId / email 等）的 JSON 对象才判 ``valid``，
并只把邮箱 / Key 名称 / 用户名 / 用户 ID 等非敏感标量放进 account_info。

判定口径：
- 5xx 一律 ``error``（不据响应体判有效 / 无效）；
- 200 必须是预期 JSON 形状（HTML、空对象、错误信封一律 ``error``）；
- 401/403 仅在正文给出明确凭据无效证据（机器可读错误码 / 明确点名 API Key 无效的
  文案）时判 ``invalid``；403 的 JSON 证据指明权限 / 范围不足时判 ``restricted``；
  其余（裸 401/403、HTML、WAF 页、泛化文案）一律 ``error``；
- 429 按限流归 ``error``；超时 / 网络异常由 ``guarded`` 兜底；错误正文中的密钥脱敏。

只读操作（均需 API Key，错误正文统一脱敏，绝不回显密钥）：
- ``account_info`` (list) 当前 API Key 信息（``GET /v0/me``）
- ``list_models`` (list) 推荐模型列表（``GET /v0/models``）
- ``list_agents`` (list) 云智能体列表（``GET /v0/agents``，支持 limit / cursor）
- ``get_agent`` (list) 单个云智能体详情（``GET /v0/agents/{id}``）

仅从框架层 backend.plugin_sdk 复用通用工具。
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    guarded,
    json_any,
    make_client,
    mask_secret,
)

NAME = "Cursor"
DEFAULT_BASE_URL = "https://api.cursor.com"
ME_PATH = "/v0/me"

# 回包中可识别的身份 / 账号字段（含嵌套的 user / account / data 容器）。
# /v0/me 实际回包是 {apiKeyName, createdAt, userEmail}；/v1/me 另有 userId / 姓名。
_IDENTITY_KEYS = (
    "email", "userEmail", "apiKeyName", "name", "userFirstName", "userLastName",
    "id", "userId", "user_id", "sub", "username", "login",
)
# 200 响应至少要有其中之一的「强身份」字段；仅有 name 的 JSON 不足以证明是用户信息。
_STRONG_IDENTITY_KEYS = (
    "email", "userEmail", "apiKeyName", "id", "userId", "user_id", "sub",
    "username", "login",
)

# 4xx 响应体里明确指向凭据无效的证据（大小写不敏感）；不收泛化的 unauthorized 等。
_INVALID_MARKERS = (
    "invalid_api_key",
    "invalid api key",
    "api key not valid",
    "please pass a valid api key",
    "incorrect api key",
    "api key is invalid",
    "api key invalid",
    "invalid_iam_token",
    "invalid_client",
    "invalid_credentials",
    "invalid_token",
    "token_expired",
    "authentication_error",
    "invalid_grant",
    "unauthorized_client",
)
_MACHINE_MARKERS = (
    "invalid_api_key",
    "invalid_client",
    "invalid_token",
    "invalid_credentials",
    "invalid_grant",
    "unauthorized_client",
)
_PERMISSION_MARKERS = (
    "insufficient_scope",
    "insufficient scope",
    "permission denied",
    "forbidden",
    "access denied",
    "not allowed",
    "no permission",
    "权限不足",
    "无权限",
    "没有权限",
    "范围不足",
)


def _field(data: dict, key: str) -> str:
    value = (data or {}).get(key)
    return "" if value is None else str(value).strip()


def _base_url(data: dict) -> str:
    raw = _field(data, "base_url") or DEFAULT_BASE_URL
    return raw.rstrip("/")


def _valid_base_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _redact(text: str, secret: str) -> str:
    """把正文里回显的 API Key（含 URL 编码形态）替换为脱敏展示。"""
    text = text or ""
    if not secret:
        return text
    masked = mask_secret(secret)
    needles = {secret, quote(secret, safe=""), quote_plus(secret)}
    for needle in needles:
        if needle:
            text = text.replace(needle, masked)
    return text


def _collect_strings(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(_collect_strings(item))
    elif isinstance(value, list):
        for item in value:
            out.extend(_collect_strings(item))
    return out


def _credential_invalid_evidence(payload: Any, snippet: str) -> bool:
    """响应体是否明确指向 API Key 无效（逐个字符串值独立匹配，不跨字段拼接）。"""
    if isinstance(payload, (dict, list, str)):
        texts = [text.lower() for text in _collect_strings(payload)]
        return any(marker in text for text in texts for marker in _INVALID_MARKERS)
    lowered = (snippet or "").lower()
    return any(marker in lowered for marker in _MACHINE_MARKERS)


def _permission_evidence(payload: Any) -> bool:
    if not isinstance(payload, (dict, list, str)):
        return False
    texts = [text.lower() for text in _collect_strings(payload)]
    return any(marker in text for text in texts for marker in _PERMISSION_MARKERS)


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]
    errors: list[str] = []
    if not _field(data, "api_key"):
        errors.append("API Key 不能为空")
    base_url = _field(data, "base_url")
    if base_url and not _valid_base_url(base_url):
        errors.append("Base URL 需为 http:// 或 https:// 开头的有效地址")
    return errors


def _identity_fields(payload: dict) -> dict[str, Any]:
    """从顶层及常见嵌套容器里提取非空身份字段（仅标量）。"""
    found: dict[str, Any] = {}
    containers = [payload]
    for key in ("user", "account", "data"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
    for source in containers:
        for key in _IDENTITY_KEYS:
            if key in found:
                continue
            value = source.get(key)
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                continue
            text = str(value).strip()
            if not text:
                continue
            found[key] = value if isinstance(value, int) else text
    return found


def _account_info(identity: dict[str, Any]) -> dict | None:
    info: dict[str, Any] = {}
    email = identity.get("email") or identity.get("userEmail")
    if email:
        info["email"] = email
    name = identity.get("name")
    if not name:
        parts = [identity.get("userFirstName"), identity.get("userLastName")]
        name = " ".join(str(p).strip() for p in parts if p and str(p).strip()) or None
    if name:
        info["name"] = name
    for key in ("id", "userId", "user_id", "sub"):
        if key in identity:
            info["user_id"] = identity[key]
            break
    if identity.get("apiKeyName"):
        info["key_name"] = identity["apiKeyName"]
    if "username" in identity:
        info["username"] = identity["username"]
    elif "login" in identity:
        info["username"] = identity["login"]
    return info or None


def _verify_cursor(base_url: str, api_key: str) -> VerifyResult:
    url = base_url.rstrip("/") + ME_PATH
    with make_client() as client:
        resp = client.get(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": "Keyrealm",
            },
        )
    status = resp.status_code
    raw_payload = json_any(resp)
    snippet = _redact(body_snippet(resp), api_key)

    if status >= 500:
        return VerifyResult(
            status="error",
            message=f"Cursor 服务端错误 (HTTP {status})，无法判定凭证状态",
        )

    if status == 200:
        payload = raw_payload if isinstance(raw_payload, dict) else None
        if payload is None:
            return VerifyResult(
                status="error",
                message="HTTP 200 但回包不是预期的 JSON（可能是门户页或代理拦截），"
                        "无法确认凭证状态",
            )
        identity = _identity_fields(payload)
        if not any(key in identity for key in _STRONG_IDENTITY_KEYS):
            return VerifyResult(
                status="error",
                message="HTTP 200 但回包缺少 email / id 等账号字段（不是预期的用户信息），"
                        "无法确认凭证状态",
            )
        return VerifyResult(
            status="valid",
            message="凭证有效",
            account_info=_account_info(identity),
        )

    if status in (401, 403):
        if _credential_invalid_evidence(raw_payload, snippet):
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
        if status == 403 and _permission_evidence(raw_payload):
            message = "凭据已认证但权限不足 (HTTP 403)"
            if snippet:
                message = f"{message}: {snippet}"
            return VerifyResult(status="restricted", message=message)
        message = f"无法确认凭证状态 (HTTP {status})：响应未给出明确的凭据无效证据"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)

    if status == 429:
        return VerifyResult(
            status="error",
            message="请求被限流 (HTTP 429)，暂时无法确认凭证状态",
        )

    return _unconfirmed(status, snippet)


@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    api_key = _field(data, "api_key")
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")
    base_url = _base_url(data)
    if not _valid_base_url(base_url):
        return VerifyResult(
            status="error",
            message="Base URL 格式无效（需以 http:// 或 https:// 开头）",
        )
    return _verify_cursor(base_url, api_key)


def get_display_summary(data) -> str:
    return NAME


# ── 可选操作：账号 / 模型 / 云智能体（均为只读） ──────────

def _headers(api_key: str) -> dict:
    return {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "Keyrealm",
    }


def _text(value: Any) -> str:
    return "—" if value is None or value == "" else str(value)


def _int_param(value: Any, default: int, low: int, high: int | None = None) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if high is not None:
        number = min(number, high)
    return max(number, low)


def _action_error(resp: Any, api_key: str, what: str) -> str:
    status = resp.status_code
    snippet = _redact(body_snippet(resp), api_key)
    if status == 401:
        message = "鉴权失败或凭证无效 (HTTP 401)"
    elif status == 403:
        message = "请求被拒绝 (HTTP 403)，可能权限不足或触发限流"
    elif status == 404:
        message = f"未找到资源 (HTTP 404)：{what}"
    elif status == 429:
        message = "请求被限流 (HTTP 429)，请稍后重试"
    elif status >= 500:
        message = f"Cursor 服务端错误 (HTTP {status})"
    else:
        message = f"{what}失败 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return message


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含有效 API Key 与 Base URL 时才提供）。"""
    data = data or {}
    if not _field(data, "api_key"):
        return []
    if not _valid_base_url(_base_url(data)):
        return []
    return [
        {
            "id": "account_info",
            "name": "账号信息",
            "kind": "list",
            "group": "账户",
            "order": 10,
            "submit": "刷新",
            "description": "查看当前 API Key 对应的账号 / Key 信息（只读）",
            "columns": [
                {"key": "field", "label": "字段", "width": 140},
                {"key": "value", "label": "值"},
            ],
            "empty_text": "未获取到账号信息",
        },
        {
            "id": "list_models",
            "name": "模型列表",
            "kind": "list",
            "group": "模型",
            "order": 20,
            "submit": "刷新",
            "description": "Cursor 推荐的模型 ID 列表（只读）",
            "columns": [
                {"key": "model", "label": "模型", "mono": True},
            ],
            "empty_text": "未获取到模型列表",
        },
        {
            "id": "list_agents",
            "name": "云智能体",
            "kind": "list",
            "group": "智能体",
            "order": 30,
            "submit": "刷新",
            "description": "查询 Cloud Agents 列表（只读，支持分页）",
            "fields": [
                {"key": "limit", "label": "每页条数", "type": "number", "default": "20",
                 "hint": "1-100"},
                {"key": "cursor", "label": "分页游标", "type": "text",
                 "placeholder": "留空从第一页开始"},
            ],
            "columns": [
                {"key": "id", "label": "ID", "mono": True, "width": 220},
                {"key": "name", "label": "名称"},
                {"key": "status", "label": "状态", "width": 100, "type": "tag",
                 "tag_types": {"RUNNING": "info", "FINISHED": "success",
                               "ERROR": "danger", "CREATING": "warning",
                               "IDLE": "info"}},
                {"key": "repository", "label": "仓库", "width": 220},
                {"key": "ref", "label": "分支", "width": 100, "mono": True},
                {"key": "created_at", "label": "创建时间", "width": 170},
                {"key": "lines_added", "label": "新增行", "width": 80, "type": "number"},
                {"key": "files_changed", "label": "变更文件", "width": 90, "type": "number"},
            ],
            "row_actions": [
                {"id": "get_agent", "label": "详情", "params": {"id": "$row.id"}},
            ],
            "empty_text": "没有云智能体",
        },
        {
            "id": "get_agent",
            "name": "智能体详情",
            "kind": "list",
            "group": "智能体",
            "order": 40,
            "submit": "查询",
            "description": "查看单个云智能体的状态与来源 / 目标信息（只读）",
            "fields": [
                {"key": "id", "label": "智能体 ID", "type": "text", "required": True,
                 "placeholder": "bc-..."},
            ],
            "columns": [
                {"key": "field", "label": "字段", "width": 160},
                {"key": "value", "label": "值"},
            ],
            "empty_text": "未获取到智能体信息",
        },
    ]


def _account_detail_rows(payload: dict) -> list[dict]:
    identity = _identity_fields(payload)
    first = identity.get("userFirstName")
    last = identity.get("userLastName")
    full_name = identity.get("name") or " ".join(
        str(part).strip() for part in (first, last) if part and str(part).strip()
    )
    user_id = None
    for key in ("id", "userId", "user_id", "sub"):
        if key in identity:
            user_id = identity[key]
            break
    return [
        {"field": "Key 名称", "value": _text(identity.get("apiKeyName"))},
        {"field": "邮箱", "value": _text(identity.get("email") or identity.get("userEmail"))},
        {"field": "姓名", "value": _text(full_name)},
        {"field": "用户 ID", "value": _text(user_id)},
        {"field": "创建时间", "value": _text(payload.get("createdAt") or payload.get("created_at"))},
    ]


def _agent_rows(payload: dict) -> list[dict]:
    rows: list[dict] = []
    agents = payload.get("agents")
    if not isinstance(agents, list):
        return rows
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        source = agent.get("source") if isinstance(agent.get("source"), dict) else {}
        lines_added = agent.get("linesAdded")
        files_changed = agent.get("filesChanged")
        rows.append({
            "id": agent.get("id") or "—",
            "name": agent.get("name") or "—",
            "status": agent.get("status") or "—",
            "repository": source.get("repository") or "—",
            "ref": source.get("ref") or "—",
            "created_at": agent.get("createdAt") or "—",
            "lines_added": lines_added if isinstance(lines_added, int) else "—",
            "files_changed": files_changed if isinstance(files_changed, int) else "—",
        })
    return rows


def _agent_detail_rows(agent: dict) -> list[dict]:
    source = agent.get("source") if isinstance(agent.get("source"), dict) else {}
    target = agent.get("target") if isinstance(agent.get("target"), dict) else {}
    return [
        {"field": "ID", "value": _text(agent.get("id"))},
        {"field": "名称", "value": _text(agent.get("name"))},
        {"field": "状态", "value": _text(agent.get("status"))},
        {"field": "仓库", "value": _text(source.get("repository"))},
        {"field": "分支", "value": _text(source.get("ref"))},
        {"field": "源 PR", "value": _text(source.get("prUrl"))},
        {"field": "目标地址", "value": _text(target.get("url"))},
        {"field": "目标分支", "value": _text(target.get("branchName"))},
        {"field": "目标 PR", "value": _text(target.get("prUrl"))},
        {"field": "创建时间", "value": _text(agent.get("createdAt"))},
        {"field": "新增行数", "value": _text(agent.get("linesAdded"))},
        {"field": "变更文件数", "value": _text(agent.get("filesChanged"))},
    ]


def _api_get(client: Any, base_url: str, path: str, api_key: str, params: dict | None = None):
    return client.get(
        base_url.rstrip("/") + path,
        params=params or None,
        headers=_headers(api_key),
    )


def _run_list(action_id: str, params: dict, base_url: str, api_key: str) -> dict:
    if action_id == "account_info":
        with make_client() as client:
            resp = _api_get(client, base_url, ME_PATH, api_key)
        if resp.status_code != 200:
            return {"ok": False, "error": _action_error(resp, api_key, "查询账号信息")}
        payload = json_any(resp)
        if not isinstance(payload, dict):
            return {"ok": False, "error": (
                "HTTP 200 但回包不是预期的 JSON（可能是门户页或代理拦截），"
                "无法确认账号信息")}
        identity = _identity_fields(payload)
        if not any(key in identity for key in _STRONG_IDENTITY_KEYS):
            return {"ok": False, "error": (
                "HTTP 200 但回包缺少 userEmail / apiKeyName 等账号字段"
                "（不是预期的 Cursor 用户信息），无法确认账号信息")}
        rows = _account_detail_rows(payload)
        return {"ok": True, "rows": rows, "total": len(rows)}

    if action_id == "list_models":
        with make_client() as client:
            resp = _api_get(client, base_url, "/v0/models", api_key)
        if resp.status_code != 200:
            return {"ok": False, "error": _action_error(resp, api_key, "查询模型列表")}
        payload = json_any(resp)
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return {"ok": False, "error": (
                "模型列表响应格式异常（HTTP 200）：不是预期的 JSON 对象"
                "（缺少 models 数组，可能是门户页或代理拦截）")}
        rows = [{"model": str(item)} for item in models
                if isinstance(item, (str, int, float)) and str(item).strip()]
        return {"ok": True, "rows": rows, "total": len(rows)}

    if action_id == "list_agents":
        limit = _int_param(params.get("limit"), 20, 1, 100)
        query: dict[str, Any] = {"limit": limit}
        cursor = (params.get("cursor") or "").strip()
        if cursor:
            query["cursor"] = cursor
        with make_client() as client:
            resp = _api_get(client, base_url, "/v0/agents", api_key, params=query)
        if resp.status_code != 200:
            return {"ok": False, "error": _action_error(resp, api_key, "查询智能体列表")}
        payload = json_any(resp)
        if not isinstance(payload, dict) or not isinstance(payload.get("agents"), list):
            return {"ok": False, "error": (
                "智能体列表响应格式异常（HTTP 200）：不是预期的 JSON 对象"
                "（缺少 agents 数组，可能是门户页或代理拦截）")}
        rows = _agent_rows(payload)
        has_more = bool(payload.get("nextCursor")) or len(rows) >= limit
        return {
            "ok": True,
            "rows": rows,
            "total": len(rows),
            "has_more": has_more,
            "empty_text": "没有云智能体",
        }

    if action_id == "get_agent":
        agent_id = (params.get("id") or "").strip()
        if not agent_id:
            return {"ok": False, "error": "缺少智能体 ID"}
        with make_client() as client:
            resp = _api_get(client, base_url, f"/v0/agents/{quote(agent_id, safe='')}", api_key)
        if resp.status_code != 200:
            return {"ok": False, "error": _action_error(resp, api_key, f"智能体 {agent_id}")}
        payload = json_any(resp)
        if not isinstance(payload, dict) or not (payload.get("id") or payload.get("status")):
            return {"ok": False, "error": "智能体详情响应格式异常（不是预期的 JSON 对象）"}
        rows = _agent_detail_rows(payload)
        return {"ok": True, "rows": rows, "total": len(rows)}

    return {"ok": False, "error": "未知操作"}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作：账号信息 / 模型列表 / 智能体列表 / 智能体详情（绝不回显密钥）。"""
    data = data or {}
    params = params or {}
    api_key = _field(data, "api_key")
    if not api_key:
        return {"ok": False, "error": "缺少 API Key"}
    base_url = _base_url(data)
    if not _valid_base_url(base_url):
        return {"ok": False, "error": "Base URL 格式无效（需以 http:// 或 https:// 开头）"}
    params = {k: v for k, v in params.items() if k in ("limit", "cursor", "id")}
    try:
        return _run_list(action_id, params, base_url, api_key)
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}
