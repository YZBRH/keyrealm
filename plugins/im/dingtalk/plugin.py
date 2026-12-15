"""钉钉凭据验证插件（plugins/im/ 类别下的独立子插件）。

一个插件装两类**钉钉凭据**，由 `kind` 选择器区分（缺省回落 ``app``）：

- ``app``（企业内部应用）：两条端点、按顺序尝试
  1. 新版 ``POST https://api.dingtalk.com/v1.0/oauth2/accessToken``（appKey/appSecret 走 JSON body）；
  2. 新版不可用（404/405、网络异常）时回退旧版
     ``GET https://oapi.dingtalk.com/gettoken?appkey=..&appsecret=..``
     注意：旧版 appsecret 走查询串，属钉钉旧版设计，该 URL 不可透出到消息里。

  判定口径：只有 400/401/403 **且明确是 appkey/appsecret 无效**才判 invalid；5xx（即使
  JSON 里带 message）、429、参数/网关类错误一律 error。裸 401/403 更可能来自 WAF/代理，
  没有明确 errcode 时同样 error。假红（误报失效）比假绿更危险。

- ``webhook``（自定义群机器人）：机器人**只有 POST 一个端点**、没有只读接口，于是用社区通行的
  「非法消息类型」探测法：发一条 ``msgType`` 为虚构值的请求，钉钉会在**校验类型**这一步就拒绝、
  **不会把任何内容投递到群里**，回包错误码恰好能区分三种状态：
  - 400105（不支持的类型）/ 310000（安全设置拒绝：加签 / 关键词 / IP 白名单，
    具体原因看 errmsg）→ token 成立 ⇒ valid
  - 300001 / 300005（token is not exist）→ token 不成立                        ⇒ invalid
  - 660026（sending too many messages per minute）→ 风控限流，与 token 无关
    （对无效 token 也会返回）⇒ 「无法确认」，不是无效
  最后兜一层：万一机器人真把探测类型当普通消息收下了（errcode 0），如实说明
  「探测内容已被投递」，不假装什么都没发生。

**密钥卫生**：旧版 appsecret 与 webhook 态的 access_token 都走查询串，故任何进入 message 的
响应文本都不得回显密钥、网络异常只露类型名（``type(exc).__name__``）。

操作（actions）：应用态提供「调用凭据」（access_token 掩码展示 + 有效期）、「部门列表」
（topapi/v2/department/listsub）与「成员列表」（topapi/v2/user/list）；webhook 态提供
「发送文本消息」（写操作，会真实投递到群）。所有只读查询都复用同一条取 token 逻辑；
access_token / webhook token 一律只经 ``params`` 传给 httpx，不拼进字符串、不写日志、
不进用户可见提示。

参考文档（企业内部应用 token）：https://open.dingtalk.com/document/orgapp/obtain-orgapp-token
参考文档（获取部门列表）：https://open.dingtalk.com/document/orgapp/obtain-the-department-list-v2
参考文档（获取部门用户详情）：https://open.dingtalk.com/document/orgapp/queries-the-complete-information-of-a-department-user
参考文档（自定义机器人）：https://open.dingtalk.com/document/robots/custom-robot-access
"""
from __future__ import annotations

import re
from typing import Any

import httpx

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    guarded,
    log,
    make_client,
    mask_secret,
    json_any,
    safe_json,
)

NAME = "钉钉"

KIND_APP = "app"
KIND_WEBHOOK = "webhook"

APP_KEY = "app_key"
APP_SECRET = "app_secret"
WEBHOOK_KEY = "webhook_key"

OAUTH2_URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
GETTOKEN_URL = "https://oapi.dingtalk.com/gettoken"
WEBHOOK_URL = "https://oapi.dingtalk.com/robot/send"
BASE_URL = "https://oapi.dingtalk.com"
DEPT_LISTSUB_PATH = "/topapi/v2/department/listsub"
USER_LIST_PATH = "/topapi/v2/user/list"

REQUIRED = (("app_key", "App Key"), ("app_secret", "App Secret"))

