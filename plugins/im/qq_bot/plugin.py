"""QQ 频道机器人凭证验证插件（plugins/im/ 类别下的独立子插件）。

验证：``POST https://api.bot.qq.com/app/getAppAccessToken``
以 appId + clientSecret 换取 AppAccessToken（每次操作内换取一次，不跨操作缓存）。

操作（actions）：

- 频道列表：``GET https://api.bot.qq.com/users/@me/guilds``
- 子频道列表：``GET /guilds/{guild_id}/channels``（频道行右键 / 双击下钻）
- 发送频道消息：``POST /channels/{channel_id}/messages``（写操作，会真实投递）

鉴权按官方当前文档：请求头 ``Authorization: QQBot <access_token>``。旧版域名
``api.sgroup.qq.com`` / ``bots.qq.com`` 仅在官方主机不可达（网络异常、404/405）时回退；
旧版 ``Bot <appid>.<access_token>`` 头也只是 401 时的一次兼容重试（老机器人可能仍认它）。

**密钥卫生**：AppSecret 只出现在换 token 的请求体里；access_token 只放进请求头，
两者都不拼进用户可见提示、不进日志；异常只露类型名。

参考文档：https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/api-use.html
参考文档：https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/access-token.html
参考文档：https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/users_me_guilds.get.html
参考文档：https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/guilds_guild_id_channels.get.html
参考文档：https://bot.q.qq.com/wiki/develop/api-v2/server-inter/channel/message/send.html
"""
from __future__ import annotations

import re

import httpx

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, make_client, safe_json

SERVICE = "qq_bot"
NAME = "QQ 频道机器人"
REQUIRED = (("app_id", "App ID"), ("client_secret", "Client Secret"))
DISPLAY_FIELD = "app_id"

TOKEN_URLS = (
    "https://api.bot.qq.com/app/getAppAccessToken",   # 官方当前文档
    "https://bots.qq.com/app/getAppAccessToken",      # 旧域名，仅在官方主机不可达时回退
)
API_HOSTS = (
    "https://api.bot.qq.com",       # 官方当前文档
    "https://api.sgroup.qq.com",    # 旧域名，仅在官方主机不可达时回退
)
# 换 token 时明确表示 AppID / ClientSecret 无效的业务码（官方错误码表）
_INVALID_TOKEN_CODES = {10004, 100007, 100016}

# 11241 = ErrorWrongToken：token 缺失 / 无效；其余为权限类错误
_WRONG_TOKEN_CODE = 11241
# 权限类错误码 → 各自可操作的提示（不要笼统合并成「申请权限」）
_PERMISSION_HINTS = {
    11253: "没有调用该接口的权限（11253），请到 QQ 开放平台为机器人申请权限",
    11254: "接口被封禁（11254），请检查机器人的接口权限或联系 QQ 平台确认",
    11282: "需要管理员在后台授权（11282），请让频道管理员在后台授权该机器人访问相应接口的权限",
}

_CHANNEL_TYPES = {
    0: "文字",
    2: "语音",
    4: "分组",
    10005: "直播",
    10006: "应用",
    10007: "论坛",
}
_PRIVATE_TYPES = {0: "公开", 1: "管理员可见", 2: "指定成员可见"}
_MAX_ROWS = 200
_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


# 响应正文里的 access_token 值统一脱敏。兼容 JSON 双/单引号键值（冒号或等号两侧
# 可有空格）、查询串形式，以及被 body_snippet 截断后没有闭合引号的值。
_TOKEN_FIELD_RE = re.compile(
    r'(?P<key>"access_?token"|\'access_?token\'|\baccess_?token\b)'
    r'(?P<sep>\s*[:=]\s*)'
    r'(?P<value>'
    r'"(?:[^"\\]|\\.)*"'      # 完整双引号值
    r"|'(?:[^'\\]|\\.)*'"     # 完整单引号值
    r'|"[^"]*\Z'              # 被截断的双引号值
    r"|'[^']*\Z"              # 被截断的单引号值
    r'|[^\s,;&}\]]+'          # 裸值 / 查询串形式
    r')',
    re.IGNORECASE,
)


