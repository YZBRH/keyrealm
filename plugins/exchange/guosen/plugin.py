"""国信证券凭证验证插件（plugins/exchange/ 类别下的独立子插件）。

一个插件装两类**互不通用**的国信密钥，由 `kind` 选择器区分：

- ``skill_gateway``（``GS_API_KEY``，形如 ``V2V-...``）：国信 Skill 网关的单个 API Key。
  验证方式：带 ``apiKey`` + ``softName`` 调用只读行情接口 ``queryHQInfo``，取一只固定股票
  （600519）。网关返回 ``result.code == 0`` 即有效；``197001`` 是 Key 格式/有效性错误，
  ``65556`` 是 ``softName`` 未注册，``197009`` 是路由不存在。

- ``openapi_aksk``（AK / SK）：国信开放 API 平台的企业应用密钥，请求需按官方规范做
  HMAC-SHA256 签名（``X-GS-API-*`` 头）。该平台没有通用校验接口，必须针对一个**已授权
  接口**发起请求才能判断，因此凭据里提供可选的「验证接口 URL」与项目路由头；未填写时
  只保存、不做在线校验。

参考文档：
- Skill 网关：https://www.skillhub.cn/skills/guosen-securities/guosen-stock-market
- 开放 API 签名：https://openapi.guosen.com.cn/doc/signature/gsApiSignature/
"""
from __future__ import annotations

import hashlib
import hmac
import re
import ssl
import uuid
from base64 import b64encode
from email.utils import formatdate
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    guarded,
    json_any,
    log,
    mask_secret,
    proxy,
    safe_json,
    timeout,
)

NAME = "国信证券"

KIND_SKILL = "skill_gateway"
KIND_OPENAPI = "openapi_aksk"
KIND_LABELS = {
    KIND_SKILL: "Skill 网关",
    KIND_OPENAPI: "开放 API",
}

DEFAULT_BASE_URL = "https://dgzt.guosen.com.cn/skills"
QUOTE_PATH = "/gsnews/market/agentbot/queryHQInfo/1.0"
RANK_PATH = "/gsnews/market/agentbot/queryMultiHQ/1.0"
# 只读、固定的样例标的：用于确认 Key 可用，不涉及账户或交易数据。
SAMPLE_CODE = "600519"
SAMPLE_SET_CODE = "1"

# 国信网关的错误码（实测）：
CODE_OK = "0"
CODE_BAD_KEY = "197001"      # APIKEY 格式/有效性错误
CODE_BAD_PARAM = "65556"     # softName 未注册等参数不匹配
CODE_NO_ROUTE = "197009"     # 网关无对应路由

OPENAPI_SIGNATURE_HEADER = "X-GS-API-SIGNATURE"
OPENAPI_DATE_HEADER = "X-GS-API-DATE"
OPENAPI_AK_HEADER = "X-GS-API-AK"
OPENAPI_ALGORITHM_HEADER = "X-GS-API-ALGORITHM"


def _kind(data: dict) -> str:
    kind = str((data or {}).get("kind") or KIND_SKILL).strip()
    return kind if kind in KIND_LABELS else KIND_SKILL


def _base_url(data: dict) -> str:
    base = str((data or {}).get("base_url") or "").strip() or DEFAULT_BASE_URL
    return base.rstrip("/")


def _result_of(payload: Any) -> dict:
    """网关的 ``result`` 可能是对象，也可能是单元素数组。"""
    if not isinstance(payload, dict):
        return {}
    result = payload.get("result")
    if isinstance(result, list):
        result = result[0] if result else {}
    return result if isinstance(result, dict) else {}


