"""New API（one-api 衍生）API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

New API（one-api 的衍生版）自建中转站的专用校验：

- **有效性**：通过 OpenAI 协议的 ``GET /v1/models`` 进行 Bearer 认证；
- **Key 信息**：``GET /api/usage/token/`` 返回 已用额度、到期时间、模型限制、
  令牌额度（原始 quota 单位）以及可选的所属账号额度；
- **余额**：兼容 one-api 的 ``/dashboard/billing/subscription`` + ``/usage``（旧接口，
  受站点 ``DisplayTokenStatEnabled`` 影响，可能返回账号维度而非令牌维度）。

``/api/usage/token/`` 是**令牌维度**的权威数据源，且只拒绝「已禁用」的 Key（过期/耗尽的
Key 仍可读取），比 billing 接口（拒绝 expired/exhausted/disabled）可用性更高；两者都查不到
时保留 billing 兜底。

字段语义注意事项：

- ``/api/usage/token/`` 的额度是**原始 quota 单位**，展示前用 ``/api/status``（无需鉴权）
  的 ``quota_per_unit`` / ``quota_display_type`` / ``usd_exchange_rate`` 换算。
- ``unlimited_quota=true`` 时 ``total_granted`` / ``total_available`` 无意义（实测可能为负），
  不能当余额；有 ``user_quota`` 时用账号额度，否则只展示「不限额度」。
- billing 的 ``*_USD`` 受站点 ``QuotaDisplayType`` 影响；TOKENS 模式返回 token 数。
- billing 的 ``total_usage`` 是终身累计用量，且接口忽略 ``start_date``/``end_date``。
- 令牌维度的无限额哨兵值为 ``100000000``（1e8）。

Base URL 无默认值，必须由用户填写站点地址；只填域名时自动补 ``/v1`` 用于 API 调用。

参考文档：https://github.com/QuantumNous/new-api
"""
from __future__ import annotations

import datetime
import hashlib
import time
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from backend.plugin_sdk import VerifyResult, guarded, make_client, safe_json
from llm_common import make_quota_probe, plausible_amount
from llm_protocols import (
    probe_openai_models,
    chat_completion,
    model_items,
    chat_completion_stream,
    resolve_chat_model,
)

NAME = "New API"
DEFAULT_BASE_URL = ""
PROTOCOL = "openai_models"

# 只凭 API Key 可读的 Key 级端点（TokenAuthReadOnly）
USAGE_PATH = "/api/usage/token/"
# 站点公开信息（无鉴权）：额度单位 / 展示类型 / 版本，用于把原始 quota 换算成金额
STATUS_PATH = "/api/status"
KEY_INFO_CACHE_TTL = 60.0
STATUS_CACHE_TTL = 300.0
_key_info_cache: dict[tuple[str, str], tuple[float, Optional[dict]]] = {}
_status_cache: dict[str, tuple[float, Optional[dict]]] = {}


def validate(data: dict) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]

    errors: list[str] = []
    if not (data.get("api_key") or "").strip():
        errors.append("API Key 不能为空")
    if not DEFAULT_BASE_URL and not (data.get("base_url") or "").strip():
        errors.append(f"厂商「{NAME}」需要填写站点地址")
    return errors


# ── URL 归一化 ────────────────────────────────────────────
# 凭据里既可能填 `https://host`，也可能填 `https://host/v1`。API 调用统一到 `/v1`，
# 站点级端点（/api/*、/dashboard/*）回到站点根/部署前缀，两者不能混用：
# 裸域名的 `/models` 常被前端路由接住并返回 200 HTML，会把「验证」误判为通过。


def _raw_base(data: dict) -> str:
    return ((data or {}).get("base_url") or "").strip() or DEFAULT_BASE_URL


def _api_base(data: dict) -> str:
    """OpenAI 兼容接口的 Base URL：裸域名补 `/v1`，其余原样保留。"""
    raw = _raw_base(data).rstrip("/")
    if not raw:
        return ""
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return raw
    if not parts.path.strip("/"):
        return raw + "/v1"
    return raw


def _root_candidates(data: dict) -> list[str]:
    """站点级端点的根地址；自定义前缀与裸域名各给一个候选，按优先级返回。"""
    raw = _raw_base(data).rstrip("/")
    if not raw:
        return []
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return [raw]
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3].rstrip("/")
    root = urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    return [root] if root == origin else [root, origin]


# ── HTTP 辅助 ────────────────────────────────────────────


