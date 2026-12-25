"""TikHub 社媒数据 API Key 验证插件（plugins/api/ 类别下的独立子插件）。

自带完整的校验与展示逻辑，只复用框架层 backend.plugin_sdk 的通用工具。

- **验证**：``GET /api/v1/tikhub/user/get_user_info``。HTTP 200 且业务码 ``code == 200``
  判有效；401/403 先读响应体，**明确指向 API Key 无效**才判 invalid，仅是权限/作用域受限
  判 restricted，其余一律 error。
- **附加信息**：验证通过后 best-effort 展示账户余额（USD）与邮箱（官方响应里的
  ``user_data.balance`` / ``user_data.email``）。
- **操作（只读）**：当前用户信息、单个 TikTok 作品详情（作品 ID 或分享链接二选一）。
  **TikHub 按调用计费**：每个操作都会发起一次 API 请求；作品详情端点官方明确按次扣费，
  用户信息端点是否扣费以官方说明为准。

参考文档：https://docs.tikhub.io/186826050e0.md
参考文档：https://docs.tikhub.io/186826104e0.md
参考文档：https://docs.tikhub.io/186826105e0.md
"""
from __future__ import annotations

import json
from typing import Any

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    guarded,
    json_any,
    log_debug,
    make_client,
)

NAME = "TikHub"
DEFAULT_BASE_URL = "https://api.tikhub.io"

USER_INFO_PATH = "/api/v1/tikhub/user/get_user_info"
VIDEO_BY_ID_PATH = "/api/v1/tiktok/app/v3/fetch_one_video"
VIDEO_BY_URL_PATH = "/api/v1/tiktok/app/v3/fetch_one_video_by_share_url"

# 响应体明确指向「这把 Key 无效 / 过期」的措辞；命中才算 invalid。
# 真实响应形如 ``{"detail": {"message": "Invalid API token...", "message_zh": "无效的API令牌"}}``；
# 判定统一小写后做子串匹配。
_INVALID_KEY_HINTS = (
    "invalid api key",
    "invalid api_key",
    "api key is invalid",
    "api key not found",
    "api key has expired",
    "invalid api token",
    "api token has expired",
    "invalid token",
    "token expired",
    "invalid authentication",
    "authentication failed",
    "not authenticated",
    "无效的 api",
    "无效的api令牌",
    "api key 无效",
    "密钥无效",
    "认证失败",
    "令牌过期",
)

# 权限 / 作用域类措辞：401/403 里出现它们时是「已识别凭据但没这个权限」，
# 判 restricted，而不是 invalid。
_PERMISSION_HINTS = (
    "permission",
    "forbidden",
    "scope",
    "not allowed",
    "access denied",
    "not authorized",
    "权限",
    "作用域",
    "无权",
)

# 欠费不是凭据失效：402 或文案明确「余额不足」时仍判 valid，把原因写进 message。
_INSUFFICIENT_BALANCE_HINTS = (
    "insufficient balance",
    "insufficient_balance",
    "insufficient funds",
    "insufficient credits",
    "balance is insufficient",
    "not enough balance",
    "余额不足",
    "欠费",
)


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if abs(result) < float("inf") else None



def _looks_like_html(text: str) -> bool:
    stripped = text.lstrip().lower()
    return stripped.startswith("<") and ">" in stripped


def _payload_texts(payload: Any, resp) -> list[str]:
    """递归提取已解析 JSON 里的字符串值（逐值小写），供关键字判定。

    只看字符串**值**、不看键名：``{"permission": false}`` 里的键 ``permission``
    不是「权限语义」证据，不能据此判 restricted。原始正文仅在响应不是可解析
    JSON（HTML / 空体 / 纯文本）时作为兜底；HTML 页面文本不作为 JSON 证据。
    """
    parts: list[str] = []

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(node, dict):
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth + 1)
        elif isinstance(node, str) and not _looks_like_html(node):
            parts.append(node.lower())

    if isinstance(payload, dict) and payload:
        walk(payload)
        return parts
    if isinstance(payload, list) and payload:
        walk(payload)
        return parts
    if isinstance(payload, str) and payload.strip():
        walk(payload)
        return parts
    snippet = body_snippet(resp)
    return [snippet.lower()] if snippet else []


def _strings_have_hint(texts: list[str], hints) -> bool:
    return any(hint in text for text in texts for hint in hints)


