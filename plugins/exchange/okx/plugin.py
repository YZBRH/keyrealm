"""OKX API 凭证验证插件（plugins/exchange/ 类别下的独立子插件）。

OKX：GET /api/v5/account/balance，HMAC-SHA256（base64）签名鉴权，
需 Passphrase。签名算法与判定逻辑随插件自带，不依赖类别共享模块。

参考文档：https://www.okx.com/docs-v5/en/
参考文档：https://www.okx.com/docs-v5/en/#overview-rest-authentication-signature
"""
import base64
import hashlib
import hmac
from datetime import datetime, timezone
from typing import Any

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, json_any, make_client, safe_json

SERVICE_NAME = "OKX"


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


# OKX 鉴权类错误码：密钥 / 口令 / 签名 / 权限不正确
_AUTH_CODES = {"50111", "50112", "50113", "50114"}
# 响应体里出现这些**精确短语**才视为「凭证被明确拒绝」（用于 401/403 的证据判定）。
# 不要放裸 "api key" / "passphrase" / "signature"：IP 白名单（50110）与权限类文案
# 也会包含这些词，会被误判成 invalid（假红）。
_AUTH_MARKERS = (
    "invalid sign", "invalid api key", "invalid apikey", "invalid_api_key",
    "invalid passphrase", "api key is invalid", "apikey is invalid",
    "api key does not exist", "api key has expired", "signature error",
    "sign not match",
)
# 非 JSON（HTML / 纯文本）只认机器码形状标记，不收自然语言短语（WAF 页面也可能这么写）。
_NON_JSON_AUTH_MARKERS = ("invalid_api_key", "invalid_sign", "invalid_passphrase")


def _collect_strings(value) -> list[str]:
    """递归收集已解析 JSON 结构中的所有字符串值（对象 / 数组 / 顶层字符串）。"""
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


def _body_auth_evidence(payload, resp) -> str:
    """从响应体里提取「鉴权失败」的说明；没有明确证据时返回空串。

    已解析 JSON（对象 / 数组 / 顶层字符串）逐字符串值独立匹配明确凭据错误短语，
    不跨字段拼接；非 JSON 正文才回退原始 snippet。
    """
    if isinstance(payload, (dict, list, str)):
        texts = [text.lower() for text in _collect_strings(payload)]
        if any(marker in text for text in texts for marker in _AUTH_MARKERS):
            if isinstance(payload, dict):
                detail = str(payload.get("msg") or payload.get("data") or "").strip()
            else:
                detail = ""
            if detail:
                return detail
            return texts[0].strip()[:160] if texts else "authenticated"
        code = str(payload.get("code", "")).strip() if isinstance(payload, dict) else ""
        if code in _AUTH_CODES:
            detail = str(payload.get("msg") or payload.get("data") or "").strip()
            return detail or f"code {code}"
        return ""
    detail = body_snippet(resp)
    text = detail.lower()
    if any(marker in text for marker in _NON_JSON_AUTH_MARKERS):
        return detail
    return ""


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]
    errors: list[str] = []
    if not (data.get("api_key") or "").strip():
        errors.append("API Key 不能为空")
    if not (data.get("secret_key") or "").strip():
        errors.append("Secret Key 不能为空")
    if not (data.get("passphrase") or "").strip():
        errors.append("Passphrase 不能为空")
    return errors


def _auth_headers(api_key: str, secret_key: str, passphrase: str,
                  method: str, request_path: str) -> dict:
    """构造 OKX 鉴权头；``request_path`` 必须与实际请求路径（含查询串）完全一致。"""
    # OKX 要求 ISO8601 毫秒精度、UTC、以 Z 结尾
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
    # prehash = timestamp + method + requestPath + body（GET 无 body）
    prehash = timestamp + method.upper() + request_path
    signature = base64.b64encode(
        hmac.new(secret_key.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).digest()
    ).decode("utf-8")
    return {
        "OK-ACCESS-KEY": api_key,
        "OK-ACCESS-SIGN": signature,
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": passphrase,
    }