def validate(data) -> list[str]:
    """按密钥种类校验必填项；通用字段校验（select 选项等）由框架负责。"""
    data = data or {}
    kind = _kind(data)
    errors: list[str] = []
    if kind == KIND_SKILL:
        if not str(data.get("api_key") or "").strip():
            errors.append("GS_API_KEY 不能为空")
        if not str(data.get("soft_name") or "").strip():
            errors.append("接入渠道（softName）不能为空")
        base = _base_url(data)
        if not base.startswith(("http://", "https://")):
            errors.append("Skill 网关地址必须是 http(s) URL")
    else:
        if not str(data.get("access_key") or "").strip():
            errors.append("Access Key（AK）不能为空")
        if not str(data.get("secret_key") or "").strip():
            errors.append("Secret Key（SK）不能为空")
        verify_url = str(data.get("verify_url") or "").strip()
        if verify_url and not verify_url.startswith(("http://", "https://")):
            errors.append("验证接口 URL 必须是 http(s) 地址")
    return errors


# ── Skill 网关 ────────────────────────────────────────────

def _legacy_client() -> httpx.Client:
    """国信网关的 TLS 兼容客户端。

    国信 Skill 网关与开放 API 网关在部分出口上只接受 TLS 1.2 + 旧密码套件；标准握手会
    直接断连。这里沿用官方 Skill 脚本的做法：宽松密码表、允许 legacy server connect、
    不校验证书。代理仍然走 ``plugin_sdk.proxy()``，匿名模式下拿不到代理会抛错，不会静默直连。
    """
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.set_ciphers("ALL:@SECLEVEL=0")
    except ssl.SSLError:
        pass
    context.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x00000004)
    transport = httpx.HTTPTransport(verify=context, proxy=proxy())
    return httpx.Client(transport=transport, timeout=timeout(), follow_redirects=True)


def _skill_params(data: dict, extra: dict) -> dict:
    """网关公共参数 + 接口私有参数（apiKey 只出现在请求中，不进日志/提示）。"""
    params = {
        "softName": str(data.get("soft_name") or "tx_skills").strip(),
        "apiKey": str(data.get("api_key") or "").strip(),
        "sysVer": "1.0",
        "skillName": "gs_stock_financial_query",
        "reqId": str(uuid.uuid4()),
    }
    params.update(extra)
    return params


def _skill_get(data: dict, path: str, extra: dict):
    """GET 一个 Skill 网关接口；调用方负责解析响应与判定错误码。"""
    with _legacy_client() as client:
        return client.get(_base_url(data) + path, params=_skill_params(data, extra))


def _quote_params(data: dict) -> dict:
    return _skill_params(data, {
        "code": SAMPLE_CODE,
        "setCode": SAMPLE_SET_CODE,
        "target": "0",
    })


# 响应体里能明确指向「凭据本身无效」的固定短语；只有命中这些才把 401/403 判成 invalid。
# 不收录裸 ``invalid`` / ``unauthorized`` / ``无效`` / ``未授权``：通用 JSON 错误
# （``invalid request`` / ``invalid parameter``）和权限语义也会含这些词，不能据此否定凭据。
_CREDENTIAL_REJECT_RE = re.compile(
    r"(?:bad|invalid|incorrect|wrong)\s*[_\s-]*(?:api[\s_-]*key|apikey)\b"
    r"|(?:api[\s_-]*key|apikey)\s*(?:is\s+)?(?:invalid|error|not\s+valid|expired|disabled|revoked)"
    r"|(?:invalid|incorrect|wrong)\s*[_\s-]*(?:credential|token)s?\b"
    r"|(?:api[\s_-]*key|apikey|密钥|gs_api_key)\s*(?:is\s+)?(?:无效|错误|失效|被拒|拒绝)"
    r"|(?:无效|错误|非法).{0,6}(?:api[\s_-]*key|apikey|密钥)",
    re.IGNORECASE,
)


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


def _credential_rejected_evidence(code: str, message: str = "", payload=None) -> bool:
    """判断 401/403 响应体是否给出「凭据无效」的明确证据。

    401/403 也可能只是权限不足或网关策略拦截（Key 未必无效），此时不能判 invalid。
    已解析 JSON（对象 / 数组 / 顶层字符串）逐字符串值独立匹配明确凭据短语，
    不跨字段拼接，也不收裸 ``invalid`` / ``unauthorized`` / ``无效`` 等泛化词。
    """
    if code in (CODE_BAD_KEY, "401", "403"):
        return True
    texts = [message or ""]
    if isinstance(payload, (dict, list, str)):
        texts.extend(_collect_strings(payload))
    return any(_CREDENTIAL_REJECT_RE.search(text or "") for text in texts)


