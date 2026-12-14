"""Binance API 凭证验证插件（plugins/exchange/ 类别下的独立子插件）。

Binance：GET /api/v3/account，HMAC-SHA256 查询串签名鉴权。
签名算法与判定逻辑随插件自带，不依赖类别共享模块。

参考文档：https://developers.binance.com/legacy-docs/binance-spot-api-docs/rest-api/account-endpoints
参考文档：https://developers.binance.com/legacy-docs/binance-spot-api-docs/rest-api/request-security
"""
import hashlib
import hmac
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlencode

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, make_client, safe_json

SERVICE_NAME = "Binance"


def _mask(value: str) -> str:
    """仅展示密钥前缀，避免在列表/日志中回显完整凭据。"""
    value = (value or "").strip()
    if len(value) <= 8:
        return "***" if value else ""
    return f"{value[:4]}***{value[-4:]}"


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def _rejected(code: int, detail: str) -> VerifyResult:
    """密钥被拒绝：可能是无效 Key，也可能是 IP 未白名单 / 权限不足 / 未启用现货。

    这几种情况在服务端无法区分，按「有效但受限」处理，避免把可用密钥误判为无效。
    """
    message = f"密钥被拒绝：可能无效、未启用现货或 IP 未白名单 (code {code})"
    if detail:
        message = f"{message}: {detail}"
    return VerifyResult(status="restricted", message=message)


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]
    errors: list[str] = []
    if not (data.get("api_key") or "").strip():
        errors.append("API Key 不能为空")
    if not (data.get("secret_key") or "").strip():
        errors.append("Secret Key 不能为空")
    return errors


def _binance_server_time() -> Optional[int]:
    """取 Binance 服务器时间（毫秒），避免本机时钟偏差触发 -1021；失败返回 None。"""
    try:
        with make_client() as client:
            resp = client.get("https://api.binance.com/api/v3/time")
        if not (200 <= resp.status_code < 300):
            # 非 2xx 的 serverTime 不可信，宁可回退本机时间
            return None
        payload = safe_json(resp)
        if isinstance(payload, dict) and isinstance(payload.get("serverTime"), int):
            return payload["serverTime"]
    except Exception:  # noqa: BLE001 - 拿不到就回退本机时间
        return None
    return None