def _looks_like_invalid_key(text: str) -> bool:
    # 先排除权限 / 作用域语义：「Invalid token scope」既含 invalid token，也明确指向 scope，
    # 应判 restricted 而不是 invalid。
    if _looks_like_permission(text):
        return False
    return any(hint in text for hint in _INVALID_KEY_HINTS)


def _looks_like_permission(text: str) -> bool:
    return any(hint in text for hint in _PERMISSION_HINTS)


# 403 只有带可解析 JSON 错误字段时才可能是「已认证但权限不足」；HTML / 空体 / 非 JSON
# 更像 WAF、门户页或代理拦截，不能据此判 restricted。
_ERROR_FIELDS = ("code", "message", "message_zh", "error", "detail", "msg")


def _has_error_fields(payload: Any) -> bool:
    if not isinstance(payload, dict) or not payload:
        return False
    return any(payload.get(key) not in (None, "", [], {}) for key in _ERROR_FIELDS)


def _has_json_error_shape(payload: Any) -> bool:
    """可解析且非空的 JSON 错误体（对象需带错误字段；数组 / 字符串非空即可）。"""
    if isinstance(payload, dict):
        return _has_error_fields(payload)
    if isinstance(payload, list):
        return bool(payload)
    if isinstance(payload, str):
        return bool(payload.strip())
    return False


def _is_insufficient_balance(code: int | None, payload: Any, resp) -> bool:
    """402 或响应文案明确表示余额不足 / 欠费；5xx 是服务端故障，不据此判欠费。"""
    status = getattr(resp, "status_code", None)
    if isinstance(status, int) and status >= 500:
        return False
    if code == 402:
        return True
    return _strings_have_hint(_payload_texts(payload, resp), _INSUFFICIENT_BALANCE_HINTS)


def _insufficient_balance_result(payload: Any, label: str) -> VerifyResult:
    """欠费仍算有效凭据：状态 valid，原因写进 message（PLUGIN_GUIDE §3）。"""
    detail = _business_error_message(payload)
    return VerifyResult(
        status="valid",
        message=f"凭证有效，但账户余额不足（欠费，{label}）：{detail}；充值后即可正常调用",
        account_info=_account_info(payload),
    )


def _business_code(payload: Any) -> int | None:
    """业务码只接受整数（排除 bool）或数字字符串；浮点 / 布尔 / 其它 → None。

    真实响应里 ``code`` 是整数 ``200``；``200.0`` 这类浮点形状不代表成功，
    也避免 ``False == 0`` 被误判成业务码 0。
    """
    if not isinstance(payload, dict):
        return None
    code = payload.get("code")
    if isinstance(code, bool) or code is None:
        return None
    if isinstance(code, int):
        return code
    if isinstance(code, str):
        try:
            return int(code.strip())
        except (TypeError, ValueError):
            return None
    return None


def _failure(code: int, payload: Any, resp, source: str) -> VerifyResult:
    """按状态码 / 业务码分层判定：明确鉴权失败才 invalid，权限受限判 restricted，
    两者都无证据时 error（不把 403 一律当权限受限）。"""
    label = f"{source} {code}"
    texts = _payload_texts(payload, resp)
    if code == 403:
        if not _has_json_error_shape(payload):
            return VerifyResult(
                status="error",
                message=f"无法确认凭证状态（{label}）：响应不是可解析的 JSON 错误体"
                        "（可能被 WAF/门户拦截）",
            )
        # 权限 / 作用域语义优先于 invalid（与操作层 _action_error 一致）：
        # 「token is invalid or insufficient scope」应判 restricted，不是 invalid。
        if _strings_have_hint(texts, _PERMISSION_HINTS):
            return VerifyResult(status="restricted", message=f"凭据已认证但权限受限（{label}）")
        if _strings_have_hint(texts, _INVALID_KEY_HINTS):
            return VerifyResult(status="invalid", message=f"凭证无效（{label}）")
        # 错误体未点名权限或密钥失效证据时无法归因，不能推断为 restricted。
        return VerifyResult(
            status="error",
            message=f"无法确认凭证状态（{label}）：403 未给出权限或密钥失效证据",
        )
    if code == 401:
        # 与 403 同口径：只有可解析的非空 JSON 错误体才有资格区分
        # 「权限受限 / 密钥无效」；HTML / 空体 / 非 JSON 可能是 WAF / 门户拦截。
        if not _has_json_error_shape(payload):
            return VerifyResult(
                status="error",
                message=f"无法确认凭证状态（{label}）：响应不是可解析的 JSON 错误体"
                        "（可能被 WAF/门户拦截）",
            )
        if _strings_have_hint(texts, _PERMISSION_HINTS):
            return VerifyResult(status="restricted", message=f"凭据已认证但权限受限（{label}）")
        if _strings_have_hint(texts, _INVALID_KEY_HINTS):
            return VerifyResult(status="invalid", message=f"凭证无效（{label}）")
        return VerifyResult(status="error", message=f"无法确认凭证状态（{label}）")
    snippet = body_snippet(resp)
    message = f"无法确认凭证状态（{label}）"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def _account_info(payload: Any) -> dict | None:
    """从 user_data 里取可展示的账户信息；余额单位是 USD。"""
    if not isinstance(payload, dict):
        return None
    user = payload.get("user_data")
    if not isinstance(user, dict):
        return None
    info: dict[str, Any] = {}
    balance = _as_float(user.get("balance"))
    if balance is not None:
        info["balance"] = balance
        info["currency"] = "USD"
    free_credit = _as_float(user.get("free_credit"))
    if free_credit is not None:
        info["免费额度"] = f"{free_credit:.2f} USD"
    email = user.get("email")
    if isinstance(email, str) and email.strip():
        info["email"] = email.strip()
    return info or None