# webhook 形态：以虚构消息类型探测后的错误码
_WEBHOOK_VALID = {400105, 310000}     # 类型非法 / 缺签名 —— 都说明 token 存在
_WEBHOOK_INVALID = {300001, 300005}   # token is not exist
_WEBHOOK_THROTTLED = {660026}         # 风控限流，与 token 无关

# 虚构的消息类型：钉钉在校验类型这一步就拒绝，不会投递任何内容
PROBE_MSGTYPE = "__vault_probe__"

# 310000 的 errmsg 里区分安全设置类型。用精确模式而不是裸 ``sign`` / ``ip`` 子串，
# 避免 description / design / assign 这类英文单词被误判成加签或 IP 白名单。
_KEYWORD_HINT_RE = re.compile(r"keywords?\s+not\s+in\s+content|关键词", re.IGNORECASE)
_SIGN_HINT_RE = re.compile(r"sign\s+not\s+match|签名", re.IGNORECASE)
_IP_HINT_RE = re.compile(r"\bip\b.*whitelist|whitelist|IP\s*白名单", re.IGNORECASE)

# 响应正文里的 access_token / accessToken 值统一脱敏。兼容 JSON 双/单引号键值
# （冒号或等号两侧可有空格）、查询串形式，以及被 body_snippet 截断后没有闭合引号的值。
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


def _kind(data) -> str:
    """凭据形态：`kind` 缺省或非法值一律回落 ``app``（旧凭据没有该字段，仍按应用态校验）。"""
    k = str((data or {}).get("kind") or "").strip()
    return k if k in (KIND_APP, KIND_WEBHOOK) else KIND_APP


def _short(text: Any, limit: int = 200) -> str:
    return " ".join(str(text or "").split())[:limit]