@guarded
def verify(data) -> VerifyResult:
    """OKX：GET /api/v5/account/balance，HMAC-SHA256 签名鉴权。"""
    api_key = (data.get("api_key") or "").strip()
    secret_key = (data.get("secret_key") or "").strip()
    passphrase = (data.get("passphrase") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")
    if not secret_key or not passphrase:
        return VerifyResult(status="invalid", message="缺少 Secret Key 或 Passphrase")

    path = "/api/v5/account/balance"
    headers = _auth_headers(api_key, secret_key, passphrase, "GET", path)
    url = "https://www.okx.com" + path
    with make_client() as client:
        resp = client.get(url, headers=headers)

    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    status = resp.status_code
    code = str(payload.get("code", "")) if isinstance(payload, dict) else ""

    # 判定以 HTTP 状态优先：非 2xx 绝不判 valid（即使响应体里 code 恰好是 "0"）。
    if 200 <= status < 300:
        if isinstance(payload, dict) and code == "0":
            info: dict[str, Any] = {}
            rows = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                # 只取账户级汇总，不回显持仓/明细
                for key in ("totalEq", "adjEq", "isoEq", "uTime"):
                    if rows[0].get(key) not in (None, ""):
                        info[key] = rows[0][key]
            return VerifyResult(status="valid", message="凭证有效", account_info=info or None)

        # 鉴权类错误码：密钥/口令/签名/权限不正确
        if code in _AUTH_CODES:
            detail = payload.get("msg") or payload.get("data") or ""
            message = f"凭证无效 (code {code})"
            if detail:
                message = f"{message}: {detail}"
            return VerifyResult(status="invalid", message=message)

        if code:
            detail = payload.get("msg") if isinstance(payload, dict) else ""
            return VerifyResult(
                status="error",
                message=f"无法确认凭证状态 (code {code})" + (f": {detail}" if detail else ""),
            )
        return _unconfirmed(status, body_snippet(resp))

    # 401/403：只有响应体明确指向密钥/签名/口令问题时才判 invalid，否则按「拿不准」处理。
    if status in (401, 403):
        evidence = _body_auth_evidence(raw_payload, resp)
        if evidence:
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status}): {evidence}")
        return _unconfirmed(status, body_snippet(resp))

    # 404/429/5xx 及其它非 2xx：一律 error，无法据此断言凭据失效。
    return _unconfirmed(status, body_snippet(resp))


# ── 可选操作：查看账户余额（只读）────────────────────

_BALANCE_PATH = "/api/v5/account/balance"

# 明细最多展示的币种数，避免输出过长
_MAX_CCY = 10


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


_POSITIONS_PATH = "/api/v5/account/positions"
_PENDING_ORDERS_PATH = "/api/v5/trade/orders-pending"
_CONFIG_PATH = "/api/v5/account/config"


def _balance_text(account: dict) -> str:
    """把账户汇总与币种明细格式化为多行文本（仅只读字段）。"""
    lines = [
        f"总权益 totalEq：{account.get('totalEq') or '-'}",
        f"隔离权益 isoEq：{account.get('isoEq') or '-'}",
        f"更新时间 uTime：{_utc_text(account.get('uTime'))}",
    ]
    details = account.get("details")
    rows = [row for row in details if isinstance(row, dict)] if isinstance(details, list) else []
    if rows:
        lines.append("")
        lines.append(f"币种余额（显示 {min(len(rows), _MAX_CCY)}/{len(rows)}）：")
        for row in rows[:_MAX_CCY]:
            lines.append(
                f"{str(row.get('ccy') or '-'):<8} 可用 {row.get('availBal') or '-'}"
                f"  权益 {row.get('eq') or '-'}"
            )
    return "\n".join(lines)


def _payload_error(payload, resp) -> str:
    """把 OKX 响应压成一句错误；仅「2xx 且 code=0」视为成功（返回空串）。"""
    status = resp.status_code
    if not isinstance(payload, dict):
        return f"响应非 JSON（HTTP {status}）"
    code = str(payload.get("code", "")).strip()
    # HTTP 状态优先：非 2xx 一律失败，即使业务 code 恰好是 0。
    if not (200 <= status < 300):
        detail = str(payload.get("msg") or "").strip()
        tag = f"HTTP {status}" + (f"，code {code}" if code else "")
        return f"查询失败（{tag}）" + (f"：{detail}" if detail else "")
    if code == "0":
        return ""
    detail = str(payload.get("msg") or "").strip()
    tag = f"code {code}" if code else f"HTTP {status}"
    return f"查询失败（{tag}）" + (f"：{detail}" if detail else "")


def _okx_get(api_key: str, secret_key: str, passphrase: str, path: str):
    """GET 一个 OKX 只读接口（签名路径与实际请求一致）。"""
    headers = _auth_headers(api_key, secret_key, passphrase, "GET", path)
    with make_client() as client:
        return client.get("https://www.okx.com" + path, headers=headers)