def _verify_tikhub(base_url: str, api_key: str) -> VerifyResult:
    url = base_url.rstrip("/") + USER_INFO_PATH
    with make_client() as client:
        resp = client.get(url, headers={"Authorization": f"Bearer {api_key}"})
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None

    if status == 200:
        code = _business_code(payload)
        if code == 200:
            message = "凭证有效"
            user = payload.get("user_data") if isinstance(payload, dict) else None
            if isinstance(user, dict) and (
                user.get("account_disabled") is True or user.get("is_active") is False
            ):
                message = "凭证有效，但账户已停用"
            key_data = payload.get("api_key_data") if isinstance(payload, dict) else None
            key_status = key_data.get("api_key_status") if isinstance(key_data, dict) else None
            if key_status is not None and key_status != 1:
                message = f"{message}（API Key 状态码 {key_status}）"
            return VerifyResult(
                status="valid",
                message=message,
                account_info=_account_info(payload),
            )
        if _is_insufficient_balance(code, raw_payload, resp):
            return _insufficient_balance_result(
                payload, f"业务码 {code}" if code is not None else "响应提示欠费")
        if code in (401, 403):
            return _failure(code, raw_payload, resp, "业务码")
        snippet = body_snippet(resp)
        detail = f"（业务码 {code}）" if code is not None else ""
        message = f"接口返回异常{detail}"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)

    if status >= 500:
        snippet = body_snippet(resp)
        message = f"无法确认凭证状态（HTTP {status}）"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    if status == 402 or _is_insufficient_balance(None, raw_payload, resp):
        return _insufficient_balance_result(payload, f"HTTP {status}")
    if status in (401, 403):
        return _failure(status, raw_payload, resp, "HTTP")
    snippet = body_snippet(resp)
    message = f"无法确认凭证状态（HTTP {status}）"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def validate(data):
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]

    errors: list[str] = []

    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        errors.append("API Key 不能为空")

    base_url = (data.get("base_url") or "").strip()
    if base_url and not base_url.startswith(("http://", "https://")):
        errors.append("Base URL 需以 http:// 或 https:// 开头")

    return errors


@guarded
def verify(data):
    """验证 TikHub API Key 是否有效（会发起一次 API 请求）。"""
    data = data or {}

    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL

    return _verify_tikhub(base_url, api_key)


# ── 可选操作：当前用户信息 / 单个作品详情（均为只读、单次请求、按调用计费） ──

def actions(data):
    """声明可用操作（凭据含 api_key 时提供）。"""
    data = data or {}
    if not (data.get("api_key") or "").strip():
        return []
    return [
        {
            "id": "user_info",
            "name": "当前用户信息",
            "kind": "form",
            "group": "账户",
            "order": 10,
            "submit": "查询",
            "description": "查看 API Key 与账户余额；会发起一次 API 请求，扣费以官方端点说明为准",
            "fields": [],
        },
        {
            "id": "video_detail",
            "name": "作品详情",
            "kind": "form",
            "group": "数据",
            "order": 20,
            "submit": "查询",
            "description": "按 TikTok 作品 ID 或分享链接查询只读详情；该端点按调用计费",
            "fields": [
                {"key": "target", "label": "作品 ID 或分享链接", "type": "text",
                 "required": True,
                 "placeholder": "7350810998023949599 或 https://www.tiktok.com/t/..."},
            ],
        },
    ]