def _redact_tokens(text: Any) -> str:
    """把正文中的 ``access_token`` / ``accessToken`` 值替换为 ``***``。

    大小写不敏感，覆盖 JSON 双/单引号键值（冒号或等号两侧允许空格）、查询串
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


def _safe_request_error(exc: Exception) -> VerifyResult:
    """网络异常兜底：只暴露异常类型（旧版端点密钥在查询串里）。"""
    return VerifyResult(status="error", message=f"网络请求失败: {type(exc).__name__}")


def _error_detail(payload) -> str:
    """尽力从错误响应中提取可读原因（飞书/钉钉/QQ 均有 message 类字段）。"""
    if not isinstance(payload, dict):
        return ""
    for key in ("message", "msg", "errmsg", "description", "error_description"):
        value = payload.get(key)
        if value:
            return str(value)
    code = payload.get("code")
    if code is None:
        code = payload.get("errcode")
    return f"错误码 {code}" if code is not None else ""


def _int_code(raw) -> int | None:
    """业务码只接受整数（排除 bool）或数字字符串；其余类型一律返回 None。"""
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


def _errcode(payload) -> int | None:
    """业务码只接受整数（排除 bool）或数字字符串；其余类型一律「无法确认」。

    Python 里 ``False == 0``，直接 ``int(False)`` 会把布尔业务码当成成功；
    布尔、浮点、None 等类型统一返回 None，交给调用方的「无法确认」分支。
    """
    if not isinstance(payload, dict):
        return None
    return _int_code(payload.get("errcode"))


def _webhook_security_hint(detail: str) -> str:
    """310000 统一表示机器人安全设置拒绝，具体原因只能看 errmsg。"""
    text = detail or ""
    if _KEYWORD_HINT_RE.search(text):
        return "关键词校验未通过：请在消息内容中包含机器人设置的关键词"
    if _SIGN_HINT_RE.search(text):
        return "加签校验未通过：本插件不支持加签，需在机器人设置中关闭加签"
    if _IP_HINT_RE.search(text):
        return "IP 白名单校验未通过：请把本机出口 IP 加入机器人白名单（或关闭 IP 白名单）"
    return "消息被机器人安全设置拒绝"


# 只有**明确指向 appkey/appsecret（旧版叫 corpid/corpsecret）错误**的错误才判 invalid。
# 其余 400/401、5xx 一律 error：同一状态码可能来自网关 / 限流 / 参数问题，
# 误判失效（假红）比无法确认更危险。
_INVALID_AUTH_MARKERS = (
    "invalidappkey", "invalidappsecret", "invalidappkeyorappsecret",
    "invalidclientid", "invalidclientsecret", "invalidclientidorsecret",
    "invalidcorpid", "invalidcorpsecret",
    "appkeyisinvalid", "appsecretisinvalid",
    "不合法的appkey", "不合法的appsecret", "不合法的corpid", "不合法的corpsecret",
    "appkey不合法", "appsecret不合法", "corpid不合法", "corpsecret不合法",
    "无效的appkey", "无效的appsecret", "无效的clientid", "无效的clientsecret",
    "appkey无效", "appsecret无效",
)
_INVALID_AUTH_CODES = {
    "invalidauthentication", "invalidclientidorsecret",
    "invalidappkey", "invalidappsecret", "invalidcorpid", "invalidcorpsecret",
}


def _invalid_credentials(detail, code=None) -> bool:
    """错误信息是否**明确**表示 appkey/appsecret（或 clientid/secret）无效。"""
    code_text = "".join(str(code or "").split()).replace("_", "").replace("-", "").lower()
    if code_text in _INVALID_AUTH_CODES:
        return True
    text = "".join(str(detail or "").split()).replace("_", "").replace("-", "").lower()
    return any(marker in text for marker in _INVALID_AUTH_MARKERS)


def _any_invalid_credentials(texts, code=None) -> bool:
    """任一字符串值自身是否明确表示凭据无效（逐字段匹配，不跨字段拼接）。"""
    if _invalid_credentials("", code):
        return True
    return any(_invalid_credentials(text) for text in texts)


def _collect_strings(value) -> list[str]:
    """递归收集已解析 JSON 结构中的字符串值（对象 / 数组 / 顶层字符串）。"""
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


def _token_failure(status: int, payload, snippet: str = "") -> VerifyResult:
    """换 token 失败时的统一判定。

    只有 400/401/403 **且** 明确是 appkey/appsecret 错误才 ``invalid``；5xx 即使 JSON
    里带 message 也只算 ``error``（服务端故障，不能据此断言密钥失效）。裸 401/403
    更可能来自 WAF / 代理，因此没有明确 errcode 时一律 ``error``。
    """
    code = (payload or {}).get("code") if isinstance(payload, dict) else None
    if isinstance(payload, (dict, list, str)):
        fields = _collect_strings(payload)
        fallback = " ".join(fields)
    else:
        fields = [snippet] if snippet else []
        fallback = snippet
    detail = _redact_tokens(_error_detail(payload) or fallback)
    if status in (400, 401, 403) and _any_invalid_credentials(fields, code):
        return VerifyResult(
            status="invalid",
            message=f"凭证无效: {detail}" if detail else f"凭证无效 (HTTP {status})",
        )
    message = f"无法确认凭证状态 (HTTP {status})"
    if detail:
        message = f"{message}: {detail}"
    return VerifyResult(status="error", message=message)


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。按 kind 分支，避免 webhook 态却报 App Key 为空。"""
    data = data or {}
    if not data:
        return ["配置数据为空"]
    if _kind(data) == KIND_WEBHOOK:
        return [] if str(data.get(WEBHOOK_KEY) or "").strip() else ["Webhook 凭据不能为空"]
    errors: list[str] = []
    for key, label in REQUIRED:
        if not str(data.get(key) or "").strip():
            errors.append(f"{label} 不能为空")
    return errors