def _get_json(client: httpx.Client, url: str, headers: Optional[dict] = None) -> Optional[dict]:
    """GET 一个 JSON 端点；非 200 或非对象正文一律返回 None（best-effort）。"""
    resp = client.get(url, headers=headers or {})
    if resp.status_code != 200:
        return None
    return safe_json(resp)


def _fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def _cache_get(cache: dict, key, ttl: float):
    hit = cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    return None


def _cache_put(cache: dict, key, value, ttl: float) -> None:
    now = time.monotonic()
    cache[key] = (now, value)
    if len(cache) > 256:
        for old_key in [k for k, (ts, _v) in cache.items() if now - ts >= ttl]:
            cache.pop(old_key, None)


# ── Key 信息（/api/usage/token/）──────────────────────────


def _parse_key_info(payload) -> Optional[dict]:
    """解析 /api/usage/token/ 的 ``data``；不是预期结构（如 HTML/错误包裹）返回 None。"""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        data = payload if payload.get("object") == "token_usage" else None
    if not isinstance(data, dict):
        return None
    if not any(k in data for k in (
            "object", "name", "total_granted", "total_used", "total_available",
            "unlimited_quota")):
        return None
    return data


def _fetch_key_info(data: dict) -> Optional[dict]:
    """查询当前 Key 的名称 / 到期 / 模型限制 / 额度（best-effort + 60s 缓存）。"""
    api_key = ((data or {}).get("api_key") or "").strip()
    if not api_key:
        return None
    headers = {"Authorization": f"Bearer {api_key}"}
    fingerprint = _fingerprint(api_key)
    with make_client() as client:
        for root in _root_candidates(data):
            cache_key = (root, fingerprint)
            cached = _cache_get(_key_info_cache, cache_key, KEY_INFO_CACHE_TTL)
            if cached is not None:
                return cached
            info = None
            try:
                resp = client.get(root + USAGE_PATH, headers=headers)
                if resp.status_code == 200:
                    info = _parse_key_info(safe_json(resp))
            except Exception:  # noqa: BLE001 - Key 信息查询失败不能影响验证结论
                info = None
            if info:
                _cache_put(_key_info_cache, cache_key, info, KEY_INFO_CACHE_TTL)
                return info
    return None


# ── 站点信息（/api/status）与额度换算 ─────────────────────


def _parse_status(payload) -> Optional[dict]:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    if not any(k in data for k in ("quota_per_unit", "quota_display_type", "version")):
        return None
    # 只留换算与展示需要的字段，别把整份站点状态（公告等，几十 KB）塞进缓存。
    return {k: data.get(k) for k in (
        "quota_per_unit", "quota_display_type", "usd_exchange_rate",
        "custom_currency_exchange_rate", "custom_currency_symbol",
        "version", "system_name",
    ) if k in data}


def _fetch_site_status(data: dict) -> Optional[dict]:
    """读取站点公开配置（无鉴权 + 5 分钟缓存），用于换算原始 quota 单位。"""
    roots = _root_candidates(data)
    with make_client() as client:
        for root in roots:
            cached = _cache_get(_status_cache, root, STATUS_CACHE_TTL)
            if cached is not None:
                return cached
            status = None
            try:
                resp = client.get(root + STATUS_PATH)
                if resp.status_code == 200:
                    status = _parse_status(safe_json(resp))
            except Exception:  # noqa: BLE001
                status = None
            if status:
                _cache_put(_status_cache, root, status, STATUS_CACHE_TTL)
                return status
    return None


def _quota_amount(quota, status: Optional[dict]) -> Optional[tuple[float, str]]:
    """把原始 quota 单位换算成站点展示单位；无法换算返回 None。"""
    try:
        value = float(quota)
    except (TypeError, ValueError):
        return None
    status = status or {}
    try:
        per_unit = float(status.get("quota_per_unit") or 500000)
    except (TypeError, ValueError):
        per_unit = 500000.0
    if per_unit <= 0:
        per_unit = 500000.0
    display_type = str(status.get("quota_display_type") or "USD").upper()
    if display_type == "TOKENS":
        return value, "tokens"
    amount = value / per_unit
    if display_type == "CNY":
        try:
            amount *= float(status.get("usd_exchange_rate") or 1)
        except (TypeError, ValueError):
            pass
        return amount, "CNY"
    if display_type == "CUSTOM":
        try:
            amount *= float(status.get("custom_currency_exchange_rate") or 1)
        except (TypeError, ValueError):
            pass
        return amount, str(status.get("custom_currency_symbol") or "CUSTOM")
    return amount, "USD"