def _redact_tokens(text) -> str:
    """把正文中的 ``access_token`` 值替换为 ``***``（大小写不敏感）。

    覆盖 JSON 双/单引号键值（冒号或等号两侧允许空格）、查询串
    ``access_token=...``，以及被 ``body_snippet`` 截断、没有闭合引号的值。
    """
    if text is None or text == "":
        return ""
    raw = str(text)

    def _replace(match: re.Match) -> str:
        value = match.group("value")
        quote = value[:1]
        if quote in ("'", '"'):
            secret = f"{quote}***{quote}" if value[-1:] == quote else f"{quote}***"
        else:
            secret = "***"
        return f'{match.group("key")}{match.group("sep")}{secret}'

    return _TOKEN_FIELD_RE.sub(_replace, raw)


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    snippet = _redact_tokens(snippet)
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def _error_detail(payload) -> str:
    """尽力从错误响应中提取可读原因（飞书/钉钉/QQ 均有 message 类字段）。"""
    if not isinstance(payload, dict):
        return ""
    for key in ("message", "msg", "errmsg", "description", "error_description"):
        value = payload.get(key)
        if value:
            return _redact_tokens(value)
    code = payload.get("code")
    if code is None:
        code = payload.get("errcode")
    return _redact_tokens(f"错误码 {code}") if code is not None else ""


def validate(data) -> list[str]:
    if not data:
        return ["配置数据为空"]
    errors: list[str] = []
    for key, label in REQUIRED:
        if not str(data.get(key) or "").strip():
            errors.append(f"{label} 不能为空")
    return errors


def _token_payload_error(payload) -> VerifyResult | None:
    """把换 token 响应体里的业务错误码翻成判定；无错误码返回 None。

    官方文档：即使 HTTP 200 也可能在响应体里返回业务错误码。只有 10004 / 100007 /
    100016 明确表示 AppID / ClientSecret 无效；100001（请求过于频繁）等一律 error。
    """
    if not isinstance(payload, dict):
        return None
    code = _as_int_code(payload.get("code"))
    detail = _error_detail(payload)
    if code in _INVALID_TOKEN_CODES:
        return VerifyResult(
            status="invalid", message=f"凭证无效: {detail or f'错误码 {code}'}")
    if code is not None:
        return VerifyResult(
            status="error",
            message=f"无法确认凭证状态（错误码 {code}{'，' + detail if detail else ''}）")
    if detail:
        return VerifyResult(status="error", message=f"无法确认凭证状态: {detail}")
    return None


def _request_token(app_id: str, client_secret: str):
    """换取 AppAccessToken，返回 ``(token, expires_in, failure)``；成功时 failure 为 None。

    官方主机优先；仅当它不可达（连接阶段失败、404/405）时才回退旧域名。
    读/写超时无法确定请求是否已被处理，绝不跨主机重发，直接返回第一个真实异常。
    """
    first_exc: Exception | None = None
    last_resp = None
    for url in TOKEN_URLS:
        try:
            with make_client() as client:
                resp = client.post(
                    url,
                    headers={"Content-Type": "application/json"},
                    json={"appId": app_id, "clientSecret": client_secret},
                )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # 连接阶段失败：请求确定未送达，换下一台主机安全；保留首个真实异常原因
            if first_exc is None:
                first_exc = exc
            continue
        except httpx.HTTPError as exc:
            # 读/写超时等：请求可能已被处理，绝不跨主机重发
            return None, None, VerifyResult(
                status="error", message=f"网络请求失败: {type(exc).__name__}")

        status = resp.status_code
        if status in (404, 405) and url != TOKEN_URLS[-1]:
            last_resp = resp
            continue

        payload = safe_json(resp)
        if status == 200 and isinstance(payload, dict) and payload.get("access_token"):
            raw_code = payload.get("err_code")
            if raw_code is None:
                raw_code = payload.get("code")
            code = _as_int_code(raw_code)
            token = str(payload.get("access_token") or "").strip()
            if raw_code is not None and code is None:
                # 业务码存在但类型无法解释（布尔 / 浮点 / 其他）→ 不得判成功
                return None, None, VerifyResult(
                    status="error", message="无法确认凭证状态（换 token 响应业务码类型异常）")
            if code in (None, 0) and token:
                # 真实成功契约：业务码为整数 0 或缺失，且 token 非空白
                return token, payload.get("expires_in"), None
            if code not in (None, 0):
                # 非零业务码（10004 / 11241 等）走既有错误分类，绝不判 valid
                failure = _token_payload_error(payload)
                if failure is not None:
                    return None, None, failure
            # 业务码为 0/缺失但 token 空白：不得判成功
            return None, None, VerifyResult(
                status="error", message="无法确认凭证状态（换 token 响应缺少 access_token）")
        if status >= 500:
            return None, None, _unconfirmed(status, body_snippet(resp))
        if status == 401:
            return None, None, VerifyResult(status="invalid", message="凭证无效 (HTTP 401)")

        failure = _token_payload_error(payload)
        if failure is not None:
            return None, None, failure
        return None, None, _unconfirmed(status, body_snippet(resp))

    if first_exc is not None:
        return None, None, VerifyResult(
            status="error", message=f"网络请求失败: {type(first_exc).__name__}")
    if last_resp is not None:
        return None, None, _unconfirmed(last_resp.status_code, body_snippet(last_resp))
    return None, None, VerifyResult(status="error", message="无法确认凭证状态")