def _gettoken_raw(app_key: str, app_secret: str):
    """旧版 GET /gettoken（appsecret 走查询串，属钉钉旧版设计）。

    返回 ``(access_token, expires_in, failure)``：成功时 failure 为 None。
    """
    try:
        with make_client() as client:
            resp = client.get(
                GETTOKEN_URL,
                params={"appkey": app_key, "appsecret": app_secret},
            )
    except httpx.HTTPError as exc:
        return None, None, _safe_request_error(exc)

    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    if status >= 500:
        # 旧版端点也用 5xx 表达服务端故障，即使 JSON 里带 errmsg 也不是密钥问题
        return None, None, _token_failure(status, raw_payload, body_snippet(resp))
    if isinstance(payload, dict):
        errcode = _errcode(payload)
        token = str(payload.get("access_token") or "").strip()
        # 只有 HTTP 2xx + errcode 0 + 非空白 access_token 才算成功；403/500 等即使是
        # errcode 0 带 token 的「伪造成功形状」（WAF/网关/异常代理）也不得判有效。
        if errcode == 0 and token and 200 <= status < 300:
            return token, payload.get("expires_in"), None
        if errcode not in (None, 0):
            detail = _redact_tokens(_error_detail(payload))
            # 旧版业务错误走 HTTP 200：明确是 appkey/appsecret 才判无效
            if status in (200, 400, 401) and _invalid_credentials(detail, payload.get("code")):
                return None, None, VerifyResult(status="invalid", message=f"凭证无效: {detail}")
            return None, None, _token_failure(status, raw_payload, body_snippet(resp))
    if status in (400, 401):
        return None, None, _token_failure(status, raw_payload, body_snippet(resp))
    return None, None, _unconfirmed(status, body_snippet(resp))


def _request_token(app_key: str, app_secret: str):
    """取企业内部应用 access_token，返回 ``(token, expires_in, failure)``。

    先试新版 ``POST /v1.0/oauth2/accessToken``；端点不可用（404/405、网络异常）
    时回退旧版 ``GET /gettoken``。token 只留在内存里，调用方负责掩码展示。
    """
    try:
        with make_client() as client:
            resp = client.post(
                OAUTH2_URL,
                headers={"Content-Type": "application/json"},
                json={"appKey": app_key, "appSecret": app_secret},
            )
    except httpx.HTTPError as exc:
        log(f"钉钉新版端点请求失败，回退旧版: {type(exc).__name__}")
        return _gettoken_raw(app_key, app_secret)

    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    if status == 200:
        if isinstance(payload, dict) and payload.get("accessToken"):
            token = str(payload.get("accessToken") or "").strip()
            # 正常新版成功形状没有 errcode / code；一旦出现且不等于整数 0，
            # 即便同时带了 accessToken 也不能判有效（布尔 / 浮点 / 非数字串
            # 经 _int_code 均为 None，同样不等于 0，一律按失败处理）。
            errcode_bad = "errcode" in payload and _errcode(payload) != 0
            code_bad = "code" in payload and _int_code(payload.get("code")) != 0
            if errcode_bad or code_bad or not token:
                # 响应体含 accessToken，失败消息不得回显，故不传 body_snippet
                return None, None, _token_failure(status, raw_payload, "")
            expires = payload.get("expireIn")
            if expires is None:
                expires = payload.get("expires_in")
            return token, expires, None
        # 200 却没有 accessToken：不猜密钥是否失效，交给统一失败判定（通常为 error）
        return None, None, _token_failure(status, raw_payload, body_snippet(resp))
    if status in (404, 405):
        return _gettoken_raw(app_key, app_secret)
    if status >= 500:
        # 5xx 是服务端故障，不得据此判 invalid，也不回退旧版掩盖问题
        return None, None, _token_failure(status, raw_payload, body_snippet(resp))
    # 其余 4xx（400/401 未明确指向 appkey/appsecret、403 IP 白名单/风控、429 限流）
    # 一律拿不准 → error
    return None, None, _token_failure(status, raw_payload, body_snippet(resp))


def _gettoken(app_key: str, app_secret: str) -> VerifyResult:
    """验证用：复用 :func:`_request_token`（新版优先、旧版回退），只回状态不回 token。"""
    token, _expires, failure = _request_token(app_key, app_secret)
    if token:
        return VerifyResult(status="valid", message="凭证有效")
    return failure or VerifyResult(status="error", message="无法确认凭证状态")