def _set_balance(info: dict, quota, status: Optional[dict]) -> bool:
    converted = _quota_amount(quota, status)
    if not converted:
        return False
    amount, currency = converted
    # TOKENS 展示的是 token 数，可能远大于金额上限，不能套金额合理性闸。
    if currency != "tokens" and not plausible_amount(amount):
        return False
    info["balance"] = round(amount, 6)
    info["currency"] = currency
    return True


def _format_expiry(value) -> str:
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return ""
    if timestamp <= 0:
        return "永不过期"
    try:
        return datetime.datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def _format_amount(amount: float, currency: str) -> str:
    if currency == "tokens":
        return f"{amount:g} tokens"
    return f"{amount:.2f} {currency}"


def _apply_key_info(info: dict, key_info: dict, status: Optional[dict]) -> None:
    """把 /api/usage/token/ 的信息合并进 account_info（令牌维度优先）。

    到期时间放在**最后**插入，前端按插入顺序渲染，保证它出现在附加信息末行。
    """
    limits = key_info.get("model_limits")
    if key_info.get("model_limits_enabled") and isinstance(limits, dict):
        info["模型限制"] = f"{len(limits)} 个"

    used = _quota_amount(key_info.get("total_used"), status)
    if used:
        info["已用额度"] = _format_amount(*used)

    if key_info.get("unlimited_quota"):
        info["plan"] = "不限额度"
        # 不限额度令牌自身的 granted/available 不可信，优先展示所属账号额度（若 Key 允许查询）。
        user_quota = key_info.get("user_quota")
        if isinstance(user_quota, dict):
            _set_balance(info, user_quota.get("total_available"), status)
    elif _set_balance(info, key_info.get("total_available"), status):
        try:
            granted = float(key_info.get("total_granted") or 0)
            used_quota = float(key_info.get("total_used") or 0)
        except (TypeError, ValueError):
            granted = used_quota = 0.0
        if granted > 0:
            info["usage_rate"] = max(0.0, min(1.0, used_quota / granted))

    expiry = _format_expiry(key_info.get("expires_at"))
    if expiry:
        info["到期时间"] = expiry


# ── billing（旧兼容接口，兜底）───────────────────────────


def _first_amount(payload: dict) -> Optional[float]:
    """取第一个存在且可解析的金额字段，取不到返回 None。"""
    for key in ("hard_limit_usd", "system_hard_limit_usd", "soft_limit_usd"):
        value = payload.get(key)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _fetch_billing(data: dict, api_key: str) -> Optional[dict]:
    """查询余额，返回 {"balance", "currency", "usage_rate"} 或 {"unlimited": True}；查不到返回 None。

    「不限额度」令牌返回 ``{"unlimited": True}``（无余额可言），由调用方决定怎么展示。
    """
    headers = {"Authorization": f"Bearer {api_key}"}
    with make_client() as client:
        for root in _root_candidates(data):
            sub = _get_json(client, f"{root}/dashboard/billing/subscription", headers)
            if sub is None:
                # 部分部署只在 /v1 前缀下挂载这套端点
                sub = _get_json(client, f"{root}/v1/dashboard/billing/subscription", headers)
            if not isinstance(sub, dict):
                continue

            total = _first_amount(sub)
            if total is None or total <= 0:
                continue
            # 哨兵值 = 不限额度令牌，余额无意义，且相减必得假值。
            # 官方实际填的是 `100000000`（1e8，`token.UnlimitedQuota` 分支），任何 ≥ `AMOUNT_LIMIT`
            # 的数值都按此处理。
            if not plausible_amount(total):
                return {"unlimited": True}

            usage = _get_json(client, f"{root}/dashboard/billing/usage", headers)
            if usage is None:
                usage = _get_json(client, f"{root}/v1/dashboard/billing/usage", headers)
            used = 0.0
            if isinstance(usage, dict):
                try:
                    used = float(usage.get("total_usage", 0)) / 100.0  # 美分 → 站点展示单位
                except (TypeError, ValueError):
                    used = 0.0

            # 两个字段单位一致且累计用量不超过额度时才计算余额。
            # `used > total` 可能源于额度重置与终身累计的差异，或 TOKENS 模式换算差异，无法可靠判定时不显示。
            if used > total:
                continue

            balance = round(total - used, 6)
            if not plausible_amount(balance):
                continue
            # 单位由站点 `QuotaDisplayType` 决定；接口未提供展示类型，因此沿用 USD 作为展示单位。
            return {
                "balance": balance,
                "currency": "USD",
                "usage_rate": max(0.0, min(1.0, used / total)),
            }
    return None


# ── 验证 ────────────────────────────────────────────────


