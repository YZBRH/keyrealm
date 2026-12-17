"""Gitee 私人令牌验证插件（plugins/dev/ 类别下的独立子插件）。

只读校验：``GET https://gitee.com/api/v5/user?access_token=<token>``，200 且回包是
预期的 Gitee 用户 JSON（含非空 ``login`` 或 ``id``）才判 ``valid``，并从 ``login`` /
``id`` / ``name`` 提取账号信息；查询串里的令牌与回显到错误正文的令牌统一脱敏。

判定口径：
- 5xx 一律 ``error``（不据响应体判有效 / 无效）；
- 401/403 仅在正文给出明确凭据无效证据（机器可读错误码 / 明确点名令牌无效的文案）时
  判 ``invalid``；403 的 JSON 证据指明权限 / 范围不足时判 ``restricted``；其余（裸
  401/403、HTML、WAF 页、泛化文案）一律 ``error``，避免把有效令牌误报成失效；
- 429 按限流归 ``error``；超时 / 网络异常由 ``guarded`` 兜底。

仅从框架层 backend.plugin_sdk 复用通用工具。
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote, quote_plus

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    guarded,
    json_any,
    make_client,
    mask_secret,
)

NAME = "Gitee"
TOKEN_FIELD = "access_token"
ENDPOINT = "https://gitee.com/api/v5/user"

# 4xx 响应体里明确指向凭据无效的证据（大小写不敏感）：
# 机器可读错误码 + 明确点名令牌无效的固定文案；不收泛化的 unauthorized / forbidden。
_INVALID_MARKERS = (
    "invalid_api_key",
    "invalid api key",
    "invalid_client",
    "invalid_credentials",
    "invalid_token",
    "token_expired",
    "authentication_error",
    "invalid_grant",
    "unauthorized_client",
    "invalid_access_token",
    "invalid access token",
    "access token is invalid",
    "access token invalid",
    "私人令牌无效",
    "无效令牌",
    "令牌无效",
)
# 非 JSON（HTML / 纯文本）只认不可能出现在普通 WAF 页面上的机器可读码。
_MACHINE_MARKERS = (
    "invalid_api_key",
    "invalid_client",
    "invalid_token",
    "invalid_credentials",
    "invalid_grant",
    "unauthorized_client",
    "invalid_access_token",
)
# 403 JSON 正文中指向「已认证但权限不足」的证据。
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


def _redact(text: str, secret: str) -> str:
    """把正文里回显的令牌（含 URL 编码形态）替换为脱敏展示。"""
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
    """递归收集 JSON 结构中的所有字符串值（dict / list / 顶层字符串）。"""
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
    """响应体是否明确指向令牌无效（逐个字符串值独立匹配，不跨字段拼接）。"""
    if isinstance(payload, (dict, list, str)):
        texts = [text.lower() for text in _collect_strings(payload)]
        return any(marker in text for text in texts for marker in _INVALID_MARKERS)
    lowered = (snippet or "").lower()
    return any(marker in lowered for marker in _MACHINE_MARKERS)


def _permission_evidence(payload: Any) -> bool:
    """403 的 JSON 正文是否指明权限 / 范围不足。"""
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
    if not _field(data, TOKEN_FIELD):
        errors.append("私人令牌不能为空")
    return errors


def _account_info(payload: dict) -> dict | None:
    info: dict[str, Any] = {}
    login = payload.get("login")
    if isinstance(login, str) and login.strip():
        info["username"] = login.strip()
    uid = payload.get("id")
    if isinstance(uid, (int, str)) and not isinstance(uid, bool) and str(uid).strip():
        info["user_id"] = uid if isinstance(uid, int) else str(uid).strip()
    name = payload.get("name")
    if isinstance(name, str) and name.strip():
        info["name"] = name.strip()
    return info or None


def _verify_gitee(token: str) -> VerifyResult:
    with make_client() as client:
        resp = client.get(
            ENDPOINT,
            params={"access_token": token},
            headers={"Accept": "application/json", "User-Agent": "Keyrealm"},
        )
    status = resp.status_code
    raw_payload = json_any(resp)
    snippet = _redact(body_snippet(resp), token)

    if status >= 500:
        return VerifyResult(
            status="error",
            message=f"Gitee 服务端错误 (HTTP {status})，无法判定凭证状态",
        )

    if status == 200:
        payload = raw_payload if isinstance(raw_payload, dict) else None
        if payload is None:
            return VerifyResult(
                status="error",
                message="HTTP 200 但回包不是预期的 JSON（可能是门户页或代理拦截），"
                        "无法确认凭证状态",
            )
        login = payload.get("login")
        uid = payload.get("id")
        has_login = isinstance(login, str) and bool(login.strip())
        has_id = (
            isinstance(uid, (int, str))
            and not isinstance(uid, bool)
            and bool(str(uid).strip())
        )
        if not (has_login or has_id):
            return VerifyResult(
                status="error",
                message="HTTP 200 但回包缺少 login / id（不是预期的 Gitee 用户信息），"
                        "无法确认凭证状态",
            )
        return VerifyResult(
            status="valid",
            message="凭证有效",
            account_info=_account_info(payload),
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
            message="请求被 Gitee 限流 (HTTP 429)，暂时无法确认凭证状态",
        )

    return _unconfirmed(status, snippet)


@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    token = _field(data, TOKEN_FIELD)
    if not token:
        return VerifyResult(status="invalid", message="私人令牌为空")
    return _verify_gitee(token)


def get_display_summary(data) -> str:
    return NAME