@guarded
def verify(data) -> VerifyResult:
    """Binance：GET /api/v3/account，HMAC-SHA256 查询串签名鉴权。"""
    api_key = (data.get("api_key") or "").strip()
    secret_key = (data.get("secret_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")
    if not secret_key:
        return VerifyResult(status="invalid", message="缺少 Secret Key")

    path = "/api/v3/account"
    # 参与签名的查询串必须与实际请求顺序一致；优先用服务器时间规避时钟偏差(-1021)
    timestamp = _binance_server_time() or int(datetime.now(timezone.utc).timestamp() * 1000)
    query_string = f"timestamp={timestamp}&recvWindow=5000"
    signature = hmac.new(
        secret_key.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    url = f"https://api.binance.com{path}?{query_string}&signature={signature}"

    with make_client() as client:
        resp = client.get(url, headers={"X-MBX-APIKEY": api_key})

    status = resp.status_code
    # 成功时顶层可能是对象；用 resp.json() 而非 safe_json，才能同时接受 list。
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 - HTML / 空正文都按「非预期响应」处理
        payload = None
    code = payload.get("code") if isinstance(payload, dict) else None

    # 判定以 HTTP 状态优先：非 2xx 绝不判 valid（即使响应体看起来像成功）。
    if 200 <= status < 300:
        # /api/v3/account 成功响应恒为对象，且带账户字段（balances / accountType / canTrade …）；
        # 200 的 {"errors":[…]} / {"message":…} / 任意数组都不是预期形状，不能判有效。
        expected = isinstance(payload, dict) and code is None and any(
            key in payload for key in ("balances", "accountType", "canTrade", "makerCommission")
        )
        if expected:
            info: dict[str, Any] = {}
            # 仅取非敏感账户能力字段
            for key in ("accountType", "canTrade", "canWithdraw", "canDeposit"):
                if payload.get(key) not in (None, ""):
                    info[key] = payload[key]
            return VerifyResult(status="valid", message="凭证有效", account_info=info or None)
        # 2xx 但形状不对或带业务错误码：不判 valid，按错误语义往下走。
        if code in (-2015, -1022, -1102):
            detail = payload.get("msg") if isinstance(payload, dict) else ""
            return _rejected(code, detail)
        if code is not None:
            detail = payload.get("msg") if isinstance(payload, dict) else ""
            return VerifyResult(
                status="error",
                message=f"无法确认凭证状态 (code {code})" + (f": {detail}" if detail else ""),
            )
        return VerifyResult(
            status="error",
            message=f"响应不是预期的 JSON 结构（HTTP {status}），无法确认凭证状态",
        )

    # 非 2xx：先按业务码定性，再看 HTTP 状态；401 只有在「无业务码」时才判无效。
    # 密钥无效 / 未启用现货 / 权限不足 / IP 未白名单（-2015 三者皆可能，附服务端原因）
    if code in (-2015, -1022, -1102):
        detail = payload.get("msg") if isinstance(payload, dict) else ""
        return _rejected(code, detail)
    if code is not None:
        # 其它业务码（如 -1003 限频、500 内部错误）与凭证有效性无关，不能判无效。
        detail = payload.get("msg") if isinstance(payload, dict) else ""
        return VerifyResult(
            status="error",
            message=f"无法确认凭证状态 (code {code})" + (f": {detail}" if detail else ""),
        )
    # 451：因地域限制拒绝访问，与凭证本身无关
    if status == 451:
        return VerifyResult(status="error", message="地域限制，无法从当前网络校验 (HTTP 451)")
    if status == 401:
        # 走到这里 401 已无业务码，才是明确的未认证。
        return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
    if status == 403:
        # 裸 403 没有业务码证据：有效密钥也可能被 WAF / 代理拦截，不能判无效。
        return VerifyResult(
            status="error",
            message=(
                "无法确认凭证状态 (HTTP 403)：有效密钥也可能被 WAF/代理拦截，"
                "不能据此判定无效"
            ),
        )
    return _unconfirmed(status, body_snippet(resp))


# ── 可选操作：查看账户信息 / 交易所时间（只读）──────────

_ACCOUNT_PATH = "/api/v3/account"
_TIME_PATH = "/api/v3/time"
_OPEN_ORDERS_PATH = "/api/v3/openOrders"

# 余额明细最多展示的币种数，避免输出过长
_MAX_ASSET = 10


def _utc_text(ms_value: Any) -> str:
    """毫秒时间戳 → UTC 可读时间；无法解析时原样返回。"""
    try:
        milliseconds = int(ms_value)
    except (TypeError, ValueError):
        return "-" if ms_value in (None, "") else str(ms_value)
    try:
        moment = datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return str(ms_value)
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def _signed_query(secret_key: str, extra: Optional[dict] = None) -> str:
    """构造带签名的查询串（时间优先取服务器时间，规避 -1021；签名方式与 verify 一致）。

    ``extra`` 里的参数排在 timestamp 之前，签名串与实际请求串来自同一份编码结果。
    """
    params = {key: str(value) for key, value in (extra or {}).items() if str(value).strip()}
    params["timestamp"] = _binance_server_time() or int(datetime.now(timezone.utc).timestamp() * 1000)
    params["recvWindow"] = "5000"
    query_string = urlencode(params)
    signature = hmac.new(
        secret_key.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{query_string}&signature={signature}"


def _is_nonzero(value: Any) -> bool:
    """余额字符串是否为非零（'0' / '0.00000000' 视为零）。"""
    try:
        return float(value or 0) != 0
    except (TypeError, ValueError):
        return False


def _account_text(account: dict) -> str:
    """把账户能力字段与非零余额格式化为多行文本（仅只读字段）。"""
    lines = [
        f"账户类型 accountType：{account.get('accountType') or '-'}",
        f"可交易 canTrade：{account.get('canTrade')}",
        f"可提现 canWithdraw：{account.get('canWithdraw')}",
        f"可充值 canDeposit：{account.get('canDeposit')}",
    ]
    balances = account.get("balances")
    rows = [row for row in balances if isinstance(row, dict)] if isinstance(balances, list) else []
    nonzero = [row for row in rows if _is_nonzero(row.get("free")) or _is_nonzero(row.get("locked"))]
    if nonzero:
        lines.append("")
        lines.append(f"非零余额（显示 {min(len(nonzero), _MAX_ASSET)}/{len(nonzero)}）：")
        for row in nonzero[:_MAX_ASSET]:
            lines.append(
                f"{str(row.get('asset') or '-'):<8} 可用 {row.get('free') or '0'}"
                f"  冻结 {row.get('locked') or '0'}"
            )
    return "\n".join(lines)


def _account_payload_ok(payload) -> bool:
    """账户接口成功响应必须带账户字段（与 verify 同口径）。"""
    return (
        isinstance(payload, dict)
        and payload.get("code") is None
        and any(key in payload for key in ("balances", "accountType", "canTrade", "makerCommission"))
    )


def _spot_balance_text(account: dict) -> str:
    """只列出 free / locked 非零的现货资产。"""
    balances = account.get("balances")
    rows = [row for row in balances if isinstance(row, dict)] if isinstance(balances, list) else []
    nonzero = [row for row in rows if _is_nonzero(row.get("free")) or _is_nonzero(row.get("locked"))]
    if not nonzero:
        return "现货余额为空（无非零资产）"
    lines = [f"非零资产（显示 {min(len(nonzero), _MAX_ASSET)}/{len(nonzero)}）："]
    for row in nonzero[:_MAX_ASSET]:
        lines.append(
            f"{str(row.get('asset') or '-'):<8} 可用 {row.get('free') or '0'}"
            f"  冻结 {row.get('locked') or '0'}"
        )
    return "\n".join(lines)


def _action_error(resp, payload: Any) -> str:
    """把 Binance 错误响应压成一句人话；成功时调用方不会走到这里。"""
    code = payload.get("code") if isinstance(payload, dict) else None
    detail = str(payload.get("msg") or "").strip() if isinstance(payload, dict) else ""
    tag = f"code {code}" if code is not None else f"HTTP {resp.status_code}"
    return f"查询失败（{tag}）" + (f"：{detail}" if detail else "")


def actions(data) -> list[dict]:
    """声明可用操作（凭据含 api_key / secret_key 时提供只读查询）。"""
    data = data or {}
    if not ((data.get("api_key") or "").strip() and (data.get("secret_key") or "").strip()):
        return []
    return [
        {
            "id": "account",
            "name": "查看账户信息",
            "kind": "form",
            "group": "账户",
            "order": 10,
            "submit": "查询",
            "fields": [],
        },
        {
            "id": "spot_balance",
            "name": "查看现货余额",
            "kind": "form",
            "group": "账户",
            "order": 15,
            "submit": "查询",
            "fields": [],
        },
        {
            "id": "open_orders",
            "name": "查看未成交订单",
            "kind": "list",
            "group": "交易",
            "order": 30,
            "submit": "刷新",
            "fields": [
                {
                    "key": "symbol",
                    "label": "交易对（可选）",
                    "type": "text",
                    "required": False,
                    "placeholder": "留空查询全部，如 BTCUSDT",
                },
            ],
            "columns": [
                {"key": "symbol", "label": "交易对", "mono": True},
                {"key": "orderId", "label": "订单 ID", "mono": True},
                {"key": "side", "label": "方向"},
                {"key": "price", "label": "价格", "mono": True},
                {"key": "origQty", "label": "数量", "mono": True},
                {"key": "status", "label": "状态"},
            ],
            "empty_text": "当前没有未成交订单",
        },
        {
            "id": "server_time",
            "name": "查看交易所时间",
            "kind": "form",
            "group": "交易所",
            "order": 40,
            "submit": "查询",
            "fields": [],
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读查询。不抛出异常、不回显密钥、错误不含 URL。"""
    try:
        data = data or {}
        params = params or {}
        api_key = (data.get("api_key") or "").strip()
        secret_key = (data.get("secret_key") or "").strip()

        if action_id not in {"account", "spot_balance", "open_orders", "server_time"}:
            return {"ok": False, "error": "未知操作"}

        if action_id == "server_time":
            # 公开接口，请求本身无需签名；仅在缺凭据时拒绝，与 actions 的暴露条件保持一致
            if not api_key or not secret_key:
                return {"ok": False, "error": "缺少 API Key / Secret Key"}
            with make_client() as client:
                resp = client.get("https://api.binance.com" + _TIME_PATH)
            if not (200 <= resp.status_code < 300):
                return {
                    "ok": False,
                    "error": f"请求失败（HTTP {resp.status_code}）：无法获取服务器时间",
                }
            payload = safe_json(resp)
            if payload is None or payload.get("serverTime") in (None, ""):
                return {"ok": False, "error": f"获取服务器时间失败（HTTP {resp.status_code}）"}
            return {"ok": True, "output": f"服务器时间 serverTime：{_utc_text(payload.get('serverTime'))}"}

        if not api_key or not secret_key:
            return {"ok": False, "error": "缺少 API Key / Secret Key"}

        if action_id == "account":
            url = f"https://api.binance.com{_ACCOUNT_PATH}?{_signed_query(secret_key)}"
            with make_client() as client:
                resp = client.get(url, headers={"X-MBX-APIKEY": api_key})
            payload = safe_json(resp)
            if resp.status_code != 200 or not _account_payload_ok(payload):
                return {"ok": False, "error": _action_error(resp, payload)}
            return {"ok": True, "output": _account_text(payload)}

        if action_id == "spot_balance":
            # omitZeroBalances 让服务端直接省掉零余额；插件侧仍再过滤一次作为兜底
            query = _signed_query(secret_key, {"omitZeroBalances": "true"})
            url = f"https://api.binance.com{_ACCOUNT_PATH}?{query}"
            with make_client() as client:
                resp = client.get(url, headers={"X-MBX-APIKEY": api_key})
            payload = safe_json(resp)
            if resp.status_code != 200 or not _account_payload_ok(payload):
                return {"ok": False, "error": _action_error(resp, payload)}
            return {"ok": True, "output": _spot_balance_text(payload)}

        # open_orders：成功时顶层是数组，safe_json 只接受对象，故这里自行解析
        symbol = str(params.get("symbol") or "").strip().upper()
        extra = {"symbol": symbol} if symbol else None
        url = f"https://api.binance.com{_OPEN_ORDERS_PATH}?{_signed_query(secret_key, extra)}"
        with make_client() as client:
            resp = client.get(url, headers={"X-MBX-APIKEY": api_key})
        try:
            payload = resp.json()
        except Exception:  # noqa: BLE001 - 非 JSON 走统一错误
            payload = None
        if resp.status_code != 200 or not isinstance(payload, list):
            return {"ok": False, "error": _action_error(resp, payload)}
        rows = [row for row in payload if isinstance(row, dict)]
        return {
            "ok": True,
            "rows": [{
                "symbol": str(row.get("symbol") or ""),
                "orderId": str(row.get("orderId") or ""),
                "side": str(row.get("side") or ""),
                "price": str(row.get("price") or ""),
                "origQty": str(row.get("origQty") or ""),
                "status": str(row.get("status") or ""),
            } for row in rows],
            "total": len(rows),
        }
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def get_display_summary(data) -> str:
    """凭据列表中的简短展示文本（不回显完整密钥）。"""
    data = data or {}
    api_key = _mask(data.get("api_key") or "")
    if not api_key:
        return SERVICE_NAME
    return f"{SERVICE_NAME} | {api_key}"