def _http_status_error(resp, detail: str, subject: str) -> VerifyResult:
    """非 2xx 的统一结论：任何非 2xx 都不判 valid。"""
    status = resp.status_code
    if status == 404:
        return VerifyResult(
            status="error",
            message="网关接口不存在（HTTP 404）：请确认 Skill 网关地址是否正确",
        )
    if status == 429:
        return VerifyResult(
            status="error",
            message="网关限流（HTTP 429）：请求过于频繁，请稍后重试",
        )
    if status >= 500:
        return VerifyResult(
            status="error",
            message=f"网关服务端错误（HTTP {status}）：{detail}",
        )
    return VerifyResult(
        status="error",
        message=f"无法确认 {subject} 状态（HTTP {status}）：{detail}",
    )


def _verify_skill(data: dict, api_key: str) -> VerifyResult:
    soft_name = str(data.get("soft_name") or "tx_skills").strip()
    log(f"校验国信 Skill 网关 Key {mask_secret(api_key)}（softName={soft_name}）")
    with _legacy_client() as client:
        resp = client.get(_base_url(data) + QUOTE_PATH, params=_quote_params(data))

    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    result = _result_of(payload)
    code = str(result.get("code", "")).strip()
    message = str(result.get("msg") or "").strip()
    detail = message or body_snippet(resp)

    # HTTP 状态码优先：非 2xx 的响应体即使带 result.code==0 也不能说明 Key 有效。
    if not (200 <= resp.status_code < 300):
        if resp.status_code in (401, 403):
            if _credential_rejected_evidence(code, message, raw_payload):
                return VerifyResult(
                    status="invalid",
                    message=f"GS_API_KEY 无效或不被接受（HTTP {resp.status_code}）",
                )
            return VerifyResult(
                status="error",
                message=f"无法确认 GS_API_KEY 状态（HTTP {resp.status_code}）："
                        f"可能是权限不足或网关策略拦截，{detail}",
            )
        return _http_status_error(resp, detail, "GS_API_KEY")

    if code == CODE_OK:
        body = payload.get("object")
        if not isinstance(body, (dict, list)) or not body:
            body = payload.get("data")
        if isinstance(body, (dict, list)) and body:
            return VerifyResult(
                status="valid",
                message=f"GS_API_KEY 有效（softName={soft_name}）",
            )
        return VerifyResult(
            status="error",
            message="网关返回成功状态但缺少 object/data 数据，未判定有效",
        )
    if code == CODE_BAD_KEY:
        return VerifyResult(status="invalid", message="GS_API_KEY 无效或格式不被接受")
    if code == CODE_BAD_PARAM:
        return VerifyResult(
            status="error",
            message=f"接入渠道 softName 未注册或参数不匹配：{message or code}",
        )
    if code == CODE_NO_ROUTE:
        return VerifyResult(status="error", message=f"网关路由不可用：{message or code}")
    return VerifyResult(
        status="error",
        message=f"无法确认 GS_API_KEY 状态（HTTP {resp.status_code}"
                + (f"，code {code}" if code else "") + f"）：{detail}",
    )


# ── 开放 API（AK/SK）──────────────────────────────────────

def _canonical_query(query: str) -> str:
    """按开放 API 规范生成 canonical_query_string：参数名/值 URL 编码后按 key 排序。"""
    pairs = parse_qsl(query or "", keep_blank_values=True)
    pairs.sort(key=lambda item: (item[0], item[1]))
    return urlencode(pairs)


def openapi_signature(
    method: str,
    path: str,
    query: str,
    access_key: str,
    secret_key: str,
    date_str: str,
    signed_headers: Optional[dict] = None,
) -> str:
    """按国信开放 API 文档生成 ``X-GS-API-SIGNATURE``（base64(HMAC-SHA256)）。

    ``signed_headers`` 仅用于与其他语言示例对齐；默认不参与签名。
    """
    canonical_query = _canonical_query(query)
    headers_string = ""
    if signed_headers:
        headers_string = "\n".join(f"{k}:{v}" for k, v in signed_headers.items()) + "\n"
    signing_string = "\n".join([
        method.upper(), path or "/", canonical_query,
        access_key, date_str, headers_string,
    ])
    digest = hmac.new(
        secret_key.encode("utf-8"), signing_string.encode("utf-8"), hashlib.sha256
    ).digest()
    return b64encode(digest).decode("ascii")