def _verify(data: dict) -> VerifyResult:
    app_id = (data.get("app_id") or "").strip()
    client_secret = (data.get("client_secret") or "").strip()
    token, _expires, failure = _request_token(app_id, client_secret)
    if token:
        return VerifyResult(status="valid", message="凭证有效")
    return failure or VerifyResult(status="error", message="无法确认凭证状态")


@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    missing = [label for key, label in REQUIRED if not str(data.get(key) or "").strip()]
    if missing:
        return VerifyResult(status="invalid", message=f"缺少必填字段: {'、'.join(missing)}")
    return _verify(data)


def get_display_summary(data) -> str:
    data = data or {}
    detail = str(data.get(DISPLAY_FIELD) or "").strip()
    return f"{NAME} | {detail}" if detail else NAME


# ── 操作（频道列表 / 子频道列表 / 发送频道消息）──────────────
_GUILD_COLUMNS = [
    {"key": "id", "label": "频道 ID", "width": 220, "mono": True},
    {"key": "name", "label": "频道名称"},
    {"key": "owner", "label": "我是群主", "width": 90},
    {"key": "member_count", "label": "成员数", "width": 90, "type": "number"},
    {"key": "joined_at", "label": "加入时间", "width": 190},
]
_CHANNEL_COLUMNS = [
    {"key": "id", "label": "子频道 ID", "width": 180, "mono": True},
    {"key": "name", "label": "名称"},
    {"key": "type", "label": "类型", "width": 90},
    {"key": "position", "label": "排序", "width": 80, "type": "number"},
    {"key": "private_type", "label": "可见性", "width": 120},
]


def _clean_id(value, label: str = "频道 ID") -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"请填写{label}")
    if any(ch not in _ID_CHARS for ch in text):
        raise ValueError(f"{label}格式不正确")
    return text


def _request_api(client, method: str, url: str, headers: dict, params=None, json=None):
    if method == "GET":
        return client.get(url, headers=headers, params=params)
    return client.post(url, headers=headers, json=json)


def _api(client, method: str, path: str, app_id: str, token: str, params=None, json=None):
    """调用 OpenAPI：官方主机 + ``QQBot <token>``。

    仅当官方主机不可达时回退旧域名 ``api.sgroup.qq.com``。连接阶段失败
    （ConnectError / ConnectTimeout，请求确定未送达）或 404/405 才换主机；
    读/写超时无法确定请求是否已被处理，绝不重发，直接上抛。写操作（POST）
    也不因 401 换主机重发，只保留同一主机换鉴权头的一次兼容重试。
    """
    is_write = str(method or "").upper() != "GET"
    last_resp = None
    last_exc: Exception | None = None
    for base in API_HOSTS:
        url = f"{base}{path}"
        got_auth_failure = False
        for auth in (f"QQBot {token}", f"Bot {app_id}.{token}"):
            try:
                resp = _request_api(
                    client, method, url, {"Authorization": auth}, params=params, json=json)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # 连接阶段失败：请求确定未送达，换下一台主机是安全的
                last_exc = exc
                break
            except httpx.HTTPError:
                # 读/写超时等：无法确定请求是否已被处理，绝不重发
                raise
            last_resp = resp
            if resp.status_code in (404, 405):
                break  # 该主机不提供此接口，换下一台
            if resp.status_code != 401:
                return resp
            got_auth_failure = True
        if got_auth_failure and last_resp is not None and last_resp.status_code == 401:
            if is_write:
                # 写操作不因鉴权失败换主机重发
                return last_resp
            continue  # 两种鉴权头都 401，换下一台主机再试
        # 404/405 或连接阶段失败：同样换下一台主机
    if last_resp is not None:
        return last_resp
    if last_exc is not None:
        raise last_exc
    return last_resp


