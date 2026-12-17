"""Cursor API Key 验证插件（plugins/api/ 类别下的独立子插件）。

只读校验：``GET {base_url}/v0/me``，``Authorization: Bearer <api_key>``。200 且回包是
含用户 / 账号字段（email / name / id / userId 等）的 JSON 对象才判 ``valid``，并只把
email / name / user_id 等非敏感标量放进 account_info。

判定口径：
- 5xx 一律 ``error``（不据响应体判有效 / 无效）；
- 200 必须是预期 JSON 形状（HTML、空对象、错误信封一律 ``error``）；
- 401/403 仅在正文给出明确凭据无效证据（机器可读错误码 / 明确点名 API Key 无效的
  文案）时判 ``invalid``；403 的 JSON 证据指明权限 / 范围不足时判 ``restricted``；
  其余（裸 401/403、HTML、WAF 页、泛化文案）一律 ``error``；
- 429 按限流归 ``error``；超时 / 网络异常由 ``guarded`` 兜底；错误正文中的密钥脱敏。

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
_IDENTITY_KEYS = ("email", "name", "id", "userId", "user_id", "sub", "username", "login")
# 200 响应至少要有其中之一的「强身份」字段；仅有 name 的 JSON 不足以证明是用户信息。
_STRONG_IDENTITY_KEYS = ("email", "id", "userId", "user_id", "sub", "username", "login")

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
    for key in ("email", "name"):
        if key in identity:
            info[key] = identity[key]
    for key in ("id", "userId", "user_id", "sub"):
        if key in identity:
            info["user_id"] = identity[key]
            break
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