def _request(base_url: str, api_key: str, path: str, params: dict) -> Any:
    url = base_url.rstrip("/") + path
    with make_client() as client:
        return client.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            params=params,
        )


def _action_error(status: int, payload: Any, resp) -> dict:
    texts = _payload_texts(payload, resp)
    if status >= 500:
        snippet = body_snippet(resp)
        message = f"查询失败（HTTP {status}）"
        if snippet:
            message = f"{message}: {snippet}"
        return {"ok": False, "error": message}
    if status == 402 or _is_insufficient_balance(None, payload, resp):
        return {"ok": False,
                "error": f"账户余额不足（欠费，HTTP {status}），请充值后重试"}
    if status in (401, 403):
        # 与 verify 同口径：401/403 都先要求可解析的非空 JSON 错误体，
        # 否则无法区分「权限受限 / 密钥无效」，只能报无法确认。
        if not _has_json_error_shape(payload):
            return {"ok": False,
                    "error": f"无法确认（HTTP {status}）：响应不是可解析的 JSON 错误体"
                             "（可能被 WAF/门户拦截）"}
        # 权限 / 作用域语义优先于 invalid：同时命中时按权限不足处理。
        if _strings_have_hint(texts, _PERMISSION_HINTS):
            return {"ok": False, "error": f"权限不足或作用域受限（HTTP {status}）"}
        if _strings_have_hint(texts, _INVALID_KEY_HINTS):
            return {"ok": False, "error": f"鉴权失败：API Key 无效（HTTP {status}）"}
        if status == 403:
            # 与 verify 一致：错误体未点名权限或密钥失效证据时无法归因，报 error。
            return {"ok": False, "error": f"无法确认失败原因（HTTP {status}）："
                                          "403 未给出权限或密钥失效证据"}
        return {"ok": False, "error": f"无法确认失败原因（HTTP {status}）："
                                      "响应未提供密钥失效或权限不足的证据"}
    snippet = body_snippet(resp)
    message = f"查询失败（HTTP {status}）"
    if snippet:
        message = f"{message}: {snippet}"
    return {"ok": False, "error": message}