def _apply_billing(info: dict, billing: dict) -> None:
    if billing.get("unlimited"):
        info["plan"] = "不限额度"
        return
    info["balance"] = billing["balance"]
    info["currency"] = billing["currency"]
    if billing.get("usage_rate") is not None:
        info["usage_rate"] = billing["usage_rate"]


def _verify(data: dict) -> VerifyResult:
    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    api_base = _api_base(data)
    if not api_base:
        return VerifyResult(status="error", message=f"厂商「{NAME}」需要填写站点地址")

    result = probe_openai_models(api_base, api_key)

    if result.status == "valid":
        info = dict(result.account_info or {})

        key_info = _fetch_key_info(data)
        if key_info:
            _apply_key_info(info, key_info, _fetch_site_status(data))

        # 令牌维度信息拿不到余额/套餐时才退回旧 billing 接口。
        if "balance" not in info and "plan" not in info:
            billing = _fetch_billing(data, api_key)
            if isinstance(billing, dict):
                _apply_billing(info, billing)

        if isinstance(info.get("balance"), (int, float)) and info["balance"] < 0:
            # 欠费不算失效：凭据本身有效，仅账户余额不足
            result.message = (
                f"凭证有效，但账户欠费（余额 {info['balance']} {info.get('currency', '')}）"
            )

        result.account_info = info or None

    return result


@guarded
def verify(data: dict) -> VerifyResult:
    """验证 API Key 是否有效。保证不抛出异常。"""
    return _verify(data or {})


# ── 模型列表（只保留该 Key 实际可调用的模型）─────────────


def _allowed_by_limits(name: str, limits: dict) -> bool:
    """令牌设置了模型限制时，只保留限制列表内的模型（支持 `*` 结尾的通配）。"""
    if not limits:
        # New API 在 model_limits_enabled=true 且列表为空时不会返回任何模型。
        return False
    if name in limits:
        return True
    for allowed in limits:
        text = str(allowed)
        if text.endswith("*") and name.startswith(text[:-1]):
            return True
    return False


def list_models(data: dict, force: bool = False) -> list:
    """获取该 Key 可调用的全部模型（供「简单对话」选择模型）。

    `/v1/models` 本身已按 Key 所在分组过滤；这里再用 `/api/usage/token/` 的
    ``model_limits`` 收紧一次（防止部分部署未应用令牌模型限制）。**不按模型模态过滤**：
    视频 / 图片 / 嵌入等只要在该 Key 的分组与限制内就照常返回。
    """
    data = data or {}
    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return []
    items = model_items("openai", _api_base(data), api_key, force)
    if not items:
        return []

    key_info = _fetch_key_info(data) or {}
    limits_enabled = bool(key_info.get("model_limits_enabled"))
    limits = key_info.get("model_limits") if isinstance(key_info.get("model_limits"), dict) else {}

    names: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("id") or "").strip()
        if not name:
            continue
        if limits_enabled and not _allowed_by_limits(name, limits):
            continue
        names.add(name)
    return sorted(names)


# ── 可选操作：简单对话 ──────────────────────────────────

# 余额/套餐都拿不到时的可选项（凭据开关，默认关闭）。与其它插件一致：
# 后端已查到余额 / 用量 / 套餐时会跳过本探测。
_generic_quota_probe = make_quota_probe(DEFAULT_BASE_URL, "openai")


def quota_probe(data: dict):
    """欠费探测：先把 Base URL 归一化到 `/v1`，避免裸域名打到前端路由。"""
    normalized = dict(data or {})
    if normalized.get("base_url"):
        normalized["base_url"] = _api_base(normalized)
    return _generic_quota_probe(normalized)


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
    api_base = _api_base(data)
    if not api_base:
        return {"ok": False, "error": "需要填写站点地址"}
    params = params or {}
    model = resolve_chat_model(params.get("model"), lambda: list_models(data))
    if not model:
        return {"ok": False, "error": "无法确定模型：请先选择模型（自动获取模型列表失败）"}
    return chat_completion(
        api_base,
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
    api_base = _api_base(data)
    if not api_base:
        return {"ok": False, "error": "需要填写站点地址"}
    model = resolve_chat_model(params.get("model"), lambda: list_models(data))
    if not model:
        return {"ok": False, "error": "无法确定模型：请先选择模型（自动获取模型列表失败）"}
    return chat_completion_stream(
        api_base,
        (data.get("api_key") or "").strip(),
        model,
        params.get("messages") or [],
        protocol="openai",
        on_delta=on_delta,
    )


def get_display_summary(data: dict) -> str:
    """凭据列表中的简短展示文本。"""
    data = data or {}
    return f"{NAME} | {_raw_base(data)}"
