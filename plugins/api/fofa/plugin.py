"""FOFA 密钥验证插件。

- 端点: GET {base_url}/api/v1/info/my?key=<api_key>（email 可选；base_url 默认 https://fofa.info，
  也可填写第三方 FOFA 兼容站点）
- 鉴权: 查询参数 key；email 为可选项，上游不校验它（带上/不带、甚至给错的 email
  都返回同样结果），因此仅在用户填写时才一并带上，以免无谓地外发邮箱。
- 判定依据: 200 且 body.error == False 视为有效(取 fcoin / vip_level);
  200 且 body.error == True 先按 errmsg 区分——额度/限流（F点/余额/配额/额度/频繁/超过限制 等）
  视为 restricted（Key 已被接受、只是暂时不可用）；其余视为无效（取 errmsg，错误体仍净化
  其中可能回显的 email/key）；其余状态视为不确定。
- 只读操作: 账号信息（info/my）与资产搜索（search/all，qbase64 为 base64 编码的语法）。
参考文档：https://fofa.info/api
"""

import base64
from urllib.parse import urlsplit, urlunsplit

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, make_client, safe_json

NAME = "FOFA"
DEFAULT_BASE_URL = "https://fofa.info"
INFO_URL = f"{DEFAULT_BASE_URL}/api/v1/info/my"
SEARCH_URL = f"{DEFAULT_BASE_URL}/api/v1/search/all"
SEARCH_FIELDS = "host,ip,port,title"
_BASE_URL_ERROR = "Base URL 格式无效（需 http/https 且包含域名，不能带查询参数）"


def _normalize_base_url(value) -> str:
    """归一化 FOFA 站点地址：留空用官方；支持第三方 http/https 域名与路径前缀。"""
    raw = str(value or "").strip()
    if not raw:
        return DEFAULT_BASE_URL
    if any(ch.isspace() for ch in raw):
        return ""
    try:
        parts = urlsplit(raw)
        _ = parts.port
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    if parts.query or parts.fragment:
        return ""
    path = parts.path.rstrip("/")
    # 允许用户直接粘贴到 /api/v1（或 /api）为止的地址，避免重复拼接
    if path.endswith("/api/v1"):
        path = path[:-len("/api/v1")].rstrip("/")
    elif path.endswith("/api"):
        path = path[:-len("/api")].rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc, path, "", ""))


def _api_url(base_url: str, endpoint: str) -> str:
    return f"{base_url}/api/v1/{endpoint}"


def _base_url_or_error(value) -> tuple[str, str]:
    normalized = _normalize_base_url(value)
    if not normalized:
        return "", _BASE_URL_ERROR
    return normalized, ""


def _mask_secret(value):
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}***{value[-4:]}"


def _sanitize(text, email, key):
    text = (text or "").strip()
    for secret in (email, key):
        if secret:
            text = text.replace(secret, "***")
    if len(text) > 160:
        text = text[:160] + "…"
    return text


def _unconfirmed(status, snippet):
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


# 200 + error:true 里若 errmsg 讲的是额度/频率而不是凭据本身，说明 Key 已被接受、
# 只是暂时用不了（没额度或被限流）。
_QUOTA_HINTS = (
    "f点", "f 点", "f币", "f 币", "余额", "积分", "配额", "额度",
    "点数", "quota", "limit", "points", "balance",
    "频繁", "频率", "rate", "too many requests", "限流",
    # FOFA 实际返回的中文额度/频率提示（如「调用超过限制」「API调用超过限制」）
    "超过限制", "调用超过", "超限", "使用上限", "上限",
)


def _quota_limited(errmsg: str) -> bool:
    low = (errmsg or "").lower()
    return any(hint in low for hint in _QUOTA_HINTS)


def validate(data):
    if not data:
        return ["配置数据为空"]
    errors = []
    # email 不再是必填：它只是本地留档，上游并不校验
    if not (data.get("api_key") or "").strip():
        errors.append("API Key 不能为空")
    base_raw = (data.get("base_url") or "").strip()
    if base_raw and not _normalize_base_url(base_raw):
        errors.append(_BASE_URL_ERROR)
    return errors


