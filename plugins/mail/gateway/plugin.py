"""短信网关 / 接码服务商凭据验证插件（plugins/mail/ 类别下的通用子插件）。

**为什么字段是通用的**：这批服务商在同一件事上的叫法完全不同（accessKey / appKey / apiKey /
account / clientId / productToken / instanceId …），一家一个插件既冗余又难维护，因此做成
「服务商 + 通用标识/密钥 + 附加参数」的信封，各家命名照实写进 manifest 的 hint 里。

**只做只读校验，绝不发短信**：短信网关的常规校验手段就是「发一条短信看是否成功」，那会真的
投递、产生费用，并可能触发风控（限速、封号）。更麻烦的是这批厂商普遍把**发送接口的参数校验放在
鉴权之前**，用发送接口探活只会拿到「参数错误」，既不能证明有效也不能证明无效。因此本插件只调
**余额 / 模板 / 日志 / 交易**这类只读接口，且**每个判定都经过阴性对照**（乱写凭据看报文是否
真的不同）。找不到只读接口的服务商一律给 ``unknown`` 并说明原因——**不猜、不给假结论**。

各家只读校验接口与判定依据（判定均以阴性对照为依据）：

- **Engagelab（WhatsApp）** ``GET https://wa.api.engagelab.cc/v1/templates``
  + ``Authorization: Basic base64(apiKey:apiSecret)``
  → 200 返回模板数组为有效；乱写 → 401 ``{"code":2001,"message":"invalid token"}``。
- **Infobip** ``GET https://api.infobip.com/sms/1/logs?limit=1`` + ``Authorization: App {apiKey}``
  → 200 ``{"results":[]}`` 为有效；**401 = 失效**；403 ``"Unauthorized access"`` 只说明**该入口**
  没有这个 Key 的访问权限，「被服务端识别」不等于「可用」，故报 ``error``。
- **CM / cmtelecom** ``GET https://api.cm.com/v1.2/transactions/`` + ``X-CM-PRODUCTTOKEN: {productToken}``
  → 200 ``{"status":1,…}`` 有效；乱写 → 401 ``{"status":9,"message":"Authorization failed"}``。
  发送端点 ``gw.cmtelecom.com`` 报 ``No account found`` 是端点自身的报错，不代表凭据失效。
- **nxcloud** ``POST https://api.nxcloud.com/api/common/getBalance``（form: ``appkey`` + ``secretkey``）
  → 判别力在**字段值**：乱写凭据同样回 ``code:"0"``，但 ``balance``/``currency`` 全为 ``null``。
- **laaffic** ``GET https://api.laaffic.com/v3/getBalance``
  + ``Api-Key`` / ``Sign = MD5(apiKey+apiSecret+timestamp)`` / ``Timestamp``
  → 鉴权失败 ``{"status":"-1","reason":"Authentication error"}``；
  ``{"status":"-2","reason":"Restricted IP access"}`` 说明凭据正确但源 IP 不在白名单，仍判有效。
- **buka / itniotech** ``GET https://api.itniotech.com/sms/getBalance``（同样的三个头）
  → 200 ``{"status":"0","balance":"0","reason":"success"}`` 有效；
  乱写 → ``{"status":"-1","reason":"Authentication error"}``。
- **Ultramsg** 无法校验：``api.ultramsg.com`` 对**任意**路径都返回
  404 ``{"error":"Your instance has been Stopped due to non-payment…"}``，假 token、假 instanceId
  同一段文案，无可区分信号 ⇒ 报 ``unknown``。

除验证外还提供可选的只读操作「查看账户 / 余额」：对上述 8 家有只读接口的服务商复用同一批
端点（余额 / 模板 / 日志 / 交易 / 实例状态），**同样不发送短信**；没有只读接口或未指定服务商时
不提供该操作。

仅从框架层 backend.plugin_sdk 复用通用工具。

参考文档（Engagelab）：https://www.engagelab.com/zh_CN/docs/whatsapp/rest-api/template-management-api
参考文档（Infobip）：https://www.infobip.com/docs/api
参考文档（CM / cmtelecom）：https://developers.cm.com/
参考文档（laaffic）：https://www.laaffic.com/api/account/getBalance/
参考文档（buka / itniotech）：https://www.itniotech.com/api/account/getBalance/
参考文档（Ultramsg）：https://docs.ultramsg.com/
"""
from __future__ import annotations

import base64
import hashlib
import time
from datetime import datetime, timedelta, timezone

from backend.plugin_sdk import VerifyResult, body_snippet, first_list, guarded, log, make_client

NAME = "短信服务商"
VENDOR_FIELD = "vendor"
KEY_FIELD = "app_key"
SECRET_FIELD = "app_secret"
EXTRA_FIELD = "extra_params"

# 有只读接口、可自动判定的 8 家
VENDOR_ENGAGELAB = "engagelab"
VENDOR_INFOBIP_IN = "infobip_in"
VENDOR_INFOBIP_HK = "infobip_hk"
VENDOR_CM = "cm"
VENDOR_LAAFFIC = "laaffic"
VENDOR_NXCLOUD = "nxcloud"
VENDOR_BUKA = "buka"
VENDOR_ULTRAMSG = "ultramsg"

NETWORK_VENDORS = frozenset({
    VENDOR_ENGAGELAB, VENDOR_INFOBIP_IN, VENDOR_INFOBIP_HK, VENDOR_CM,
    VENDOR_LAAFFIC, VENDOR_NXCLOUD, VENDOR_BUKA, VENDOR_ULTRAMSG,
})
# 需要「标识 + 密钥」成对的服务商（其余三类只需标识）
PAIRED_VENDORS = frozenset({VENDOR_ENGAGELAB, VENDOR_LAAFFIC, VENDOR_NXCLOUD, VENDOR_BUKA, VENDOR_ULTRAMSG})

# 仅用于拼提示语；含已从下拉移除的历史厂商（老凭据仍能报到名字）
VENDOR_LABELS = {
    "kmi": "kmi",
    "nxcloud": "nxcloud",
    "infobip_in": "Infobip（印度）",
    "infobip_hk": "Infobip（香港 / info-bip-hk）",
    "infinity": "infinity",
    "zhuwei": "zhuwei / zw",
    "cm": "CM / cmtelecom",
    "hkmi": "hkmi",
    "buka": "buka / itniotech",
    "iway": "iway",
    "laaffic": "laaffic",
    "mengwang": "mengwang",
    "linkinfo": "linkinfo",
    "eva": "eva",
    "engagelab": "WhatsApp Engagelab",
    "ultramsg": "Ultramsg",
}