def _verify_app(data: dict) -> VerifyResult:
    app_key = (data.get(APP_KEY) or "").strip()
    app_secret = (data.get(APP_SECRET) or "").strip()
    # _gettoken 内部复用 _request_token：先试新版端点，不可用时回退旧版
    return _gettoken(app_key, app_secret)


def _verify_webhook(token: str) -> VerifyResult:
    """群机器人态：POST /robot/send，发一条虚构消息类型做只读探测。

    token 只经 ``params`` 传给 httpx，绝不拼进字符串、也不写日志。
    """
    try:
        log(f"校验钉钉群机器人 webhook（token 长度 {len(token)}）")
        with make_client() as client:
            resp = client.post(
                WEBHOOK_URL,
                params={"access_token": token},
                headers={"Content-Type": "application/json"},
                json={"msgtype": PROBE_MSGTYPE},
            )
    except httpx.HTTPError as exc:
        # token 在查询串里，异常文本可能带 URL ⇒ 只露类型名
        return VerifyResult(status="error", message=f"网络请求失败: {type(exc).__name__}")

    payload = safe_json(resp)
    if not isinstance(payload, dict):
        payload = {}
    # HTTP 状态优先：非 2xx 的网关/代理错误即使带 errcode=0 也不能判有效。
    # 钉钉契约是 200 + errcode（无效 token 为 300001/300005 等）；裸 401/403 更可能
    # 来自 WAF / 反向代理，不能据此断定密钥失效，一律「无法确认」。
    if not (200 <= resp.status_code < 300):
        return VerifyResult(
            status="error",
            message=f"无法确认密钥状态 (HTTP {resp.status_code})",
        )
    code = _errcode(payload)
    detail = _short(_redact_tokens(
        payload.get("errmsg") or payload.get("message") or body_snippet(resp)))

    if code == 0:
        # 探测内容真的被投递了 —— 如实说明，不掩盖
        return VerifyResult(
            status="valid",
            message="密钥有效（注意：该机器人接受了探测类型，探测消息已被投递到群里）",
        )
    if code is None:
        # 2xx 但没有 errcode：多半是 WAF / 代理页，不能据此判无效。
        return VerifyResult(
            status="error",
            message=f"无法确认密钥状态 (HTTP {resp.status_code})" + (f"：{detail}" if detail else ""),
        )

    if code in _WEBHOOK_INVALID:
        return VerifyResult(
            status="invalid",
            message=f"密钥无效（{code}{'，' + detail if detail else ''}）",
        )
    if code in _WEBHOOK_VALID:
        if code == 310000:
            return VerifyResult(
                status="valid",
                message=f"密钥有效（310000：{_webhook_security_hint(detail)}）",
            )
        return VerifyResult(
            status="valid",
            message=f"密钥有效（{code}：机器人已认领该密钥）",
        )
    if code in _WEBHOOK_THROTTLED:
        return VerifyResult(
            status="error",
            message=f"返回风控限流（{code}），与密钥本身无关，请稍后重试",
        )
    return VerifyResult(
        status="error",
        message=f"无法确认密钥状态（{code}{'，' + detail if detail else ''}）",
    )


# ── 操作（只读查询 + 群机器人发送）──────────────────────────
_KV_COLUMNS = [
    {"key": "item", "label": "项目", "width": 160},
    {"key": "value", "label": "值"},
]
_DEPT_COLUMNS = [
    {"key": "dept_id", "label": "部门 ID", "width": 100},
    {"key": "name", "label": "部门名称"},
    {"key": "parent_id", "label": "上级 ID", "width": 100},
]
_USER_COLUMNS = [
    {"key": "userid", "label": "UserID", "width": 140},
    {"key": "name", "label": "姓名", "width": 110},
    {"key": "title", "label": "职务"},
    {"key": "job_number", "label": "工号", "width": 90},
    {"key": "active", "label": "激活状态", "width": 90},
    {"key": "next_cursor", "label": "下一页游标", "width": 110},
]
_MAX_ROWS = 500