def _verify(data):
    email = (data.get("email") or "").strip()
    key = (data.get("api_key") or "").strip()
    base_url, error = _base_url_or_error(data.get("base_url"))
    if error:
        return VerifyResult(status="error", message=error)
    params = {"key": key}
    if email:
        # 只在用户确实填了邮箱时才带上，避免无谓外发
        params["email"] = email
    with make_client() as client:
        resp = client.get(_api_url(base_url, "info/my"), params=params)
    status = resp.status_code
    if status == 200:
        payload = safe_json(resp) or {}
        if payload.get("error") is True:
            errmsg = _sanitize(str(payload.get("errmsg") or "账号无效"), email, key)
            if _quota_limited(errmsg):
                return VerifyResult(
                    status="restricted",
                    message=f"凭据有效，但账号额度/频率受限: {errmsg}",
                )
            return VerifyResult(status="invalid", message=f"凭证无效: {errmsg}")
        if payload.get("error") is False:
            info = {}
            if payload.get("fcoin") is not None:
                info["fcoin"] = payload.get("fcoin")
            if payload.get("vip_level") is not None:
                info["vip_level"] = payload.get("vip_level")
            return VerifyResult(status="valid", message="凭证有效", account_info=info or None)
        return _unconfirmed(status, _sanitize(body_snippet(resp), email, key))
    return _unconfirmed(status, _sanitize(body_snippet(resp), email, key))


@guarded
def verify(data):
    data = data or {}
    # 只要求 API Key：email 上游不校验，缺了不影响判定
    if not (data.get("api_key") or "").strip():
        return VerifyResult(status="invalid", message="API Key 为空")
    return _verify(data)


def get_display_summary(data):
    data = data or {}
    email = (data.get("email") or "").strip()
    key = (data.get("api_key") or "").strip()
    parts = [NAME]
    if email:
        parts.append(email)
    if key:
        parts.append(_mask_secret(key))
    return " · ".join(parts)


# ── 可选操作：账号信息 / 资产搜索（均为只读） ──────────────

_ACCOUNT_ROWS = (
    ("username", "用户名"),
    ("email", "邮箱"),
    ("vip_level", "会员等级"),
    ("isvip", "是否会员"),
    ("fcoin", "F 币"),
    ("remain_api_query", "剩余 API 查询次数"),
    ("remain_api_data", "剩余 API 数据量"),
    ("remain_free_point", "剩余免费 F 点"),
    ("fofa_point", "FOFA 点"),
    ("expiration", "账号到期时间"),
)

_SEARCH_COLUMNS = [
    {"key": "host", "label": "主机", "mono": True},
    {"key": "ip", "label": "IP", "mono": True, "width": 130},
    {"key": "port", "label": "端口", "mono": True, "width": 80},
    {"key": "title", "label": "标题"},
]


def _auth_params(key, email):
    params = {"key": key}
    if email:
        # 同 verify：用户填了邮箱才带上，避免无谓外发
        params["email"] = email
    return params


def actions(data):
    """声明可用操作（凭据含 api_key 时提供账号信息与资产搜索）。"""
    data = data or {}
    if not (data.get("api_key") or "").strip():
        return []
    return [
        {
            "id": "account_info",
            "name": "账号信息",
            "kind": "list",
            "group": "账户",
            "order": 10,
            "submit": "刷新",
            "description": "查看当前 API Key 对应的账号：用户名、会员等级、F 币与剩余查询/数据额度（只读）",
            "columns": [
                {"key": "item", "label": "项目", "width": 180},
                {"key": "value", "label": "值", "mono": True},
            ],
            "empty_text": "未获取到账号信息",
        },
        {
            "id": "search",
            "name": "资产搜索",
            "kind": "list",
            "group": "查询",
            "order": 20,
            "submit": "搜索",
            "description": "按 FOFA 语法搜索资产（只读）；会消耗账号的 API 查询次数与 F 点，请控制条数",
            "fields": [
                {"key": "query", "label": "查询语句", "type": "text", "required": True,
                 "placeholder": '例如：title="后台" && country="CN"'},
                {"key": "page", "label": "页码", "type": "number", "default": "1"},
                {"key": "size", "label": "每页条数", "type": "number", "default": "20",
                 "placeholder": "1-100",
                 "hint": "每次搜索都会消耗 API 查询次数与 F 点；默认 20，上限 100，建议按需调小"},
            ],
            "columns": _SEARCH_COLUMNS,
            "empty_text": "没有匹配的资产（也可能是查询语法有误）",
        },
    ]