ENGAGELAB_TEMPLATES_URL = "https://wa.api.engagelab.cc/v1/templates"
INFOBIP_LOGS_URL = "https://api.infobip.com/sms/1/logs"
CM_TRANSACTIONS_URL = "https://api.cm.com/v1.2/transactions/"
LAAFFIC_BALANCE_URL = "https://api.laaffic.com/v3/getBalance"
NXCLOUD_BALANCE_URL = "https://api.nxcloud.com/api/common/getBalance"
BUKA_BALANCE_URL = "https://api.itniotech.com/sms/getBalance"
ULTRAMSG_STATUS_URL = "https://api.ultramsg.com/{instance}/instance/status"

# 签名类的两个头：签名口径 MD5(标识 + 密钥 + 时间戳)，时间戳单位为**秒**
# （毫秒会拿到 {"status":"-16","reason":"Timestamp expires"}）
SIGN_TIMESTAMP_MS = False

# Engagelab：HTTP 200 但 errcode 1002 表示它没认出 app_key（请求头写法问题，不是凭据问题）
ENGAGELAB_ERRCODE_APP_KEY_MISSING = 1002
# Infobip：403 只有在带这段文案时才算「凭据被认可但无权访问」
INFOBIP_UNAUTHORIZED_MARK = "unauthorized"
# laaffic：鉴权已过、但源 IP 不在白名单（凭据本身是对的）
LAAFFIC_IP_RESTRICTED_STATUS = "-2"
# 签名类统一的「鉴权失败」特征
AUTH_FAILED_MARK = "authentication error"
# 签名类的前置校验特征：缺某个头时回 ``The X cannot be empty``，属请求没拼全，与凭据无关
MISSING_FIELD_MARK = "cannot be empty"
# Ultramsg：这段欠费文案对任意 instance/token 都返回，据此识别「拿不到有效信号」
ULTRAMSG_BLANKET_MARK = "non-payment"
# 4xx 判 invalid 需要正文里出现这些明确的凭据失效特征；裸 401 / 403 HTML 不算
_CREDENTIAL_REJECT_MARKS = (
    "unauthorized", "invalid token", "invalid_token", "invalid login",
    "authentication failed", "authentication error", "access token",
)


# ── 小工具 ──────────────────────────────────────────────

def json_any(response):
    """解析 JSON，**不限 dict**。

    backend.plugin_sdk 的 ``safe_json`` 只认 dict，而 Engagelab 的模板列表顶层就是个 JSON 数组，
    所以这里自带一个；解析不出来返回 None。
    """
    try:
        return response.json()
    except Exception:
        return None


