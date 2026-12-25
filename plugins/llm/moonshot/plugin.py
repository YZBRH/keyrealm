"""月之暗面 Moonshot API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

参考文档：https://platform.moonshot.cn/docs/api/chat

OpenAI 协议探针 + 官方余额接口；Kimi Coding 改查套餐与额度窗口。
"""
from __future__ import annotations

import json
import math
from typing import Optional

from backend.plugin_sdk import VerifyResult, guarded, make_client, safe_json
from llm_common import make_quota_probe, plausible_amount
from llm_protocols import probe_openai_models, chat_completion, fetch_models, chat_completion_stream, resolve_chat_model

NAME = "月之暗面 Moonshot"
DEFAULT_BASE_URL = "https://api.moonshot.cn/v1"
PROTOCOL = "openai_models"

# 官方已弃用 `max_tokens`，要求使用 `max_completion_tokens`（platform.kimi.com 文档）。
TOKEN_PARAM = "max_completion_tokens"

# 余额拿不到时的可选项（「设置」页开关，默认关闭）：发一次最小对话请求判断是否欠费
quota_probe = make_quota_probe(DEFAULT_BASE_URL, "openai", TOKEN_PARAM)
# 余额端点（best-effort，仅认证通过后查询）
BALANCE_URL = "https://api.moonshot.cn/v1/users/me/balance"


CODING_URL = "https://api.kimi.com/coding/v1"
_MONTH_WINDOWS = (
    ("limit_month_total", "月度总剩余"),
    ("limit_month_code", "月度代码剩余"),
)


def _is_coding(base_url: str) -> bool:
    origin, _, path = base_url.strip().rstrip("/").rpartition("/coding/v1")
    return not path and origin.lower() in ("https://api.kimi.com", "https://api.kimi.com:443")


def _coding_request(client, path: str, api_key: str) -> Optional[dict]:
    """只读查询；失败不回显响应正文或异常中的凭据。"""
    try:
        resp = client.get(CODING_URL + path, headers={"Authorization": f"Bearer {api_key}"})
        return safe_json(resp) if resp.status_code == 200 else None
    except Exception:
        return None


def _coding_get(path: str, api_key: str, client=None) -> Optional[dict]:
    """单次只读查询；验证路径可传入共享 client 复用连接。"""
    if client is not None:
        return _coding_request(client, path, api_key)
    try:
        with make_client() as c:
            return _coding_request(c, path, api_key)
    except Exception:
        return None


def _field(value, api_key: str) -> str:
    if type(value) not in (str, int):
        return ""
    text = str(value).strip()
    return "" if api_key in text else text


def _used_ratio(window) -> Optional[float]:
    """取窗口的 used_ratio（0–1）；缺失、bool、非有限值或越界都视为无效。"""
    if not isinstance(window, dict) or isinstance(window.get("used_ratio"), bool):
        return None
    try:
        ratio = float(window.get("used_ratio"))
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(ratio) or not 0 <= ratio <= 1:
        return None
    return ratio


def _window_ratio(payload: dict, key: str) -> Optional[float]:
    """Kimi 实际响应把窗口放在 usages 下；同时兼容早期的顶层扁平形态。"""
    nested = payload.get("usages")
    if isinstance(nested, dict):
        ratio = _used_ratio(nested.get(key))
        if ratio is not None:
            return ratio
    return _used_ratio(payload.get(key))


def _legacy_ratio(payload: dict) -> Optional[float]:
    """旧套餐的 limits[].detail.{limit,remaining} 兜底（仅用于五小时窗口）。"""
    limits = payload.get("limits")
    if not isinstance(limits, list):
        return None
    for item in limits:
        detail = item.get("detail") if isinstance(item, dict) else None
        if not isinstance(detail, dict):
            continue
        limit, remaining = detail.get("limit"), detail.get("remaining")
        if isinstance(limit, bool) or isinstance(remaining, bool):
            continue
        try:
            limit, remaining = float(limit), float(remaining)
        except (ValueError, TypeError, OverflowError):
            continue
        if (not math.isfinite(limit) or not math.isfinite(remaining)
                or limit <= 0 or remaining < 0 or remaining > limit):
            continue
        return (limit - remaining) / limit
    return None


def _remaining_pct(ratio: float) -> str:
    """used_ratio → 剩余百分比，最多两位小数并去掉无意义的尾零。"""
    value = max(0.0, min(100.0, (1 - ratio) * 100))
    return f"{value:.2f}".rstrip("0").rstrip(".") + "%"


_ACCOUNT_FIELDS = (
    ("nickname", "昵称"),
    ("user_level_name", "套餐"),
    ("user_level", "等级"),
    ("goods_version", "套餐版本"),
    ("status", "状态"),
    ("region", "地区"),
    ("phone", "手机号"),
    ("created_time", "注册时间"),
    ("last_login_time", "最近登录时间"),
    ("user_id", "用户 ID"),
    ("global_id", "全局 ID"),
    ("avatar", "头像"),
)