def _as_int(value, default, low, high=None):
    """页码 / 条数兼容 int 与数字字符串；非法时回落默认值，越界时夹到区间内。"""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if high is not None:
        number = min(number, high)
    return max(number, low)


def _http_error(status, resp, email, key):
    snippet = _sanitize(body_snippet(resp), email, key)
    if status in (401, 403):
        message = f"鉴权失败或权限不足（HTTP {status}）"
    elif status == 429:
        message = "请求过于频繁或额度不足（HTTP 429）"
    else:
        message = f"查询失败（HTTP {status}）"
    if snippet:
        message = f"{message}: {snippet}"
    return {"ok": False, "error": message}


def _run_account_info(key, email, base_url):
    with make_client() as client:
        resp = client.get(_api_url(base_url, "info/my"), params=_auth_params(key, email))
    payload = safe_json(resp) or {}
    if resp.status_code != 200:
        return _http_error(resp.status_code, resp, email, key)
    if payload.get("error") is True:
        errmsg = _sanitize(
            str(payload.get("errmsg") or payload.get("message") or "账号无效"), email, key)
        return {"ok": False, "error": f"查询账号信息失败: {errmsg}"}
    if payload.get("error") is not False:
        return _http_error(resp.status_code, resp, email, key)

    rows = []
    for field_name, label in _ACCOUNT_ROWS:
        value = payload.get(field_name)
        if value is None:
            continue
        if isinstance(value, bool):
            value = "是" if value else "否"
        value = str(value).strip()
        if not value:
            continue
        rows.append({"item": label, "value": value})
    return {"ok": True, "rows": rows, "total": len(rows)}


def _run_search(key, email, params, base_url):
    query = (params.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "请填写查询语句"}
    page = _as_int(params.get("page"), 1, 1)
    size = _as_int(params.get("size"), 20, 1, 100)
    qbase64 = base64.b64encode(query.encode("utf-8")).decode("ascii")
    query_params = {
        "key": key,
        "qbase64": qbase64,
        "page": page,
        "size": size,
        "fields": SEARCH_FIELDS,
    }
    with make_client() as client:
        resp = client.get(_api_url(base_url, "search/all"), params=query_params)
    payload = safe_json(resp) or {}
    if resp.status_code != 200:
        return _http_error(resp.status_code, resp, email, key)
    if payload.get("error") is True:
        errmsg = _sanitize(
            str(payload.get("errmsg") or payload.get("message") or "查询失败"), email, key)
        return {"ok": False, "error": f"搜索失败: {errmsg}"}
    if payload.get("error") is not False:
        return _http_error(resp.status_code, resp, email, key)

    results = payload.get("results")
    results = results if isinstance(results, list) else []
    keys = [column["key"] for column in _SEARCH_COLUMNS]
    rows = []
    for item in results:
        if isinstance(item, (list, tuple)):
            values = list(item) + [""] * (len(keys) - len(item))
            rows.append({name: values[index] for index, name in enumerate(keys)})
        elif isinstance(item, dict):
            rows.append({name: item.get(name, "") for name in keys})

    total = payload.get("size")
    total = total if isinstance(total, int) else len(rows)
    has_more = page * size < total
    return {"ok": True, "rows": rows, "total": total, "has_more": has_more}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作：账号信息 / 资产搜索；异常只回异常类型名（避免 URL 里的 key 外泄）。"""
    data = data or {}
    params = params or {}
    try:
        key = (data.get("api_key") or "").strip()
        if not key:
            return {"ok": False, "error": "缺少 API Key"}
        email = (data.get("email") or "").strip()
        base_url, error = _base_url_or_error(data.get("base_url"))
        if error:
            return {"ok": False, "error": error}
        if action_id == "account_info":
            return _run_account_info(key, email, base_url)
        if action_id == "search":
            return _run_search(key, email, params, base_url)
        return {"ok": False, "error": "未知操作"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}