# 钉钉服务端错误码 → 可操作的中文提示（不回显任何密钥 / token）
_ACTION_HINTS = {
    400002: "参数无效",
    40035: "参数非法（部门 ID / 游标 / 每页条数填写不合规范）",
    50004: "该应用没有操作该部门的权限",
    60003: "部门不存在",
    60019: "未能从该部门获取成员",
    300001: "Webhook 凭据无效",
    300005: "Webhook 凭据无效",
    660026: "群消息发送频率超限，请稍后重试",
}


def _rows(rows: list, columns, empty_text: str, has_more: bool = False) -> dict:
    return {
        "ok": True,
        "rows": rows,
        "columns": columns,
        "total": len(rows),
        "has_more": has_more,
        "empty_text": empty_text,
    }


def _int_param(params: dict, key: str, default: int, low: int, high: int) -> int:
    raw = (params or {}).get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{key} 必须是整数")
    return max(low, min(high, value))


def _action_error(payload) -> str:
    """把钉钉错误响应压成一句可操作的中文（不含 token / URL）。"""
    code = _errcode(payload)
    detail = _short(_redact_tokens(
        (payload or {}).get("errmsg") or (payload or {}).get("message") or ""))
    if code is None:
        return "钉钉返回了无法识别的响应"
    if code == 310000:
        # 安全设置失败统一 310000，具体原因在 errmsg 里
        return f"{_webhook_security_hint(detail)}（{code}）"
    hint = _ACTION_HINTS.get(code)
    if hint:
        return f"{hint}（{code}）"
    if code == 88 and "60011" in detail:
        return "应用未开通该接口权限（60011），请到钉钉开放平台申请后重试"
    return f"钉钉返回错误 {code}：{detail or '未知原因'}"


def _post_topapi(client, path: str, token: str, body: dict):
    """POST 一个 topapi 接口；返回 ``(payload, error)``。token 只经 params 传递。"""
    resp = client.post(
        f"{BASE_URL}{path}",
        params={"access_token": token},
        headers={"Content-Type": "application/json"},
        json=body,
    )
    payload = safe_json(resp)
    # HTTP 状态优先：非 2xx 一律失败，即使响应体里 errcode 恰好是 0。
    if not (200 <= resp.status_code < 300):
        detail = _redact_tokens(_error_detail(payload))
        return None, f"查询失败（HTTP {resp.status_code}）" + (f"：{detail}" if detail else "")
    if not isinstance(payload, dict):
        return None, f"响应无法解析（HTTP {resp.status_code}）"
    if _errcode(payload) != 0:
        return None, _action_error(payload)
    return payload, None


def _h_token(client, app_key: str, app_secret: str, params: dict) -> dict:
    token, expires, failure = _request_token(app_key, app_secret)
    if failure is not None:
        return {"ok": False, "error": failure.message}
    rows = [
        {"item": "App Key", "value": app_key},
        {"item": "调用凭据", "value": mask_secret(token)},
        {"item": "剩余有效期(秒)", "value": str(expires) if expires is not None else "—"},
    ]
    return _rows(rows, _KV_COLUMNS, "未能取得调用凭据")


def _h_departments(client, app_key: str, app_secret: str, params: dict) -> dict:
    try:
        dept_id = _int_param(params, "dept_id", 1, 1, 2**31 - 1)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    token, _expires, failure = _request_token(app_key, app_secret)
    if failure is not None:
        return {"ok": False, "error": failure.message}
    payload, error = _post_topapi(
        client, DEPT_LISTSUB_PATH, token, {"dept_id": dept_id, "language": "zh_CN"})
    if error:
        return {"ok": False, "error": error}
    departments = payload.get("result")
    departments = departments if isinstance(departments, list) else []
    rows = [
        {
            "dept_id": item.get("dept_id"),
            "name": item.get("name") or "—",
            "parent_id": item.get("parent_id"),
        }
        for item in departments[:_MAX_ROWS] if isinstance(item, dict)
    ]
    return _rows(rows, _DEPT_COLUMNS, "该部门下没有子部门（需通讯录部门读权限）",
                 has_more=len(departments) > _MAX_ROWS)