def _config_text(account: dict) -> str:
    """把账户配置格式化为多行文本（只展示 acctLv / posMode / uid）。"""
    return "\n".join([
        f"账户等级 acctLv：{account.get('acctLv') or '-'}",
        f"持仓模式 posMode：{account.get('posMode') or '-'}",
        f"UID：{account.get('uid') or '-'}",
    ])


def actions(data) -> list[dict]:
    """声明可用操作（凭据含 api_key / secret_key / passphrase 时提供只读查询）。"""
    data = data or {}
    if not (
        (data.get("api_key") or "").strip()
        and (data.get("secret_key") or "").strip()
        and (data.get("passphrase") or "").strip()
    ):
        return []
    return [
        {
            "id": "balance",
            "name": "查看账户余额",
            "kind": "form",
            "group": "账户",
            "order": 10,
            "submit": "查询",
            "fields": [],
        },
        {
            "id": "positions",
            "name": "查看持仓",
            "kind": "list",
            "group": "账户",
            "order": 20,
            "submit": "刷新",
            "fields": [],
            "columns": [
                {"key": "instId", "label": "合约", "mono": True},
                {"key": "posSide", "label": "方向"},
                {"key": "pos", "label": "持仓量", "mono": True},
                {"key": "avgPx", "label": "开仓均价", "mono": True},
                {"key": "upl", "label": "未实现盈亏", "mono": True},
            ],
            "empty_text": "当前没有持仓",
        },
        {
            "id": "pending_orders",
            "name": "查看未成交订单",
            "kind": "list",
            "group": "交易",
            "order": 30,
            "submit": "刷新",
            "fields": [],
            "columns": [
                {"key": "ordId", "label": "订单 ID", "mono": True},
                {"key": "instId", "label": "交易对", "mono": True},
                {"key": "side", "label": "方向"},
                {"key": "px", "label": "价格", "mono": True},
                {"key": "sz", "label": "数量", "mono": True},
                {"key": "state", "label": "状态"},
            ],
            "empty_text": "当前没有未成交订单",
        },
        {
            "id": "account_config",
            "name": "查看账户配置",
            "kind": "form",
            "group": "账户",
            "order": 40,
            "submit": "查询",
            "fields": [],
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读查询。不抛出异常、不回显密钥、错误不含 URL。"""
    try:
        allowed = {"balance", "positions", "pending_orders", "account_config"}
        if action_id not in allowed:
            return {"ok": False, "error": "未知操作"}

        data = data or {}
        api_key = (data.get("api_key") or "").strip()
        secret_key = (data.get("secret_key") or "").strip()
        passphrase = (data.get("passphrase") or "").strip()
        if not api_key or not secret_key or not passphrase:
            return {"ok": False, "error": "缺少 API Key / Secret Key / Passphrase"}

        path = {
            "balance": _BALANCE_PATH,
            "positions": _POSITIONS_PATH,
            "pending_orders": _PENDING_ORDERS_PATH,
            "account_config": _CONFIG_PATH,
        }[action_id]
        resp = _okx_get(api_key, secret_key, passphrase, path)

        payload = safe_json(resp)
        error = _payload_error(payload, resp)
        if error:
            return {"ok": False, "error": error}

        rows = payload.get("data")
        rows = rows if isinstance(rows, list) else []
        if action_id == "balance":
            account = rows[0] if rows and isinstance(rows[0], dict) else {}
            return {"ok": True, "output": _balance_text(account)}

        if action_id == "account_config":
            account = rows[0] if rows and isinstance(rows[0], dict) else {}
            return {"ok": True, "output": _config_text(account)}

        if action_id == "positions":
            items = [row for row in rows if isinstance(row, dict)]
            return {
                "ok": True,
                "rows": [{
                    "instId": str(row.get("instId") or ""),
                    "posSide": str(row.get("posSide") or ""),
                    "pos": str(row.get("pos") or ""),
                    "avgPx": str(row.get("avgPx") or ""),
                    "upl": str(row.get("upl") or ""),
                } for row in items],
                "total": len(items),
            }

        # pending_orders
        items = [row for row in rows if isinstance(row, dict)]
        return {
            "ok": True,
            "rows": [{
                "ordId": str(row.get("ordId") or ""),
                "instId": str(row.get("instId") or ""),
                "side": str(row.get("side") or ""),
                "px": str(row.get("px") or ""),
                "sz": str(row.get("sz") or ""),
                "state": str(row.get("state") or ""),
            } for row in items],
            "total": len(items),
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