def _short(value, limit: int = 160) -> str:
    """压成一行并截断，用于把上游错误说明带进提示（不含密钥）。"""
    text = str(value or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


# 输出净化：Engagelab 的 Basic 令牌 = base64(app_key:app_secret)，框架的
# ``redact.secrets_of`` 只认识字段原文，base64 令牌会原样穿过 body_snippet / detail。
# 上游把 Authorization 回显进错误正文时，这里必须自己把令牌与标识/密钥都盖掉。
_MIN_SECRET_LEN = 6


def _secrets(data: dict) -> tuple[str, ...]:
    """本凭据可能出现在上游响应里的秘密材料。"""
    key = str((data or {}).get(KEY_FIELD) or "").strip()
    secret = str((data or {}).get(SECRET_FIELD) or "").strip()
    extra = str((data or {}).get(EXTRA_FIELD) or "").strip()
    values = [key, secret, extra]
    if key and secret:
        token = base64.b64encode(f"{key}:{secret}".encode()).decode()
        values.extend([token, f"Basic {token}"])
    return tuple(v for v in values if v and len(v) >= _MIN_SECRET_LEN)


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    """把秘密值替换成 ``***``；只处理 ≥6 字符的串，避免误伤短字符串。"""
    for secret in secrets:
        text = text.replace(secret, "***")
    return text


def _redact_deep(value, secrets: tuple[str, ...]):
    """递归净化结果（补丁覆盖 output / error 以及可能回显原文的字段）。"""
    if isinstance(value, str):
        return _redact(value, secrets)
    if isinstance(value, dict):
        return {k: _redact_deep(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_deep(v, secrets) for v in value]
    return value


def _status_text(payload) -> str:
    """把回包里的 status 字段统一成字符串（有的家是 ``1``，有的是 ``"-1"``）。"""
    if not isinstance(payload, dict):
        return ""
    value = payload.get("status")
    return "" if value is None else str(value)


def _is_int_value(value, expected: int) -> bool:
    """业务码是否严格等于整数 ``expected``（排除 bool 与 float）。"""
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def _collect_json_strings(value) -> list[str]:
    """递归收集解析后 JSON 结构中的所有字符串值（dict / list 都下钻）。"""
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(_collect_json_strings(item))
    elif isinstance(value, list):
        for item in value:
            out.extend(_collect_json_strings(item))
    return out


# JSON 正文里**明确**指向凭据失效的证据；泛化的 unauthorized 等不算（WAF/代理也这么写）。
_EXPLICIT_JSON_AUTH_MARKS = (
    AUTH_FAILED_MARK,
    "authentication failed",
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "invalid client",
    "invalid_client",
    "invalid_grant",
    "unauthorized_client",
    "invalid token",
    "invalid_token",
    "invalid login",
    "invalid credentials",
    "invalid_credentials",
)


def _json_auth_rejected(payload) -> bool:
    """解析后的 JSON 是否带明确凭据失效证据（HTML / 纯文本正文不参与判定）。

    接受任意已解析 JSON 顶层值（对象 / 数组 / 顶层字符串）；各字符串值逐个独立匹配，
    不跨字段拼接（避免 ``{"error":"invalid","field":"token"}`` 拼出 ``invalid token``）。
    """
    if not isinstance(payload, (dict, list, str)):
        return False
    texts = [text.lower() for text in _collect_json_strings(payload)]
    return any(mark in text for text in texts for mark in _EXPLICIT_JSON_AUTH_MARKS)


def _ultramsg_reject_evidence(payload) -> bool:
    """Ultramsg 4xx 响应是否为可解析 JSON 且明确指向凭据失效。

    只按解析后的字符串值逐个独立匹配（不跨字段拼接，键名不算证据），
    覆盖顶层 JSON 数组 / 字符串与 Unicode 转义。
    """
    if not isinstance(payload, (dict, list, str)):
        return False
    texts = [text.lower() for text in _collect_json_strings(payload)]
    return any(mark in text for text in texts for mark in _CREDENTIAL_REJECT_MARKS)


def _engagelab_templates(payload) -> list | None:
    """Engagelab 200 响应里的模板列表；结构不对返回 None。"""
    if not isinstance(payload, dict):
        return None
    for key in ("items", "data", "templates"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    return None


# Ultramsg 实例状态接口预期字段（非空 dict 至少带其一）
_ULTRAMSG_STATE_FIELDS = ("status", "instance", "instanceId", "connected", "qrcode", "qrcode_url")


def _ultramsg_state_payload(payload) -> bool:
    """Ultramsg 200 响应是否具备预期的实例状态结构（非空 dict + 状态字段）。"""
    if not isinstance(payload, dict) or not payload:
        return False
    return any(
        key in payload and payload.get(key) is not None and payload.get(key) != ""
        for key in _ULTRAMSG_STATE_FIELDS
    )


def sign_timestamp() -> str:
    """签名用的时间戳（单位由 ``SIGN_TIMESTAMP_MS`` 决定）。"""
    now = time.time()
    return str(int(now * 1000) if SIGN_TIMESTAMP_MS else int(now))


def sign_headers(key: str, secret: str) -> dict:
    """laaffic / buka 共用的签名头：``Sign = MD5(标识 + 密钥 + 时间戳)``。"""
    stamp = sign_timestamp()
    return {
        "Api-Key": key,
        "Sign": hashlib.md5(f"{key}{secret}{stamp}".encode()).hexdigest(),
        "Timestamp": stamp,
        "Content-Type": "application/json",  # 缺此头会被直接拒掉，判定无从谈起
    }


def request_shape_error(text: str) -> bool:
    """``The X cannot be empty``：前置校验拦下，说明请求头没拼全，**不是**凭据问题。

    签名类接口的 ``status:"-1"`` 有两种语义——``Authentication error`` 才是凭据无效；
    缺头那个必须报 error 而不是 invalid，否则会把好凭据判成失效。
    """
    return MISSING_FIELD_MARK in (text or "").lower()


# ── Engagelab（WhatsApp）────────────────────────────────

def _verify_engagelab(api_key: str, api_secret: str) -> VerifyResult:
    if not (api_key and api_secret):
        return VerifyResult(
            status="error",
            message="Engagelab 需要 apiKey 与 apiSecret 成对提供（apiKey 填「标识」、apiSecret 填「密钥」）",
        )
    basic = base64.b64encode(f"{api_key}:{api_secret}".encode()).decode()
    with make_client() as client:
        response = client.get(
            ENGAGELAB_TEMPLATES_URL,
            headers={"Authorization": f"Basic {basic}"},
            params={"page": 1, "page_size": 1},
        )
    payload = json_any(response)
    if isinstance(payload, dict) and _is_int_value(payload.get("errcode"), ENGAGELAB_ERRCODE_APP_KEY_MISSING):
        return VerifyResult(
            status="error",
            message="Engagelab 未识别 Basic 认证头（errcode 1002），凭据是否有效无法判断",
        )
    if response.status_code == 200:
        if payload is None:
            return VerifyResult(
                status="error",
                message="Engagelab 返回非 JSON（可能是门户页或代理拦截），无法确认凭据状态",
            )
        if not isinstance(payload, dict):
            return VerifyResult(
                status="error",
                message="Engagelab 响应不是预期的 JSON 结构（HTTP 200），无法确认凭据状态",
            )
        errcode = payload.get("errcode")
        if errcode is not None and not _is_int_value(errcode, 0):
            return VerifyResult(
                status="error",
                message=f"Engagelab 返回业务错误（errcode {errcode}）："
                        f"{_short(payload.get('errmsg') or payload.get('message') or '')}",
            )
        if not _is_int_value(errcode, 0):
            return VerifyResult(
                status="error",
                message="Engagelab 响应缺少 errcode 业务码（HTTP 200），无法确认凭据状态",
            )
        templates = _engagelab_templates(payload)
        if not isinstance(templates, list):
            return VerifyResult(
                status="error",
                message="Engagelab 响应缺少模板列表，无法确认凭据状态",
            )
        return VerifyResult(
            status="valid",
            message=f"Engagelab 凭据有效（模板接口可读，返回 {len(templates)} 条）",
            account_info={"vendor": VENDOR_ENGAGELAB, "templates": len(templates)},
        )
    detail = body_snippet(response)
    if response.status_code == 401:
        return VerifyResult(
            status="invalid",
            message=f"Engagelab 凭据无效（HTTP 401 {detail}）",
            account_info={"vendor": VENDOR_ENGAGELAB},
        )
    if response.status_code == 429:
        return VerifyResult(status="error", message="Engagelab 请求过于频繁，稍后重试（与凭据无关）")
    return VerifyResult(
        status="error",
        message=f"Engagelab 返回 HTTP {response.status_code}，无法判定凭据：{detail}",
    )


# ── Infobip ─────────────────────────────────────────────

def _verify_infobip(api_key: str, vendor: str) -> VerifyResult:
    label = VENDOR_LABELS.get(vendor, "Infobip")
    if not api_key:
        return VerifyResult(status="error", message=f"{label} 需要 apiKey（填「标识」栏）")
    with make_client() as client:
        response = client.get(
            INFOBIP_LOGS_URL,
            headers={"Authorization": f"App {api_key}"},
            params={"limit": 1},
        )
    detail = body_snippet(response)
    if response.status_code == 200:
        payload = json_any(response)
        if not isinstance(payload, dict):
            return VerifyResult(
                status="error",
                message=f"{label} 返回非 JSON（可能是门户页或代理拦截），无法确认凭据状态",
            )
        rows = payload.get("results")
        if not isinstance(rows, list):
            return VerifyResult(
                status="error",
                message=f"{label} 响应缺少 results 列表，无法确认凭据状态",
            )
        tail = f"短信日志接口可读，{len(rows)} 条记录"
        return VerifyResult(
            status="valid",
            message=f"{label} 凭据有效（{tail}）",
            account_info={"vendor": vendor},
        )
    if response.status_code == 401:
        return VerifyResult(
            status="invalid",
            message=f"{label} 凭据无效（HTTP 401 {detail}）",
            account_info={"vendor": vendor},
        )
    if response.status_code == 403 and INFOBIP_UNAUTHORIZED_MARK in detail.lower():
        # 该入口对这个 key 没有访问权限（对照：凭据无效是 401 "Invalid login details"）。
        # 403 只能说明 key 被服务端「识别」，不能说明它「能用」——如实报 error，不判有效。
        return VerifyResult(
            status="error",
            message=f"{label} 当前入口无此 Key 的访问权限（HTTP 403 {detail}），凭据真伪未经证实；"
                    f"该 key 与另一把不是同一登记，须在它自己的实例域名下校验",
            account_info={"vendor": vendor},
        )
    if response.status_code == 429:
        return VerifyResult(status="error", message=f"{label} 请求过于频繁，稍后重试（与凭据无关）")
    return VerifyResult(
        status="error",
        message=f"{label} 返回 HTTP {response.status_code}，无法判定凭据：{detail}",
    )


# ── CM / cmtelecom ──────────────────────────────────────

def _cm_window() -> dict:
    """交易查询的时间窗（近 7 天，RFC3339 UTC）。"""
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=7)
    return {
        "startdate": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "enddate": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _verify_cm(product_token: str) -> VerifyResult:
    label = VENDOR_LABELS[VENDOR_CM]
    if not product_token:
        return VerifyResult(status="error", message=f"{label} 需要 productToken（填「标识」栏）")
    with make_client() as client:
        response = client.get(
            CM_TRANSACTIONS_URL,
            headers={"X-CM-PRODUCTTOKEN": product_token},
            params=_cm_window(),
        )
    payload = json_any(response)
    detail = body_snippet(response)
    status = response.status_code
    if 500 <= status <= 599:
        return VerifyResult(
            status="error",
            message=f"{label} 服务端故障 (HTTP {status})，无法判定凭据",
        )
    is_2xx = 200 <= status < 300
    if is_2xx and _status_text(payload) == "1":
        message = payload.get("message") if isinstance(payload, dict) else ""
        return VerifyResult(
            status="valid",
            message=f"{label} 凭据有效（交易接口可读：{message or 'HTTP 200'}）",
            account_info={"vendor": VENDOR_CM},
        )
    if (is_2xx or status == 401) and _status_text(payload) == "9":
        return VerifyResult(
            status="invalid",
            message=f"{label} 凭据无效（HTTP {status} {detail}）",
            account_info={"vendor": VENDOR_CM},
        )
    return VerifyResult(
        status="error",
        message=f"{label} 返回 HTTP {status}，无法判定凭据：{detail}",
    )


# ── laaffic ─────────────────────────────────────────────

def _verify_laaffic(api_key: str, api_secret: str) -> VerifyResult:
    label = VENDOR_LABELS[VENDOR_LAAFFIC]
    if not (api_key and api_secret):
        return VerifyResult(status="error", message=f"{label} 需要 apiKey 与 secretKey 成对提供")
    with make_client() as client:
        response = client.get(LAAFFIC_BALANCE_URL, headers=sign_headers(api_key, api_secret))
    payload = json_any(response)
    detail = body_snippet(response)
    status = response.status_code
    reason = str(payload.get("reason") or "") if isinstance(payload, dict) else ""
    # 先判 HTTP 状态：5xx 是服务端故障，正文里的 status / reason 不能改变结论。
    if 500 <= status <= 599:
        return VerifyResult(
            status="error",
            message=f"{label} 服务端故障 (HTTP {status})，无法判定凭据",
        )
    if 200 <= status < 300:
        # 2xx 必须是 JSON 对象；HTML / 非 JSON 不得按裸正文关键词判 valid/invalid。
        if not isinstance(payload, dict):
            return VerifyResult(
                status="error",
                message=f"{label} 返回非 JSON（可能是门户页或代理拦截），无法确认凭据状态",
            )
        if _status_text(payload) == LAAFFIC_IP_RESTRICTED_STATUS:
            return VerifyResult(
                status="valid",
                message=f"{label} 凭据有效（鉴权已通过，随后被源 IP 白名单拦下：{reason or 'Restricted IP access'}）"
                        f"，须从白名单内的源 IP 使用",
                account_info={"vendor": VENDOR_LAAFFIC},
            )
        if request_shape_error(reason):
            return VerifyResult(
                status="error",
                message=f"{label} 请求头未拼全（{reason}），与凭据无关，属插件实现问题",
            )
        if _json_auth_rejected(payload):
            return VerifyResult(
                status="invalid",
                message=f"{label} 凭据无效（{reason or detail}）",
                account_info={"vendor": VENDOR_LAAFFIC},
            )
        if _status_text(payload) in ("0", "1"):
            balance = payload.get("balance")
            return VerifyResult(
                status="valid",
                message=f"{label} 凭据有效（余额接口可读{'' if balance is None else f'：{balance}'}）",
                account_info={"vendor": VENDOR_LAAFFIC, "balance": balance},
            )
        return VerifyResult(
            status="error",
            message=f"{label} 返回 HTTP {status}，无法判定凭据：{detail}",
        )
    if status in (401, 403):
        # 401/403 只有 JSON 正文给出明确凭据失效证据才判 invalid；HTML 一律 error。
        if _json_auth_rejected(payload):
            return VerifyResult(
                status="invalid",
                message=f"{label} 凭据无效（{reason or detail}）",
                account_info={"vendor": VENDOR_LAAFFIC},
            )
        return VerifyResult(
            status="error",
            message=f"{label} 无法确认凭证状态 (HTTP {status})：响应未明确指向凭据无效，"
                    f"可能来自 WAF / 代理或上游异常：{detail}",
        )
    return VerifyResult(
        status="error",
        message=f"{label} 返回 HTTP {status}，无法判定凭据：{detail}",
    )


# ── nxcloud ─────────────────────────────────────────────

def _verify_nxcloud(app_key: str, secret_key: str) -> VerifyResult:
    label = VENDOR_LABELS[VENDOR_NXCLOUD]
    if not (app_key and secret_key):
        return VerifyResult(status="error", message=f"{label} 需要 appKey 与 secretKey 成对提供")
    with make_client() as client:
        response = client.post(NXCLOUD_BALANCE_URL, data={"appkey": app_key, "secretkey": secret_key})
    payload = json_any(response)
    detail = body_snippet(response)
    if not (200 <= response.status_code < 300):
        return VerifyResult(
            status="error",
            message=f"{label} 返回 HTTP {response.status_code}，无法判定凭据：{detail}",
        )
    if isinstance(payload, dict) and str(payload.get("code")) == "0":
        # 关键：乱写凭据同样回 code 0，判别力在 balance/currency 是否为 null
        balance = payload.get("balance")
        currency = str(payload.get("currency") or "").strip()
        if balance is None and not currency:
            return VerifyResult(
                status="invalid",
                message=f"{label} 凭据无效（返回 code 0 但 balance/currency 均为空——该家对无效凭据也回 code 0）",
                account_info={"vendor": VENDOR_NXCLOUD},
            )
        return VerifyResult(
            status="valid",
            message=f"{label} 凭据有效（余额 {balance} {currency}）",
            account_info={"vendor": VENDOR_NXCLOUD, "balance": balance, "currency": currency or None},
        )
    return VerifyResult(
        status="error",
        message=f"{label} 返回 HTTP {response.status_code}，无法判定凭据：{detail}",
    )


# ── buka / itniotech ────────────────────────────────────

def _verify_buka(api_key: str, api_secret: str) -> VerifyResult:
    label = VENDOR_LABELS[VENDOR_BUKA]
    if not (api_key and api_secret):
        return VerifyResult(status="error", message=f"{label} 需要 apiKey 与 apiSecret 成对提供")
    with make_client() as client:
        response = client.get(BUKA_BALANCE_URL, headers=sign_headers(api_key, api_secret))
    payload = json_any(response)
    detail = body_snippet(response)
    status = response.status_code
    if 500 <= status <= 599:
        return VerifyResult(
            status="error",
            message=f"{label} 服务端故障 (HTTP {status})，无法判定凭据",
        )
    if 200 <= status < 300:
        # 200 必须是 JSON 对象；HTML / 纯文本即使带 "Authentication error" 也判 error。
        if not isinstance(payload, dict):
            return VerifyResult(
                status="error",
                message=f"{label} 返回非 JSON（可能是门户页或代理拦截），无法确认凭据状态",
            )
        reason = str(payload.get("reason") or "")
        if _status_text(payload) == "0":
            balance = payload.get("balance")
            return VerifyResult(
                status="valid",
                message=f"{label} 凭据有效（余额 {balance}）",
                account_info={"vendor": VENDOR_BUKA, "balance": balance},
            )
        # status "-1" 有两种语义，必须看 reason：缺头 = 请求没拼全（error），不是凭据失效
        if request_shape_error(reason):
            return VerifyResult(
                status="error",
                message=f"{label} 请求头未拼全（{reason}），与凭据无关，属插件实现问题",
            )
        if _json_auth_rejected(payload):
            return VerifyResult(
                status="invalid",
                message=f"{label} 凭据无效（{reason or detail}）",
                account_info={"vendor": VENDOR_BUKA},
            )
        return VerifyResult(
            status="error",
            message=f"{label} 返回 HTTP {status}，无法判定凭据：{detail}",
        )
    if status in (401, 403):
        if _json_auth_rejected(payload):
            reason = str(payload.get("reason") or "") if isinstance(payload, dict) else ""
            return VerifyResult(
                status="invalid",
                message=f"{label} 凭据无效（{reason or detail}）",
                account_info={"vendor": VENDOR_BUKA},
            )
        return VerifyResult(
            status="error",
            message=f"{label} 无法确认凭证状态 (HTTP {status})：响应未明确指向凭据无效，"
                    f"可能来自 WAF / 代理或上游异常：{detail}",
        )
    return VerifyResult(
        status="error",
        message=f"{label} 返回 HTTP {status}，无法判定凭据：{detail}",
    )


# ── Ultramsg ────────────────────────────────────────────

def _ultramsg_instance(raw: str) -> str:
    """Ultramsg 的实例号在 URL 里写作 ``instance12345``；只填数字时补上前缀。"""
    value = raw.strip()
    return f"instance{value}" if value.isdigit() else value


def _verify_ultramsg(instance: str, token: str) -> VerifyResult:
    if not (instance and token):
        return VerifyResult(
            status="error",
            message="Ultramsg 需要 instanceId（填「标识」）与 token（填「密钥」）",
        )
    with make_client() as client:
        response = client.get(
            ULTRAMSG_STATUS_URL.format(instance=_ultramsg_instance(instance)),
            params={"token": token},
        )
    detail = body_snippet(response)
    payload = json_any(response)
    if response.status_code >= 500:
        return VerifyResult(
            status="error",
            message=f"Ultramsg 服务端错误（HTTP {response.status_code}），无法判定凭据",
        )
    if response.status_code == 200:
        if payload is None or not isinstance(payload, dict) or not payload:
            return VerifyResult(
                status="error",
                message="Ultramsg 返回非 JSON 或非预期 JSON 结构（可能是门户页或代理拦截），无法确认凭据状态",
            )
        if not _ultramsg_state_payload(payload):
            if ULTRAMSG_BLANKET_MARK in detail.lower():
                return VerifyResult(
                    status="error",
                    message="Ultramsg 无法确认凭据状态：该域名对任意实例 / 口令都返回同一段欠费文案，"
                            "无法区分凭据真伪。",
                )
            return VerifyResult(
                status="error",
                message="Ultramsg 响应缺少预期的实例状态字段（status / instance 等），无法确认凭据状态",
            )
        return VerifyResult(status="valid", message="Ultramsg 凭据有效（实例状态接口可读）")
    if 400 <= response.status_code < 500:
        reject_evidence = _ultramsg_reject_evidence(payload)
        if reject_evidence:
            return VerifyResult(
                status="invalid",
                message=f"Ultramsg 凭据无效（HTTP {response.status_code} {detail}）",
            )
        if response.status_code in (401, 403):
            return VerifyResult(
                status="error",
                message=f"Ultramsg 请求被拒绝（HTTP {response.status_code}），响应无明确"
                        f"凭据失效证据（可能是 WAF / 代理拦截），无法判定",
            )
    # 该域名对任意路径/实例/口令都回同一段「实例因欠费停止」文案，区分不出真伪
    return VerifyResult(
        status="unknown",
        message=f"Ultramsg 未作判定：该域名对任意实例 / 口令都返回同一段文案"
                f"（HTTP {response.status_code}），无法区分凭据真伪。",
    )


# ── 可选只读操作：查看账户 / 余额 ───────────────────────
#
# 与 verify 复用同一批只读端点，只是把结果整理成用户可读的「账户信息」。
# 不发送短信、不产生费用；没有只读接口的服务商不在 actions() 里出现。

ACCOUNT_ACTION_ID = "account_info"


def _balance_text(balance, currency: str = "") -> str:
    """余额展示：空值统一显示 ``-``，避免把 ``None`` 原样糊到界面上。"""
    value = "-" if balance is None or str(balance).strip() == "" else str(balance)
    return f"{value} {currency}".strip()


def _account_engagelab(api_key: str, api_secret: str) -> dict:
    label = VENDOR_LABELS[VENDOR_ENGAGELAB]
    if not (api_key and api_secret):
        return {"ok": False, "error": f"{label} 需要 apiKey 与 apiSecret 成对提供"}
    basic = base64.b64encode(f"{api_key}:{api_secret}".encode()).decode()
    with make_client() as client:
        response = client.get(
            ENGAGELAB_TEMPLATES_URL,
            headers={"Authorization": f"Basic {basic}"},
            params={"page": 1, "page_size": 1},
        )
    payload = json_any(response)
    if isinstance(payload, dict) and _is_int_value(payload.get("errcode"), ENGAGELAB_ERRCODE_APP_KEY_MISSING):
        return {"ok": False, "error": f"{label} 未识别 Basic 认证头（errcode 1002），无法读取账户信息"}
    if response.status_code == 200:
        if payload is None:
            return {"ok": False, "error": f"{label} 返回非 JSON（可能是门户页或代理拦截），无法读取账户信息"}
        if not isinstance(payload, dict):
            return {"ok": False, "error": f"{label} 响应不是预期的 JSON 结构（HTTP 200），无法读取账户信息"}
        errcode = payload.get("errcode")
        if errcode is not None and not _is_int_value(errcode, 0):
            return {
                "ok": False,
                "error": f"{label} 返回业务错误（errcode {errcode}）："
                         f"{_short(payload.get('errmsg') or payload.get('message') or '')}",
            }
        if not _is_int_value(errcode, 0):
            return {"ok": False, "error": f"{label} 响应缺少 errcode 业务码（HTTP 200），无法读取账户信息"}
        templates = _engagelab_templates(payload)
        if templates is None:
            return {"ok": False, "error": f"{label} 响应缺少模板列表（HTTP 200），无法读取账户信息"}
        return {
            "ok": True,
            "output": f"厂商：{label}\n模板接口可读，共 {len(templates)} 条模板"
                      f"\n（该厂商无余额接口，模板数仅表示鉴权通过）",
        }
    detail = body_snippet(response)
    if response.status_code == 401:
        return {"ok": False, "error": f"{label} 凭据无效（HTTP 401 {detail}）"}
    if response.status_code == 429:
        return {"ok": False, "error": f"{label} 请求过于频繁，稍后重试（与凭据无关）"}
    return {"ok": False, "error": f"{label} 查询失败（HTTP {response.status_code}）：{detail}"}


def _account_infobip(api_key: str, vendor: str) -> dict:
    label = VENDOR_LABELS.get(vendor, "Infobip")
    if not api_key:
        return {"ok": False, "error": f"{label} 需要 apiKey（填「标识」栏）"}
    with make_client() as client:
        response = client.get(
            INFOBIP_LOGS_URL,
            headers={"Authorization": f"App {api_key}"},
            params={"limit": 1},
        )
    detail = body_snippet(response)
    if response.status_code == 200:
        payload = json_any(response)
        rows = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return {"ok": False, "error": f"{label} 响应不是预期的 JSON 结构（HTTP 200），无法读取账户信息"}
        count = len(rows)
        return {
            "ok": True,
            "output": f"厂商：{label}\n短信日志接口可读（最近 {count} 条）"
                      f"\n（该厂商无余额接口，日志可读仅表示鉴权通过）",
        }
    if response.status_code == 401:
        return {"ok": False, "error": f"{label} 凭据无效（HTTP 401 {detail}）"}
    if response.status_code == 403 and INFOBIP_UNAUTHORIZED_MARK in detail.lower():
        return {
            "ok": False,
            "error": f"{label} 当前入口无此 Key 的访问权限（HTTP 403 {detail}），无法读取账户信息",
        }
    if response.status_code == 429:
        return {"ok": False, "error": f"{label} 请求过于频繁，稍后重试（与凭据无关）"}
    return {"ok": False, "error": f"{label} 查询失败（HTTP {response.status_code}）：{detail}"}


def _account_cm(product_token: str) -> dict:
    label = VENDOR_LABELS[VENDOR_CM]
    if not product_token:
        return {"ok": False, "error": f"{label} 需要 productToken（填「标识」栏）"}
    with make_client() as client:
        response = client.get(
            CM_TRANSACTIONS_URL,
            headers={"X-CM-PRODUCTTOKEN": product_token},
            params=_cm_window(),
        )
    payload = json_any(response)
    detail = body_snippet(response)
    status = response.status_code
    if 500 <= status <= 599:
        return {"ok": False, "error": f"{label} 服务端故障 (HTTP {status})，无法读取账户信息"}
    is_2xx = 200 <= status < 300
    if is_2xx and _status_text(payload) == "1":
        message = payload.get("message") if isinstance(payload, dict) else ""
        rows = first_list(payload, "transactions", "data") if isinstance(payload, dict) else []
        lines = [
            f"厂商：{label}",
            f"交易接口可读：{message or 'HTTP 200'}",
            f"近 7 天交易记录：{len(rows)} 条",
            "（该厂商无余额接口，交易可读仅表示鉴权通过）",
        ]
        return {"ok": True, "output": "\n".join(lines)}
    if (is_2xx or status == 401) and _status_text(payload) == "9":
        return {"ok": False, "error": f"{label} 凭据无效（HTTP {status} {detail}）"}
    return {"ok": False, "error": f"{label} 查询失败（HTTP {status}）：{detail}"}


def _account_laaffic(api_key: str, api_secret: str) -> dict:
    label = VENDOR_LABELS[VENDOR_LAAFFIC]
    if not (api_key and api_secret):
        return {"ok": False, "error": f"{label} 需要 apiKey 与 secretKey 成对提供"}
    with make_client() as client:
        response = client.get(LAAFFIC_BALANCE_URL, headers=sign_headers(api_key, api_secret))
    payload = json_any(response)
    detail = body_snippet(response)
    status = response.status_code
    reason = str(payload.get("reason") or "") if isinstance(payload, dict) else ""
    if 500 <= status <= 599:
        return {"ok": False, "error": f"{label} 服务端错误 (HTTP {status})，无法查询账户信息"}
    if 200 <= status < 300:
        if not isinstance(payload, dict):
            return {"ok": False, "error": f"{label} 返回非 JSON（可能是门户页或代理拦截），无法读取账户信息"}
        if _status_text(payload) == LAAFFIC_IP_RESTRICTED_STATUS:
            return {
                "ok": False,
                "error": f"{label} 鉴权已通过，但源 IP 不在白名单（{reason or 'Restricted IP access'}），"
                         f"无法读取余额；请从白名单内的源 IP 使用",
            }
        if request_shape_error(reason):
            return {"ok": False, "error": f"{label} 请求头未拼全（{reason}），与凭据无关"}
        if _json_auth_rejected(payload):
            return {"ok": False, "error": f"{label} 凭据无效（{reason or detail}）"}
        if _status_text(payload) in ("0", "1"):
            balance = payload.get("balance")
            return {
                "ok": True,
                "output": f"厂商：{label}\n余额：{_balance_text(balance)}",
            }
        return {"ok": False, "error": f"{label} 查询失败（HTTP {status}）：{detail}"}
    if status in (401, 403):
        if _json_auth_rejected(payload):
            return {"ok": False, "error": f"{label} 凭据无效（{reason or detail}）"}
        return {
            "ok": False,
            "error": f"{label} 请求被拒绝（HTTP {status}），响应无明确凭据失效证据"
                     f"（可能是 WAF / 代理拦截），无法判定",
        }
    return {"ok": False, "error": f"{label} 查询失败（HTTP {status}）：{detail}"}


def _account_nxcloud(app_key: str, secret_key: str) -> dict:
    label = VENDOR_LABELS[VENDOR_NXCLOUD]
    if not (app_key and secret_key):
        return {"ok": False, "error": f"{label} 需要 appKey 与 secretKey 成对提供"}
    with make_client() as client:
        response = client.post(NXCLOUD_BALANCE_URL, data={"appkey": app_key, "secretkey": secret_key})
    payload = json_any(response)
    detail = body_snippet(response)
    if not (200 <= response.status_code < 300):
        return {"ok": False, "error": f"{label} 查询失败（HTTP {response.status_code}）：{detail}"}
    if isinstance(payload, dict) and str(payload.get("code")) == "0":
        balance = payload.get("balance")
        currency = str(payload.get("currency") or "").strip()
        if balance is None and not currency:
            # 该家对无效凭据同样回 code 0，只能靠字段是否为空区分
            return {"ok": False, "error": f"{label} 凭据无效（返回 code 0 但 balance/currency 均为空）"}
        return {
            "ok": True,
            "output": f"厂商：{label}\n余额：{_balance_text(balance, currency)}",
        }
    return {"ok": False, "error": f"{label} 查询失败（HTTP {response.status_code}）：{detail}"}


def _account_buka(api_key: str, api_secret: str) -> dict:
    label = VENDOR_LABELS[VENDOR_BUKA]
    if not (api_key and api_secret):
        return {"ok": False, "error": f"{label} 需要 apiKey 与 apiSecret 成对提供"}
    with make_client() as client:
        response = client.get(BUKA_BALANCE_URL, headers=sign_headers(api_key, api_secret))
    payload = json_any(response)
    detail = body_snippet(response)
    status = response.status_code
    if 500 <= status <= 599:
        return {"ok": False, "error": f"{label} 服务端故障 (HTTP {status})，无法查询账户信息"}
    if 200 <= status < 300:
        if not isinstance(payload, dict):
            return {"ok": False, "error": f"{label} 返回非 JSON（可能是门户页或代理拦截），无法读取账户信息"}
        reason = str(payload.get("reason") or "")
        if _status_text(payload) == "0":
            balance = payload.get("balance")
            return {
                "ok": True,
                "output": f"厂商：{label}\n余额：{_balance_text(balance)}",
            }
        if request_shape_error(reason):
            return {"ok": False, "error": f"{label} 请求头未拼全（{reason}），与凭据无关"}
        if _json_auth_rejected(payload):
            return {"ok": False, "error": f"{label} 凭据无效（{reason or detail}）"}
        return {"ok": False, "error": f"{label} 查询失败（HTTP {status}）：{detail}"}
    if status in (401, 403):
        if _json_auth_rejected(payload):
            reason = str(payload.get("reason") or "") if isinstance(payload, dict) else ""
            return {"ok": False, "error": f"{label} 凭据无效（{reason or detail}）"}
        return {
            "ok": False,
            "error": f"{label} 请求被拒绝（HTTP {status}），响应无明确凭据失效证据"
                     f"（可能是 WAF / 代理拦截），无法判定",
        }
    return {"ok": False, "error": f"{label} 查询失败（HTTP {status}）：{detail}"}


def _account_ultramsg(instance: str, token: str) -> dict:
    label = VENDOR_LABELS[VENDOR_ULTRAMSG]
    if not (instance and token):
        return {"ok": False, "error": f"{label} 需要 instanceId（填「标识」）与 token（填「密钥」）"}
    with make_client() as client:
        response = client.get(
            ULTRAMSG_STATUS_URL.format(instance=_ultramsg_instance(instance)),
            params={"token": token},
        )
    # 上游报错可能回显请求 URL（token 在 query 里），只取状态码与固定文案，不透传正文
    detail = body_snippet(response)
    payload = json_any(response)
    if response.status_code >= 500:
        return {"ok": False, "error": f"{label} 服务端错误（HTTP {response.status_code}），无法查询"}
    if response.status_code == 200:
        if payload is None or not isinstance(payload, dict) or not payload:
            return {"ok": False, "error": f"{label} 返回非 JSON 或非预期 JSON 结构（可能是门户页或代理拦截），无法读取账户信息"}
        if not _ultramsg_state_payload(payload):
            if ULTRAMSG_BLANKET_MARK in detail.lower():
                return {
                    "ok": False,
                    "error": f"{label} 无法确认实例状态：该域名对任意实例 / 口令都返回同一段文案"
                             f"（HTTP {response.status_code}），区分不出真伪",
                }
            return {
                "ok": False,
                "error": f"{label} 响应缺少预期的实例状态字段（status / instance 等），无法读取账户信息",
            }
        return {"ok": True, "output": f"厂商：{label}\n实例状态接口可读（HTTP 200）"}
    if 400 <= response.status_code < 500:
        reject_evidence = _ultramsg_reject_evidence(payload)
        if reject_evidence:
            return {"ok": False, "error": f"{label} 凭据无效（HTTP {response.status_code}）"}
        if response.status_code in (401, 403):
            return {
                "ok": False,
                "error": f"{label} 请求被拒绝（HTTP {response.status_code}），响应无明确"
                         f"凭据失效证据（可能是 WAF / 代理拦截），无法判定",
            }
    return {
        "ok": False,
        "error": f"{label} 无法确认实例状态：该域名对任意实例 / 口令都返回同一段文案"
                 f"（HTTP {response.status_code}），区分不出真伪",
    }


def actions(data) -> list[dict]:
    """声明可用操作：仅对「有只读账户 / 状态接口」的服务商提供。

    只读本地判断（不联网），vendor 未指定或不在支持列表时返回空列表。
    """
    vendor = str((data or {}).get(VENDOR_FIELD) or "").strip()
    if vendor not in NETWORK_VENDORS:
        return []
    return [{
        "id": ACCOUNT_ACTION_ID,
        "name": "查看账户 / 余额",
        "kind": "form",
        "group": "查询",
        "order": 10,
        "submit": "查询",
        "description": "只读查询账户余额或接口状态（不发送短信、不产生费用）",
        "fields": [],
    }]


def _run_action_impl(action_id: str, params: dict, data: dict) -> dict:
    """执行只读账户查询；未知操作、缺字段与上游错误都转成人话。"""
    if action_id != ACCOUNT_ACTION_ID:
        return {"ok": False, "error": "未知操作"}
    data = data or {}
    vendor = str(data.get(VENDOR_FIELD) or "").strip()
    key = str(data.get(KEY_FIELD) or "").strip()
    secret = str(data.get(SECRET_FIELD) or "").strip()
    try:
        if vendor == VENDOR_ENGAGELAB:
            return _account_engagelab(key, secret)
        if vendor in (VENDOR_INFOBIP_IN, VENDOR_INFOBIP_HK):
            return _account_infobip(key, vendor)
        if vendor == VENDOR_CM:
            return _account_cm(key)
        if vendor == VENDOR_LAAFFIC:
            return _account_laaffic(key, secret)
        if vendor == VENDOR_NXCLOUD:
            return _account_nxcloud(key, secret)
        if vendor == VENDOR_BUKA:
            return _account_buka(key, secret)
        if vendor == VENDOR_ULTRAMSG:
            return _account_ultramsg(key, secret)
        return {"ok": False, "error": "该服务商没有可用的只读账户 / 余额接口"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底，异常只暴露类型名
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读账户查询；出口统一净化，不回显标识 / 密钥 / Basic 令牌。"""
    data = data or {}
    result = _run_action_impl(action_id, params or {}, data)
    secrets = _secrets(data)
    return _redact_deep(result, secrets) if secrets else result


# ── 未指定 / 历史遗留的服务商：如实报「未验证」──────────

def _unverifiable(vendor: str) -> VerifyResult:
    label = VENDOR_LABELS.get(vendor)
    if not label:
        return VerifyResult(
            status="unknown",
            message="未指定服务商，未做联网校验。",
        )
    return VerifyResult(
        status="unknown",
        message=f"{label}：没有可用的只读校验接口，未做联网校验。",
        account_info={"vendor": vendor},
    )


# ── 插件接口 ────────────────────────────────────────────

def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]
    vendor = str(data.get(VENDOR_FIELD) or "").strip()
    key = str(data.get(KEY_FIELD) or "").strip()
    secret = str(data.get(SECRET_FIELD) or "").strip()
    extra = str(data.get(EXTRA_FIELD) or "").strip()
    errors: list[str] = []
    if not vendor:
        errors.append("未选择服务商")
    label = VENDOR_LABELS.get(vendor, vendor)
    if vendor in PAIRED_VENDORS:
        if not (key and secret):
            errors.append(f"{label} 需要「标识」「密钥」成对填写")
    elif vendor in NETWORK_VENDORS:
        if not key:
            errors.append(f"{label} 需要填「标识」栏")
    elif not (key or secret or extra):
        errors.append("「标识」「密钥」「附加参数」至少要填一项")
    if extra:
        pieces = extra.replace("\n", ";").split(";")
        if any(piece.strip() and "=" not in piece for piece in pieces):
            errors.append("附加参数每段都应写成 name=value（用 ; 或换行分隔）")
    return errors


def _verify_impl(data) -> VerifyResult:
    data = data or {}
    vendor = str(data.get(VENDOR_FIELD) or "").strip()
    key = str(data.get(KEY_FIELD) or "").strip()
    secret = str(data.get(SECRET_FIELD) or "").strip()
    extra = str(data.get(EXTRA_FIELD) or "").strip()

    if not (key or secret or extra):
        return VerifyResult(status="invalid", message="缺少必填字段：标识 / 密钥")

    log(f"校验短信服务商 {VENDOR_LABELS.get(vendor, vendor or '(未指定)')}（只读探针，不发短信）")
    if vendor == VENDOR_ENGAGELAB:
        return _verify_engagelab(key, secret)
    if vendor in (VENDOR_INFOBIP_IN, VENDOR_INFOBIP_HK):
        return _verify_infobip(key, vendor)
    if vendor == VENDOR_CM:
        return _verify_cm(key)
    if vendor == VENDOR_LAAFFIC:
        return _verify_laaffic(key, secret)
    if vendor == VENDOR_NXCLOUD:
        return _verify_nxcloud(key, secret)
    if vendor == VENDOR_BUKA:
        return _verify_buka(key, secret)
    if vendor == VENDOR_ULTRAMSG:
        return _verify_ultramsg(key, secret)
    return _unverifiable(vendor)


@guarded
def verify(data) -> VerifyResult:
    """验证凭据；出口统一净化，任何路径都不回显标识 / 密钥 / Basic 令牌。"""
    data = data or {}
    result = _verify_impl(data)
    secrets = _secrets(data)
    if secrets:
        result.message = _redact(result.message, secrets)
        result.account_info = _redact_deep(result.account_info, secrets)
    return result


def get_display_summary(data) -> str:
    """列表展示用服务商名；标识与密钥绝不回显。"""
    vendor = str((data or {}).get(VENDOR_FIELD) or "").strip()
    label = VENDOR_LABELS.get(vendor)
    return f"{NAME} | {label}" if label else f"{NAME} | 未指定"