def _display_value(value, api_key: str) -> str:
    """账号资料原样展示；仅当值里包含本次提交的 API Key 时省略该字段。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            text = str(value)
    else:
        text = str(value)
    return "" if api_key and api_key in text else text


def _account_rows(me: dict, api_key: str) -> list[dict]:
    rows, seen = [], set()
    for key, label in _ACCOUNT_FIELDS:
        if key not in me:
            continue
        seen.add(key)
        value = _display_value(me[key], api_key)
        if value:
            rows.append({"field": label, "value": value})
    for key, raw in me.items():
        if key in seen:
            continue
        value = _display_value(raw, api_key)
        if value:
            rows.append({"field": str(key), "value": value})
    return rows


def _coding_info(me: dict, payload: dict, api_key: str) -> dict:
    info = {}
    name = _field(me.get("user_level_name"), api_key)
    level = _field(me.get("user_level"), api_key)
    if name or level:
        info["套餐/等级"] = f"{name}（Lv.{level}）" if name and level else name or f"Lv.{level}"
    ratio_5h = _window_ratio(payload, "limit_5h")
    if ratio_5h is None:
        ratio_5h = _legacy_ratio(payload)
    if ratio_5h is not None:
        info["五小时剩余"] = _remaining_pct(ratio_5h)
    for key, label in _MONTH_WINDOWS:
        ratio = _window_ratio(payload, key)
        if ratio is not None:
            info[label] = _remaining_pct(ratio)
    return info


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


def _parse_balance(payload: dict) -> Optional[dict]:
    """解析余额响应，返回 {"balance": float, "currency": str}。"""
    data = payload.get("data")
    if isinstance(data, dict):
        try:
            balance = float(data.get("available_balance", 0))
        except (TypeError, ValueError):
            return None
        # 金额异常（如中转实现返回的哨兵值）宁可不显示
        if not plausible_amount(balance):
            return None
        return {"balance": balance, "currency": "CNY"}
    return None


def _fetch_balance(api_key: str) -> Optional[dict]:
    """查询余额（best-effort），失败返回 None。"""
    try:
        with make_client() as client:
            resp = client.get(BALANCE_URL, headers={"Authorization": f"Bearer {api_key}"})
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

    result = probe_openai_models(base_url, api_key)

    if result.status == "valid" and _is_coding(base_url):
        try:
            with make_client() as client:
                usages = _coding_get("/usages", api_key, client)
                me = _coding_get("/me", api_key, client)
        except Exception:
            usages = me = None
        result.account_info = _coding_info(me or {}, usages or {}, api_key) or None
        return result

    # 认证成功：查询余额，负余额标记欠费
    if result.status == "valid":
        balance = _fetch_balance(api_key)
        if balance:
            info = dict(result.account_info or {})
            info["balance"] = balance["balance"]
            info["currency"] = balance["currency"]
            if balance.get("usage_rate") is not None:
                info["usage_rate"] = balance["usage_rate"]
            result.account_info = info
            # `available_balance <= 0` 时推理接口返回 `exceeded_current_quota_error`；
            # 该字段包含现金与代金券，因此以可用余额判定，而非单独现金余额。
            if balance["balance"] <= 0:
                # 欠费不算失效：凭据本身有效，仅账户余额不足
                result.message = (
                    f"凭证有效，但账户余额不足（余额 {balance['balance']} {balance['currency']}）"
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
# 模型列表由 `/models` 动态获取；`moonshot-v1-8k` 所属 `moonshot-v1` 系列已停用，
# 当前可用模型以服务端返回清单为准。


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 API Key 时才提供简单对话）。"""
    if not ((data or {}).get("api_key") or "").strip():
        return []
    items = [{"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]
    if _is_coding(data.get("base_url") or ""):
        items.append({
            "id": "account_info", "name": "获取账号信息", "kind": "list",
            "submit": "刷新", "empty_text": "未获取到账号信息",
            "columns": [{"key": "field", "label": "字段", "width": 140},
                        {"key": "value", "label": "值"}],
        })
    return items


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：简单对话或只读账号查询。"""
    if action_id == "account_info" and _is_coding((data or {}).get("base_url") or ""):
        api_key = (data.get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "error": "API Key 为空"}
        me = _coding_get("/me", api_key)
        if not isinstance(me, dict) or not me:
            return {"ok": False, "error": "获取 Kimi Coding 账号信息失败"}
        rows = _account_rows(me, api_key)
        return {"ok": True, "rows": rows, "total": len(rows)}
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
        token_param=TOKEN_PARAM,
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
        token_param=TOKEN_PARAM,
        on_delta=on_delta,
    )


def get_display_summary(data: dict) -> str:
    """凭据列表中的简短展示文本。"""
    data = data or {}
    base_url = data.get("base_url") or DEFAULT_BASE_URL
    return f"{NAME} | {base_url}"
