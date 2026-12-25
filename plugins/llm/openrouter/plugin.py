"""OpenRouter API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

协议：GET /auth/key（返回 key 信息与用量，plan 类账号带 limit/usage）
余额：GET /credits（total_credits - total_usage → 余额与使用率）

参考文档：https://openrouter.ai/docs/quickstart
"""
from __future__ import annotations

from typing import Any, Optional

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, json_any, make_client, safe_json
from llm_common import make_quota_probe, plausible_amount
from llm_protocols import chat_completion, fetch_models, chat_completion_stream, resolve_chat_model

NAME = "OpenRouter"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
PROTOCOL = "openrouter"

# 余额不可用时的可选校验（设置页开关，默认关闭）：发送最小对话请求判断账户状态
quota_probe = make_quota_probe(DEFAULT_BASE_URL, "openai")
AUTH_KEY_PATH = "/auth/key"
# 余额端点路径（best-effort，仅认证通过后查询）；按凭据的 Base URL 拼接，
# 自定义 Base URL 时不得请求官方域名。
CREDITS_PATH = "/credits"


def validate(data: dict) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]

    errors: list[str] = []
    if not (data.get("api_key") or "").strip():
        errors.append("API Key 不能为空")
    if not DEFAULT_BASE_URL and not (data.get("base_url") or "").strip():
        errors.append(f"厂商「{NAME}」需要填写 Base URL")
    return errors


# `/auth/key` 成功时 `data` 至少应带其中之一的身份/用量字段。
_AUTH_KEY_IDENTITY_FIELDS = (
    "label", "usage", "limit", "limit_remaining", "is_free_tier",
    "rate_limit", "byok_usage_inference", "usage_daily", "usage_weekly", "usage_monthly",
)


# 401 正文里**明确指向凭据无效**的证据（机器可读错误码或点名凭据的固定文案）。
# 不收泛化的 unauthorized / authentication failed / invalid credentials 等自然语言：
# WAF 与通用网关也会这么写，裸 401 据此判 invalid 是假红。
_INVALID_KEY_MARKERS = (
    "invalid_api_key",
    "invalid api key",
    "api key not valid",
    "incorrect api key",
    "invalid_client",
    "invalid_client_id",
    "invalid_token",
    "invalid_grant",
    "unauthorized_client",
    "invalid_credentials",
    "authentication_error",
    "no auth credentials found",
    "user not found",
)


def _collect_strings(value) -> list[str]:
    """递归收集解析后 JSON 结构中的所有字符串值（dict / list）。"""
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


def _invalid_key_evidence(payload) -> bool:
    """401/403 响应体是否明确指向 API Key 无效（逐个字符串值独立匹配，不跨字段拼接）。

    接受任意已解析 JSON 顶层值（对象 / 数组 / 顶层字符串）；非 JSON 不参与判定。
    """
    if not isinstance(payload, (dict, list, str)):
        return False
    texts = [text.lower() for text in _collect_strings(payload)]
    return any(marker in text for text in texts for marker in _INVALID_KEY_MARKERS)


def _auth_key_success(payload) -> bool:
    """`/auth/key` 的预期成功结构：`data` 是带身份/用量字段的对象。

    兼容非空对象列表，但每个元素都须是 dict 且带预期身份字段；空列表、
    非 dict 元素或缺字段的对象不能判 valid。
    """
    if not isinstance(payload, dict):
        return False
    data = payload.get("data")
    if isinstance(data, list):
        return bool(data) and all(
            isinstance(item, dict)
            and any(key in item for key in _AUTH_KEY_IDENTITY_FIELDS)
            for item in data
        )
    if not isinstance(data, dict):
        return False
    return any(key in data for key in _AUTH_KEY_IDENTITY_FIELDS)