def _as_int_code(raw) -> int | None:
    """业务码只接受整数（排除 bool）或数字字符串；其余类型返回 None。

    Python 里 ``False == 0``，直接 ``int(False)`` 会把布尔业务码当成无错误；
    布尔、浮点、None 等类型一律视为「无法确认」。
    """
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    return None


def _error_code(payload) -> int | None:
    """官方字段是 ``err_code``，兼容旧响应的 ``code``。"""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("err_code")
    if raw is None:
        raw = payload.get("code")
    return _as_int_code(raw)


def _api_error(resp, payload) -> str:
    """把 QQ 错误响应压成一句可操作的中文（不回显 token）。"""
    code = _error_code(payload)
    detail = ""
    if isinstance(payload, dict):
        detail = _redact_tokens(
            str(payload.get("message") or payload.get("msg") or "").strip())
    if code == _WRONG_TOKEN_CODE:
        return ("token 缺失或无效（11241），请确认 AppID / ClientSecret 有效，"
                "并重新换取 access_token")
    hint = _PERMISSION_HINTS.get(code)
    if hint:
        return hint
    if resp.status_code == 401:
        return "鉴权失败，请确认 AppID / ClientSecret 有效"
    if resp.status_code == 403:
        return "没有调用该接口的权限"
    if code is not None and code != 0:
        return f"QQ 返回错误 {code}：{detail or '未知原因'}"
    return f"请求失败（HTTP {resp.status_code}）" + (f"：{detail}" if detail else "")


def _rows(rows: list, columns, empty_text: str, has_more: bool = False) -> dict:
    return {
        "ok": True,
        "rows": rows,
        "columns": columns,
        "total": len(rows),
        "has_more": has_more,
        "empty_text": empty_text,
    }


def _extract_list(payload, resp, key: str):
    """从列表接口响应里取出 ``key`` 列表；返回 ``(items, error)``。

    顶层数组（官方示例）或 ``{"<key>": [...]}`` 都接受；非 JSON、业务错误、
    缺少预期列表字段一律算错误，绝不返回空的成功结果。
    """
    if payload is None:
        return None, "响应不是合法 JSON"
    if isinstance(payload, list):
        return payload, None
    if isinstance(payload, dict):
        raw_code = payload.get("err_code")
        if raw_code is None:
            raw_code = payload.get("code")
        code = _as_int_code(raw_code)
        if raw_code is not None and code is None:
            # 业务码存在却不是可解释的整数（布尔 / 浮点 / 其他）→ 无法确认
            return None, "响应业务码类型异常，无法确认是否成功"
        if code not in (None, 0):
            return None, _api_error(resp, payload)
        value = payload.get(key)
        if isinstance(value, list):
            return value, None
        return None, f"响应格式异常：缺少 {key} 列表"
    return None, "响应格式异常：预期列表"


def _json_any(resp):
    """频道列表接口可能直接回数组（官方示例），也可能包一层 ``{"guilds": [...]}``。"""
    try:
        return resp.json()
    except Exception:
        return None


def _h_guilds(client, app_id: str, token: str, params: dict) -> dict:
    resp = _api(client, "GET", "/users/@me/guilds", app_id, token, params={"limit": 100})
    payload = _json_any(resp)
    if resp.status_code != 200:
        return {"ok": False, "error": _api_error(resp, payload)}
    guilds, error = _extract_list(payload, resp, "guilds")
    if error:
        return {"ok": False, "error": error}
    rows = [
        {
            "id": item.get("id") or "—",
            "name": item.get("name") or "—",
            "owner": "是" if item.get("owner") else "否",
            "member_count": item.get("member_count"),
            "joined_at": item.get("joined_at") or "—",
        }
        for item in guilds[:_MAX_ROWS] if isinstance(item, dict)
    ]
    return _rows(rows, _GUILD_COLUMNS, "机器人还没有加入任何频道",
                 has_more=len(guilds) >= 100)