def _h_users(client, app_key: str, app_secret: str, params: dict) -> dict:
    try:
        dept_id = _int_param(params, "dept_id", 1, 1, 2**31 - 1)
        cursor = _int_param(params, "cursor", 0, 0, 2**31 - 1)
        size = _int_param(params, "size", 20, 1, 100)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    token, _expires, failure = _request_token(app_key, app_secret)
    if failure is not None:
        return {"ok": False, "error": failure.message}
    payload, error = _post_topapi(client, USER_LIST_PATH, token, {
        "dept_id": dept_id,
        "cursor": cursor,
        "size": size,
        "order_field": "custom",
        "language": "zh_CN",
    })
    if error:
        return {"ok": False, "error": error}
    result = payload.get("result")
    result = result if isinstance(result, dict) else {}
    users = result.get("list")
    users = users if isinstance(users, list) else []
    rows = [
        {
            "userid": item.get("userid") or "—",
            "name": item.get("name") or "—",
            "title": item.get("title") or "—",
            "job_number": item.get("job_number") or "—",
            "active": "已激活" if item.get("active") is True else "未激活",
            "next_cursor": "",
        }
        for item in users[:_MAX_ROWS] if isinstance(item, dict)
    ]
    has_more = bool(result.get("has_more"))
    if has_more and rows:
        # 游标是数字，前端没有分页控件：把它挂在首行，用户复制到「游标」字段即可翻页
        rows[0]["next_cursor"] = str(result.get("next_cursor") or "")
    return _rows(rows, _USER_COLUMNS, "该部门暂无成员（需通讯录部门成员读权限）",
                 has_more=has_more)


def _h_webhook_send(client, key: str, params: dict) -> dict:
    content = str((params or {}).get("content") or "").strip()
    if not content:
        return {"ok": False, "error": "消息内容不能为空"}
    resp = client.post(
        WEBHOOK_URL,
        params={"access_token": key},
        headers={"Content-Type": "application/json"},
        json={"msgtype": "text", "text": {"content": content}},
    )
    payload = safe_json(resp)
    # HTTP 状态优先：非 2xx 一律 ok=False，即使响应体里 errcode 恰好是 0。
    if not (200 <= resp.status_code < 300):
        detail = _redact_tokens(_error_detail(payload))
        return {"ok": False,
                "error": f"发送失败（HTTP {resp.status_code}）" + (f"：{detail}" if detail else "")}
    if not isinstance(payload, dict):
        return {"ok": False, "error": f"响应无法解析（HTTP {resp.status_code}）"}
    if _errcode(payload) == 0:
        return {"ok": True, "output": "文本消息已发送"}
    return {"ok": False, "error": _action_error(payload)}


_APP_HANDLERS = {
    "token": _h_token,
    "departments": _h_departments,
    "users": _h_users,
}