def _business_error_message(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("message_zh", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        if isinstance(detail, dict):
            for key in ("message_zh", "message"):
                value = detail.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    code = _business_code(payload)
    return f"接口返回业务码 {code}" if code is not None else "接口返回异常"


def _format_user_info(payload: Any) -> str:
    data = payload if isinstance(payload, dict) else {}
    key_data = data.get("api_key_data") if isinstance(data.get("api_key_data"), dict) else {}
    user = data.get("user_data") if isinstance(data.get("user_data"), dict) else {}

    lines: list[str] = []
    if key_data:
        name = key_data.get("api_key_name")
        if name:
            lines.append(f"API Key 名称：{name}")
        status = key_data.get("api_key_status")
        if status is not None:
            lines.append(f"API Key 状态码：{status}")
        scopes = key_data.get("api_key_scopes")
        if isinstance(scopes, list) and scopes:
            lines.append("作用域：" + "、".join(str(s) for s in scopes))
        created = key_data.get("created_at")
        if created:
            lines.append(f"创建时间：{created}")
        if "expires_at" in key_data:
            expires = key_data["expires_at"]
            if expires is None:
                lines.append("过期时间：永不过期")
            elif isinstance(expires, str) and expires.strip():
                lines.append(f"过期时间：{expires}")
    if user:
        email = user.get("email")
        if email:
            verified = user.get("email_verified")
            suffix = ""
            if isinstance(verified, bool):
                suffix = "（已验证）" if verified else "（未验证）"
            lines.append(f"邮箱：{email}{suffix}")
        balance = _as_float(user.get("balance"))
        if balance is not None:
            lines.append(f"余额：{balance:.2f} USD")
        free_credit = _as_float(user.get("free_credit"))
        if free_credit is not None:
            lines.append(f"免费额度：{free_credit:.2f} USD")
        disabled = user.get("account_disabled")
        active = user.get("is_active")
        if disabled is True or active is False:
            lines.append("账户状态：已停用")
        elif disabled is False or active is True:
            lines.append("账户状态：正常")
    if not lines:
        return "查询成功，但响应中没有可展示的账户字段"
    return "\n".join(lines)


def _load_data(payload: Any) -> Any:
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, str):
        try:
            return json.loads(data)
        except (TypeError, ValueError):
            return data
    return data


def _find_aweme(obj: Any, depth: int = 0) -> dict | None:
    """在多层嵌套的响应里找作品对象（TikTok/Douyin 的 aweme_detail 等）。"""
    if depth > 8:
        return None
    if isinstance(obj, dict):
        stats = obj.get("statistics")
        if isinstance(stats, dict) and ("aweme_id" in obj or "desc" in obj):
            return obj
        for value in obj.values():
            if isinstance(value, (dict, list)):
                found = _find_aweme(value, depth + 1)
                if found is not None:
                    return found
    elif isinstance(obj, list):
        for item in obj[:5]:
            found = _find_aweme(item, depth + 1)
            if found is not None:
                return found
    return None


def _format_aweme(aweme: dict) -> str:
    lines: list[str] = []
    aweme_id = aweme.get("aweme_id")
    if aweme_id:
        lines.append(f"作品 ID：{aweme_id}")
    author = aweme.get("author")
    if isinstance(author, dict):
        nickname = author.get("nickname") or author.get("unique_id")
        unique_id = author.get("unique_id")
        if nickname and unique_id and unique_id != nickname:
            lines.append(f"作者：{nickname}（@{unique_id}）")
        elif nickname:
            lines.append(f"作者：{nickname}")
    desc = aweme.get("desc")
    if isinstance(desc, str) and desc.strip():
        text = desc.strip()
        if len(text) > 200:
            text = text[:200] + "…"
        lines.append(f"描述：{text}")
    stats = aweme.get("statistics")
    if isinstance(stats, dict):
        for label, key in (
            ("播放", "play_count"),
            ("点赞", "digg_count"),
            ("评论", "comment_count"),
            ("分享", "share_count"),
            ("收藏", "collect_count"),
        ):
            value = stats.get(key)
            if isinstance(value, int):
                lines.append(f"{label}：{value:,}")
    if not lines:
        return "查询成功，但响应中没有可展示的作品字段"
    return "\n".join(lines)


def _run_user_info(api_key: str, base_url: str) -> dict:
    resp = _request(base_url, api_key, USER_INFO_PATH, {})
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    if status != 200:
        return _action_error(status, raw_payload, resp)
    code = _business_code(payload)
    if code != 200:
        return {"ok": False, "error": f"查询失败：{_business_error_message(payload)}"}
    return {"ok": True, "output": _format_user_info(payload)}


def _run_video_detail(api_key: str, base_url: str, target: str) -> dict:
    if target.startswith(("http://", "https://")):
        path = VIDEO_BY_URL_PATH
        params = {"share_url": target}
    else:
        path = VIDEO_BY_ID_PATH
        params = {"aweme_id": target}
    resp = _request(base_url, api_key, path, params)
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    if status != 200:
        return _action_error(status, raw_payload, resp)
    code = _business_code(payload)
    if code != 200:
        return {"ok": False, "error": f"查询失败：{_business_error_message(payload)}"}

    data = _load_data(payload)
    aweme = _find_aweme(data)
    if aweme is None:
        message = _business_error_message(payload)
        log_debug(f"TikHub 作品详情未识别到作品字段: {message}")
        return {"ok": True, "output": f"查询成功，但响应中没有可展示的作品字段（{message}）"}
    return {"ok": True, "output": _format_aweme(aweme)}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作；不回显 API Key。"""
    data = data or {}
    params = params or {}
    try:
        api_key = (data.get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "error": "缺少 API Key"}
        base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL

        if action_id == "user_info":
            return _run_user_info(api_key, base_url)
        if action_id == "video_detail":
            target = str(params.get("target") or "").strip()
            if not target:
                return {"ok": False, "error": "请填写作品 ID 或分享链接"}
            return _run_video_detail(api_key, base_url, target)
        return {"ok": False, "error": "未知操作"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def get_display_summary(data):
    """凭据列表中的简短展示文本。"""
    data = data or {}
    base_url = data.get("base_url") or DEFAULT_BASE_URL
    return f"{NAME} | {base_url}"