def _probe_auth_key(base_url: str, api_key: str) -> VerifyResult:
    url = base_url.rstrip("/") + AUTH_KEY_PATH
    with make_client() as client:
        resp = client.get(url, headers={"Authorization": f"Bearer {api_key}"})
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    snippet = body_snippet(resp)
    # 5xx 一律服务端故障，不据此判 valid/invalid。
    if 500 <= status <= 599:
        message = f"服务端故障 (HTTP {status})"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    if status == 200:
        # 200 必须带 `/auth/key` 的预期结构；HTML / `{}` / 业务错误信封不能判 valid。
        if not _auth_key_success(payload):
            message = "验证端点返回了非预期内容（HTTP 200，缺少 data 身份字段）"
            if snippet:
                message = f"{message}: {snippet}"
            return VerifyResult(status="error", message=message)
        # 单 key 限额：有 limit 时给出剩余额度与使用率（plan 类账号）
        info: dict[str, Any] = {}
        d = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(d, dict):
            limit, usage, remaining = d.get("limit"), d.get("usage"), d.get("limit_remaining")
            if isinstance(remaining, (int, float)):
                info["balance"] = remaining
                info["currency"] = "USD"
            elif "limit" in d and limit is None:
                # `limit` 为 null 表示该 key 不限额；记录为「不限额度」，以便在附加信息中明确展示。
                info["plan"] = "不限额度"
            if isinstance(limit, (int, float)) and isinstance(usage, (int, float)) and limit > 0:
                info["usage_rate"] = max(0.0, min(1.0, usage / limit))
        return VerifyResult(status="valid", message="凭证有效", account_info=info or None)
    if status in (401, 403):
        # 401/403 都可能是 WAF / 代理 / 来源限制，只有正文给出明确凭据无效证据时
        # 才判 invalid（HTML 403、空 401 或泛化 JSON 一律判 error）。
        if _invalid_key_evidence(raw_payload):
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
        message = (f"无法确认凭证状态 (HTTP {status})：响应未明确指向凭据无效，"
                   f"可能来自 WAF/代理")
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def _parse_balance(payload: dict) -> Optional[dict]:
    """解析 /credits 响应，返回 {"balance": float, "currency": str, "usage_rate": float}。"""
    data = payload.get("data")
    if isinstance(data, dict):
        try:
            total = float(data.get("total_credits", 0))
            used = float(data.get("total_usage"))
        except (TypeError, ValueError):
            return None
        if total <= 0:
            return None  # 免费额度账号无余额概念
        # 金额异常（如中转实现返回的哨兵值）宁可不显示
        if not plausible_amount(total):
            return None
        balance = round(total - used, 6)
        if not plausible_amount(balance):
            return None
        result: dict[str, Any] = {"balance": balance, "currency": "USD"}
        result["usage_rate"] = max(0.0, min(1.0, used / total))
        return result
    return None


def _fetch_balance(api_key: str, base_url: str = DEFAULT_BASE_URL) -> Optional[dict]:
    """查询余额（best-effort，失败返回 None）；端点跟随凭据 Base URL。"""
    root = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    url = root + CREDITS_PATH
    try:
        with make_client() as client:
            resp = client.get(url, headers={"Authorization": f"Bearer {api_key}"})
        if resp.status_code != 200:
            return None
        payload = safe_json(resp)
        if not isinstance(payload, dict):
            return None
        return _parse_balance(payload)
    except Exception:
        return None


def _verify(data: dict) -> VerifyResult:
    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return VerifyResult(status="error", message=f"厂商「{NAME}」需要填写 Base URL")

    result = _probe_auth_key(base_url, api_key)

    # 认证成功：查询余额，负余额标记欠费
    if result.status == "valid":
        balance = _fetch_balance(api_key, base_url)
        if balance:
            info = dict(result.account_info or {})
            # 通用余额和使用率优先展示账户数据，单 Key 数据独立保留。
            if "balance" in info:
                info["单 Key 剩余额度（USD）"] = info["balance"]
            if "usage_rate" in info:
                info["单 Key 使用率"] = f"{info['usage_rate']:.2%}"
            info.update(balance)
            result.account_info = info
            if balance["balance"] < 0:
                # 欠费不算失效：凭据本身有效，仅账户余额不足
                result.message = (
                    f"凭证有效，但账户欠费（余额 {balance['balance']} {balance['currency']}）"
                )

    return result


@guarded
def verify(data: dict) -> VerifyResult:
    """验证 API Key 是否有效。保证不抛出异常。"""
    return _verify(data or {})


def list_models(data: dict, force: bool = False) -> list:
    """获取该厂商可用模型列表（供「简单对话」选择模型）。"""
    data = data or {}
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    return fetch_models("openai", base_url, (data.get("api_key") or "").strip(), force)


# ── 可选操作：简单对话 ──────────────────────────────────


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 API Key 时才提供简单对话）。"""
    if not (data or {}).get("api_key"):
        return []
    return [{"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：简单对话。"""
    if action_id != "chat":
        return {"ok": False, "error": "未知操作"}
    data = data or {}
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return {"ok": False, "error": "需要填写 Base URL"}
    params = params or {}
    model = resolve_chat_model(params.get("model"), lambda: list_models(data))
    if not model:
        return {"ok": False, "error": "无法确定模型：请先选择模型（自动获取模型列表失败）"}
    return chat_completion(
        base_url,
        (data.get("api_key") or "").strip(),
        model,
        params.get("messages") or [],
        protocol="openai",
    )



def stream_action(action_id: str, params: dict, data: dict, on_delta) -> dict:
    """流式执行操作：简单对话（每段文本调用 on_delta(text)）。"""
    if action_id != "chat":
        return {"ok": False, "error": "未知操作"}
    data = data or {}
    params = params or {}
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return {"ok": False, "error": "需要填写 Base URL"}
    model = resolve_chat_model(params.get("model"), lambda: list_models(data))
    if not model:
        return {"ok": False, "error": "无法确定模型：请先选择模型（自动获取模型列表失败）"}
    return chat_completion_stream(
        base_url,
        (data.get("api_key") or "").strip(),
        model,
        params.get("messages") or [],
        protocol="openai",
        on_delta=on_delta,
    )


def get_display_summary(data: dict) -> str:
    """凭据列表中的简短展示文本。"""
    data = data or {}
    base_url = data.get("base_url") or DEFAULT_BASE_URL
    return f"{NAME} | {base_url}"