def actions(data) -> list[dict]:
    """声明可用操作：应用态=调用凭据 / 部门 / 成员；Webhook=发送文本消息（写）。"""
    data = data or {}
    if _kind(data) == KIND_WEBHOOK:
        if not str(data.get(WEBHOOK_KEY) or "").strip():
            return []
        return [{
            "id": "webhook_send",
            "name": "发送文本消息（写操作）",
            "kind": "form",
            "group": "群机器人",
            "order": 10,
            "submit": "发送",
            "write": True,
            "description": "向该机器人所在群发送文本消息。若机器人启用了加签、关键词或 IP 白名单，"
                           "发送可能被拒绝；本插件不支持加签，需到机器人设置中关闭加签或改用支持加签的客户端。",
            "confirm": "将向该机器人所在的钉钉群真实发送一条文本消息，群成员会立即收到。"
                       "若机器人启用了加签、关键词或 IP 白名单而发送失败，请到机器人设置中调整"
                       "（本插件不支持加签）。确认发送？",
            "fields": [{
                "key": "content",
                "label": "消息内容",
                "type": "textarea",
                "required": True,
                "placeholder": "将直接发送到该机器人所在群",
            }],
        }]

    if not (str(data.get(APP_KEY) or "").strip()
            and str(data.get(APP_SECRET) or "").strip()):
        return []
    return [
        {
            "id": "token",
            "name": "调用凭据",
            "kind": "list",
            "group": "凭据",
            "order": 10,
            "description": "换取 access_token 并查看剩余有效期（仅掩码展示）",
            "columns": _KV_COLUMNS,
            "fields": [],
            "submit": "获取",
            "empty_text": "未能取得调用凭据",
        },
        {
            "id": "departments",
            "name": "部门列表",
            "kind": "list",
            "group": "通讯录",
            "order": 20,
            "description": "读取指定部门的直属子部门（需通讯录部门读权限）",
            "columns": _DEPT_COLUMNS,
            "fields": [
                {"key": "dept_id", "label": "父部门 ID", "type": "text",
                 "required": False, "default": "1",
                 "placeholder": "根部门填 1"},
            ],
            "row_actions": [
                {"id": "users", "label": "成员", "params": {"dept_id": "$row.dept_id"}},
            ],
            "submit": "查询",
            "empty_text": "该部门下没有子部门",
        },
        {
            "id": "users",
            "name": "成员列表",
            "kind": "list",
            "group": "通讯录",
            "order": 30,
            "description": "按部门读取成员（需通讯录部门成员读权限），可填游标翻页",
            "columns": _USER_COLUMNS,
            "fields": [
                {"key": "dept_id", "label": "部门 ID", "type": "text",
                 "required": True, "default": "1",
                 "placeholder": "根部门填 1"},
                {"key": "cursor", "label": "游标", "type": "text",
                 "required": False, "default": "0",
                 "placeholder": "首页填 0，翻页用上一页的 next_cursor"},
                {"key": "size", "label": "每页条数", "type": "text",
                 "required": False, "default": "20",
                 "placeholder": "1–100，默认 20"},
            ],
            "submit": "查询",
            "empty_text": "该部门暂无成员",
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作；异常只暴露类型名（access_token / webhook token 都在查询串里）。"""
    data = data or {}
    params = params or {}
    try:
        if _kind(data) == KIND_WEBHOOK:
            if action_id != "webhook_send":
                return {"ok": False, "error": "未知操作"}
            key = str(data.get(WEBHOOK_KEY) or "").strip()
            if not key:
                return {"ok": False, "error": "缺少 Webhook 凭据"}
            with make_client() as client:
                return _h_webhook_send(client, key, params)

        handler = _APP_HANDLERS.get(action_id)
        if handler is None:
            return {"ok": False, "error": "未知操作"}
        app_key = str(data.get(APP_KEY) or "").strip()
        app_secret = str(data.get(APP_SECRET) or "").strip()
        if not app_key or not app_secret:
            return {"ok": False, "error": "缺少 App Key 或 App Secret"}
        with make_client() as client:
            return handler(client, app_key, app_secret, params)
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"网络请求失败：{type(exc).__name__}"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    if _kind(data) == KIND_WEBHOOK:
        token = str(data.get(WEBHOOK_KEY) or "").strip()
        if not token:
            return VerifyResult(status="invalid", message="缺少必填字段: Webhook 凭据")
        return _verify_webhook(token)

    missing = [label for key, label in REQUIRED if not str(data.get(key) or "").strip()]
    if missing:
        return VerifyResult(status="invalid", message=f"缺少必填字段: {'、'.join(missing)}")
    return _verify_app(data)


def get_display_summary(data) -> str:
    """列表展示：应用态显示 App Key（非敏感），webhook 态只显示形态、不回显密钥。"""
    data = data or {}
    if _kind(data) == KIND_WEBHOOK:
        return f"{NAME} | 群机器人"
    detail = str(data.get(APP_KEY) or "").strip()
    return f"{NAME} | {detail}" if detail else NAME