def _h_channels(client, app_id: str, token: str, params: dict) -> dict:
    try:
        guild_id = _clean_id((params or {}).get("guild_id"), "频道 ID")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    resp = _api(client, "GET", f"/guilds/{guild_id}/channels", app_id, token)
    payload = _json_any(resp)
    if resp.status_code != 200:
        return {"ok": False, "error": _api_error(resp, payload)}
    channels, error = _extract_list(payload, resp, "channels")
    if error:
        return {"ok": False, "error": error}
    rows = [
        {
            "id": item.get("id") or "—",
            "name": item.get("name") or "—",
            "type": _CHANNEL_TYPES.get(item.get("type"), str(item.get("type") or "—")),
            "position": item.get("position"),
            "private_type": _PRIVATE_TYPES.get(
                item.get("private_type"), str(item.get("private_type") or "—")),
        }
        for item in channels[:_MAX_ROWS] if isinstance(item, dict)
    ]
    return _rows(rows, _CHANNEL_COLUMNS, "该频道下没有子频道",
                 has_more=len(channels) > _MAX_ROWS)


def _h_send_message(client, app_id: str, token: str, params: dict) -> dict:
    try:
        channel_id = _clean_id((params or {}).get("channel_id"), "子频道 ID")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    content = str((params or {}).get("content") or "").strip()
    if not content:
        return {"ok": False, "error": "消息内容不能为空"}
    body = {"content": content}
    msg_id = str((params or {}).get("msg_id") or "").strip()
    if msg_id:
        body["msg_id"] = msg_id
    resp = _api(client, "POST", f"/channels/{channel_id}/messages", app_id, token, json=body)
    payload = safe_json(resp)
    if resp.status_code in (200, 201, 202) and isinstance(payload, dict) and payload.get("id"):
        return {"ok": True, "output": f"消息已发送（ID {payload['id']}）"}
    return {"ok": False, "error": _api_error(resp, payload)}


_HANDLERS = {
    "guilds": _h_guilds,
    "channels": _h_channels,
    "send_message": _h_send_message,
}


def actions(data) -> list[dict]:
    """声明可用操作；缺 AppID / ClientSecret 时不提供。"""
    data = data or {}
    if not (str(data.get("app_id") or "").strip()
            and str(data.get("client_secret") or "").strip()):
        return []
    return [
        {
            "id": "guilds",
            "name": "频道列表",
            "kind": "list",
            "group": "频道",
            "order": 10,
            "description": "读取机器人已加入的 QQ 频道，右键或双击进入子频道",
            "columns": _GUILD_COLUMNS,
            "fields": [],
            "row_actions": [
                {"id": "channels", "label": "子频道", "params": {"guild_id": "$row.id"}},
            ],
            "submit": "刷新",
            "empty_text": "机器人还没有加入任何频道",
        },
        {
            "id": "channels",
            "name": "子频道列表",
            "kind": "list",
            "group": "频道",
            "order": 20,
            "description": "读取指定频道下的子频道",
            "columns": _CHANNEL_COLUMNS,
            "fields": [
                {"key": "guild_id", "label": "频道 ID", "type": "text",
                 "required": True, "placeholder": "先从频道列表获取"},
            ],
            "row_actions": [
                {"id": "send_message", "label": "发送消息",
                 "params": {"channel_id": "$row.id"}, "write": True},
            ],
            "submit": "查询",
            "empty_text": "该频道下没有子频道",
        },
        {
            "id": "send_message",
            "name": "发送频道消息（写操作）",
            "kind": "form",
            "group": "消息",
            "order": 30,
            "description": "向指定子频道发送一条文本消息",
            "submit": "发送",
            "write": True,
            "confirm": "将向该 QQ 子频道真实发送一条消息，频道成员会立即收到。确认发送？",
            "fields": [
                {"key": "channel_id", "label": "子频道 ID", "type": "text",
                 "required": True, "placeholder": "先从子频道列表获取"},
                {"key": "content", "label": "消息内容", "type": "textarea",
                 "required": True, "placeholder": "将直接发送到该子频道"},
                {"key": "msg_id", "label": "回复的消息 ID", "type": "text",
                 "required": False, "placeholder": "选填，填写则作为回复"},
            ],
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作；每个操作内只换一次 token，异常只暴露类型名。"""
    data = data or {}
    params = params or {}
    handler = _HANDLERS.get(action_id)
    if handler is None:
        return {"ok": False, "error": "未知操作"}
    app_id = str(data.get("app_id") or "").strip()
    client_secret = str(data.get("client_secret") or "").strip()
    if not app_id or not client_secret:
        return {"ok": False, "error": "缺少 App ID 或 Client Secret"}
    try:
        token, _expires, failure = _request_token(app_id, client_secret)
        if not token:
            return {"ok": False, "error": (failure.message if failure else "未能取得 access_token")}
        with make_client() as client:
            return handler(client, app_id, token, params)
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"网络请求失败：{type(exc).__name__}"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}