def _openapi_headers(data: dict, method: str, verify_url: str) -> dict:
    parts = urlsplit(verify_url)
    access_key = str(data.get("access_key") or "").strip()
    secret_key = str(data.get("secret_key") or "").strip()
    date_str = formatdate(usegmt=True)
    headers = {
        OPENAPI_AK_HEADER: access_key,
        OPENAPI_DATE_HEADER: date_str,
        OPENAPI_ALGORITHM_HEADER: "hmac-sha256",
        OPENAPI_SIGNATURE_HEADER: openapi_signature(
            method, parts.path or "/", parts.query, access_key, secret_key, date_str,
        ),
    }
    for key, field in (
        ("X-GS-API-PROJECT", "route_project"),
        ("X-GS-API-CLUSTER", "route_cluster"),
        ("X-GS-API-ROUTER", "route_router"),
    ):
        value = str(data.get(field) or "").strip()
        if value:
            headers[key] = value
    return headers


def _verify_openapi(data: dict, access_key: str) -> VerifyResult:
    verify_url = str(data.get("verify_url") or "").strip()
    if not verify_url:
        return VerifyResult(
            status="error",
            message="开放 API 需要填写「验证接口 URL」才能在线校验："
                    "AK/SK 已保存，但没有已授权接口时无法判断有效性",
        )
    parts = urlsplit(verify_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return VerifyResult(status="error", message="验证接口 URL 不合法（必须是完整的 http(s) 地址）")

    log(f"校验国信开放 API AK {mask_secret(access_key)} → {parts.scheme}://{parts.netloc}{parts.path}")
    headers = _openapi_headers(data, "GET", verify_url)
    with _legacy_client() as client:
        resp = client.get(verify_url, headers=headers)

    if 200 <= resp.status_code < 300:
        payload = safe_json(resp)
        if payload is None and resp.content:
            return VerifyResult(
                status="error",
                message="验证接口返回的不是 JSON（可能填成了网页地址），未判定有效性",
            )
        code = str(payload.get("code", "")).strip() if isinstance(payload, dict) else ""
        if code in ("401", "403"):
            return VerifyResult(
                status="invalid",
                message=f"开放 API 凭证无效（响应 code {code}）",
            )
        return VerifyResult(
            status="valid",
            message=f"开放 API 凭证有效（验证接口返回 HTTP {resp.status_code}）",
            account_info={"http_status": resp.status_code},
        )
    if resp.status_code == 401:
        return VerifyResult(
            status="invalid",
            message=f"开放 API 凭证无效（HTTP 401）：{body_snippet(resp)}",
        )
    if resp.status_code == 403:
        return VerifyResult(
            status="error",
            message="无法确认（HTTP 403）：AK/SK 可能有效但无权访问该接口，或签名被网关拒绝",
        )
    if resp.status_code == 404:
        return VerifyResult(
            status="error",
            message="验证接口不存在（HTTP 404）：请确认 URL、项目与路由头",
        )
    return VerifyResult(
        status="error",
        message=f"无法确认开放 API 凭证状态（HTTP {resp.status_code}）：{body_snippet(resp)}",
    )


@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    kind = _kind(data)
    if kind == KIND_SKILL:
        api_key = str(data.get("api_key") or "").strip()
        if not api_key:
            return VerifyResult(status="invalid", message="GS_API_KEY 为空")
        return _verify_skill(data, api_key)

    access_key = str(data.get("access_key") or "").strip()
    if not access_key:
        return VerifyResult(status="invalid", message="Access Key（AK）为空")
    if not str(data.get("secret_key") or "").strip():
        return VerifyResult(status="invalid", message="Secret Key（SK）为空")
    return _verify_openapi(data, access_key)


# ── 可选操作：Skill 网关只读行情查询 ─────────────────────

# 行情代码只允许字母、数字与点，既覆盖 A 股 / 港股 / 美股代码，也避免把任意串带进上游
_CODE_RE = re.compile(r"^[0-9A-Za-z.]{1,16}$")

_SET_CODE_OPTIONS = [
    {"value": "0", "label": "深圳"},
    {"value": "1", "label": "上海"},
    {"value": "2", "label": "北交所"},
    {"value": "-1", "label": "港股"},
    {"value": "74", "label": "美股"},
]

_SET_DOMAIN_OPTIONS = [
    {"value": "6", "label": "沪深 A 股"},
    {"value": "0", "label": "上证 A 股"},
    {"value": "2", "label": "深证 A 股"},
    {"value": "14", "label": "创业板"},
    {"value": "14515", "label": "北交所"},
    {"value": "11005", "label": "沪深 ETF"},
]


def _skill_action_error(payload: Any, resp) -> str:
    """把网关错误压成一句人话（HTTP 状态码优先，其次才是业务码）。"""
    result = _result_of(payload)
    code = str(result.get("code", "")).strip()
    message = str(result.get("msg") or "").strip()

    # 非 2xx 一律失败：状态码优先，避免代理/网关拒绝时正文仍带 code 0。
    if not (200 <= resp.status_code < 300):
        if resp.status_code in (401, 403):
            return f"GS_API_KEY 被拒绝（HTTP {resp.status_code}）"
        if resp.status_code == 404:
            return "网关接口不存在（HTTP 404）：请确认 Skill 网关地址是否正确"
        if resp.status_code == 429:
            return "网关限流（HTTP 429）：请求过于频繁，请稍后重试"
        if resp.status_code >= 500:
            return f"网关服务端错误（HTTP {resp.status_code}）：{body_snippet(resp)}"
        return f"查询失败（HTTP {resp.status_code}）：{body_snippet(resp)}"

    if code == CODE_BAD_KEY:
        return "GS_API_KEY 无效或格式不被接受"
    if code == CODE_BAD_PARAM:
        return f"接入渠道 softName 未注册或参数不匹配：{message or code}"
    if code == CODE_NO_ROUTE:
        return f"网关路由不可用：{message or code}"
    detail = message or body_snippet(resp)
    return (
        f"查询失败（HTTP {resp.status_code}"
        + (f"，code {code}" if code else "")
        + f"）：{detail}"
    )


def _skill_query(data: dict, path: str, extra: dict):
    """调用网关只读接口，成功返回 (payload, None)，失败返回 (None, 错误文案)。"""
    resp = _skill_get(data, path, extra)
    payload = safe_json(resp) or {}
    code = str(_result_of(payload).get("code", "")).strip()
    # HTTP 状态码优先：任何非 2xx 都不是成功，哪怕正文里 code 写成 0。
    if not (200 <= resp.status_code < 300):
        return None, _skill_action_error(payload, resp)
    if code != CODE_OK:
        return None, _skill_action_error(payload, resp)
    return payload, None


def _quote_text(quote: dict) -> str:
    """把单只证券的实时行情格式化为多行文本。"""

    def text(key: str) -> str:
        value = quote.get(key)
        return "-" if value in (None, "") else str(value)

    name = text("name") if text("name") != "-" else text("code")
    return "\n".join([
        f"{name}（{text('code')}）",
        f"最新价：{text('now')}    涨跌：{text('priceChange')}（{text('priceChangePct')}%）",
        f"昨收：{text('close')}    最高：{text('max')}    最低：{text('min')}",
        f"成交量：{text('vol')}    成交额：{text('amount')}",
        f"时间：{text('date')} {text('time')}",
    ])


def actions(data) -> list[dict]:
    """Skill 网关凭据提供只读行情查询；开放 API 无通用只读接口，不提供操作。"""
    data = data or {}
    if _kind(data) != KIND_SKILL or not str(data.get("api_key") or "").strip():
        return []
    return [
        {
            "id": "quote",
            "name": "查询实时行情",
            "kind": "form",
            "group": "行情",
            "order": 10,
            "submit": "查询",
            "fields": [
                {
                    "key": "code",
                    "label": "证券代码",
                    "type": "text",
                    "required": True,
                    "placeholder": "如 600519、00700",
                },
                {
                    "key": "set_code",
                    "label": "市场",
                    "type": "select",
                    "default": "1",
                    "options": _SET_CODE_OPTIONS,
                },
            ],
        },
        {
            "id": "market_rank",
            "name": "查看涨跌幅排名",
            "kind": "list",
            "group": "行情",
            "order": 20,
            "submit": "刷新",
            "fields": [
                {
                    "key": "set_domain",
                    "label": "范围",
                    "type": "select",
                    "default": "6",
                    "options": _SET_DOMAIN_OPTIONS,
                },
                {
                    "key": "sort_type",
                    "label": "排序",
                    "type": "select",
                    "default": "1",
                    "options": [
                        {"value": "1", "label": "涨幅榜"},
                        {"value": "2", "label": "跌幅榜"},
                    ],
                },
                {
                    "key": "want_num",
                    "label": "返回数量",
                    "type": "number",
                    "default": 10,
                    "required": False,
                },
            ],
            "columns": [
                {"key": "code", "label": "代码", "mono": True},
                {"key": "name", "label": "名称"},
                {"key": "now", "label": "最新价", "mono": True},
                {"key": "priceChangePct", "label": "涨跌幅", "mono": True},
                {"key": "amount", "label": "成交额", "mono": True},
            ],
            "empty_text": "没有返回排名数据",
        },
    ]


def _rank_number(params: dict) -> int:
    try:
        value = int(params.get("want_num") or 10)
    except (TypeError, ValueError):
        value = 10
    return max(1, min(80, value))


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行 Skill 网关只读行情查询。不抛出异常、不回显密钥、错误不含 URL。"""
    try:
        if action_id not in ("quote", "market_rank"):
            return {"ok": False, "error": "未知操作"}

        data = data or {}
        params = params or {}
        if _kind(data) != KIND_SKILL:
            return {"ok": False, "error": "该操作仅适用于 Skill 网关凭据"}
        if not str(data.get("api_key") or "").strip():
            return {"ok": False, "error": "缺少 GS_API_KEY"}

        if action_id == "quote":
            code = str(params.get("code") or "").strip()
            if not _CODE_RE.match(code):
                return {"ok": False, "error": "证券代码不合法（只允许字母、数字与点）"}
            set_code = str(params.get("set_code") or "1").strip()
            if set_code not in {option["value"] for option in _SET_CODE_OPTIONS}:
                set_code = "1"
            target = "3" if set_code in ("-1", "74") else "0"
            payload, error = _skill_query(data, QUOTE_PATH, {
                "code": code, "setCode": set_code, "target": target,
            })
            if error:
                return {"ok": False, "error": error}
            quote = payload.get("object")
            if not isinstance(quote, dict) or not quote:
                return {"ok": False, "error": "接口未返回行情数据"}
            return {"ok": True, "output": _quote_text(quote)}

        set_domain = str(params.get("set_domain") or "6").strip()
        if set_domain not in {option["value"] for option in _SET_DOMAIN_OPTIONS}:
            set_domain = "6"
        sort_type = "2" if str(params.get("sort_type") or "1").strip() == "2" else "1"
        payload, error = _skill_query(data, RANK_PATH, {
            "setDomain": set_domain,
            "wantNum": str(_rank_number(params)),
            "sortType": sort_type,
            "target": "0",
        })
        if error:
            return {"ok": False, "error": error}
        items = payload.get("data")
        if not isinstance(items, list):
            return {"ok": False, "error": "接口未返回排名数据"}
        rows = [{
            "code": str(row.get("code") or ""),
            "name": str(row.get("name") or ""),
            "now": str(row.get("now") or ""),
            "priceChangePct": str(row.get("priceChangePct") or ""),
            "amount": str(row.get("amount") or ""),
        } for row in items if isinstance(row, dict)]
        return {"ok": True, "rows": rows, "total": len(rows)}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}
