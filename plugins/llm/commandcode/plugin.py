"""CommandCode API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

CommandCode 提供 OpenAI 兼容的 provider 端点：
- 模型列表：GET {base_url}/models（base_url 默认含 /provider/v1）
- 对话：POST {base_url}/chat/completions

验证通过后还会 best-effort 查询同源的只读账号/额度接口（alpha）：
- GET /alpha/billing/credits：五小时/周限额与 credit 余额
- GET /alpha/billing/subscriptions：当前订阅/套餐状态
- GET /alpha/whoami：账号资料
"""
from __future__ import annotations

import json
import math
from typing import Optional
from urllib.parse import urlparse

from backend.plugin_sdk import VerifyResult, guarded, make_client, safe_json
from llm_common import make_quota_probe
from llm_protocols import (
    chat_completion,
    chat_completion_stream,
    fetch_models,
    probe_openai_models,
    resolve_chat_model,
)

NAME = "CommandCode"
DEFAULT_BASE_URL = "https://api.commandcode.ai/provider/v1"
DEFAULT_ORIGIN = "https://api.commandcode.ai"
PROTOCOL = "openai_models"

_CREDITS_PATH = "/alpha/billing/credits"
_SUBSCRIPTIONS_PATH = "/alpha/billing/subscriptions"
_WHOAMI_PATH = "/alpha/whoami"
_ALPHA_UA = "CommandCode-CLI/1.0"

# 验签通过后，凭据开启「对话探测」时再发一次最小对话请求。
quota_probe = make_quota_probe(DEFAULT_BASE_URL, "openai")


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


def _origin(base_url: str) -> str:
    try:
        parsed = urlparse((base_url or "").strip())
    except ValueError:
        return DEFAULT_ORIGIN
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return DEFAULT_ORIGIN


def _alpha_get(client, origin: str, path: str, api_key: str) -> Optional[dict]:
    """只读查询 alpha 接口；失败返回 None，不回显响应正文或异常中的凭据。"""
    try:
        resp = client.get(
            origin + path,
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": _ALPHA_UA,
                "Accept": "application/json",
            },
        )
        return safe_json(resp) if resp.status_code == 200 else None
    except Exception:  # noqa: BLE001
        return None


def _alpha_get_many(base_url: str, api_key: str, paths: tuple[str, ...]) -> dict:
    """同源多个 alpha 只读查询共用一次 make_client；单个接口失败互不影响。"""
    origin = _origin(base_url)
    try:
        with make_client() as client:
            return {path: _alpha_get(client, origin, path, api_key) for path in paths}
    except Exception:  # noqa: BLE001 - 账号/额度查询绝不改变验证结论
        return {path: None for path in paths}


def _finite_float(value) -> Optional[float]:
    """解析有限数值；拒绝 bool、NaN/Inf、字符串异常和溢出。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _remaining_pct(window) -> Optional[str]:
    """window.used / window.cap → 剩余百分比，最多两位小数并去掉尾零。"""
    if not isinstance(window, dict):
        return None
    used = _finite_float(window.get("used"))
    cap = _finite_float(window.get("cap"))
    if used is None or cap is None or cap <= 0:
        return None
    used = max(0.0, used)
    ratio = max(0.0, min(1.0, used / cap))
    return f"{(1 - ratio) * 100:.2f}".rstrip("0").rstrip(".") + "%"


def _credits_text(value) -> str:
    number = _finite_float(value)
    if number is None:
        return ""
    text = f"{number:.2f}".rstrip("0").rstrip(".")
    return f"{text} credits"


def _safe_field(value, api_key: str) -> str:
    if type(value) not in (str, int) or isinstance(value, bool):
        return ""
    text = str(value).strip()
    return "" if api_key and api_key in text else text


def _billing_info(credits, subscriptions, api_key: str) -> dict:
    """把 credits + subscriptions 压成 Kimi 风格的附加信息；单接口缺失只影响对应字段。"""
    info: dict[str, str] = {}
    sub_data = subscriptions.get("data") if isinstance(subscriptions, dict) else None
    if isinstance(sub_data, dict):
        plan = _safe_field(sub_data.get("planId") or sub_data.get("priceId"), api_key)
        status = _safe_field(sub_data.get("status"), api_key)
        if plan and status:
            info["套餐/状态"] = f"{plan}（{status}）"
        elif plan:
            info["套餐/状态"] = plan
        elif status:
            info["套餐/状态"] = status

    if isinstance(credits, dict):
        windows = credits.get("windowLimits")
        if isinstance(windows, dict):
            for key, label in (("fiveHour", "五小时剩余"), ("weekly", "周剩余")):
                pct = _remaining_pct(windows.get(key))
                if pct:
                    info[label] = pct
        credit_data = credits.get("credits")
        if isinstance(credit_data, dict):
            monthly = _credits_text(credit_data.get("monthlyCredits"))
            if monthly:
                info["月度剩余"] = monthly
            for key, label in (("purchasedCredits", "购买剩余"),
                               ("freeCredits", "免费剩余")):
                number = _finite_float(credit_data.get(key))
                if number is not None and number > 0:
                    text = _credits_text(number)
                    if text:
                        info[label] = text
    return info


_ACCOUNT_LABELS = {
    "user.id": "用户 ID",
    "user.name": "名称",
    "user.email": "邮箱",
    "user.userName": "用户名",
    "org.id": "组织 ID",
    "org.name": "组织名称",
    "subscription.id": "订阅 ID",
    "subscription.status": "订阅状态",
    "subscription.planId": "套餐",
    "subscription.priceId": "价格 ID",
    "subscription.quantity": "数量",
    "subscription.currentPeriodStart": "当前周期开始",
    "subscription.currentPeriodEnd": "当前周期结束",
    "subscription.cancelAtPeriodEnd": "期末取消",
    "subscription.createdAt": "创建时间",
    "subscription.endedAt": "结束时间",
    "subscription.cancelAt": "取消时间",
    "subscription.canceledAt": "已取消时间",
    "subscription.userId": "订阅用户 ID",
    "subscription.orgId": "订阅组织 ID",
    "subscription.renewalPending": "待续费",
    "subscription.pendingPhase": "待生效阶段",
    "subscription.metadata": "元数据",
    "credits.belowThreshold": "低于阈值",
    "credits.creditThreshold": "额度阈值",
    "credits.monthlyCredits": "月度剩余",
    "credits.purchasedCredits": "购买剩余",
    "credits.freeCredits": "免费剩余",
    "windowLimits.limited": "限额启用",
    "windowLimits.exceeded": "限额超限",
    "windowLimits.fiveHour.used": "五小时已用",
    "windowLimits.fiveHour.cap": "五小时上限",
    "windowLimits.fiveHour.exceeded": "五小时超限",
    "windowLimits.fiveHour.resetAt": "五小时重置时间",
    "windowLimits.weekly.used": "周已用",
    "windowLimits.weekly.cap": "周上限",
    "windowLimits.weekly.exceeded": "周超限",
    "windowLimits.weekly.resetAt": "周重置时间",
    "sandboxAccess": "沙盒访问",
    "sandboxMinutes.usedMinutes": "沙盒已用分钟",
    "sandboxMinutes.limitMinutes": "沙盒上限分钟",
    "sandboxMinutes.overageUsd": "沙盒超额费用",
    "sandboxMinutes.resetAt": "沙盒重置时间",
    "moat": "moat",
}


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


def _flatten_rows(obj, prefix: str, api_key: str, rows: list[dict]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                _flatten_rows(value, path, api_key, rows)
            else:
                text = _display_value(value, api_key)
                if text:
                    rows.append({"field": _ACCOUNT_LABELS.get(path, path), "value": text})
    elif obj is not None:
        text = _display_value(obj, api_key)
        if text:
            rows.append({"field": _ACCOUNT_LABELS.get(prefix, prefix), "value": text})


def _account_rows(whoami, subscriptions, credits, api_key: str) -> list[dict]:
    rows: list[dict] = []
    if isinstance(whoami, dict):
        user = whoami.get("user")
        if isinstance(user, dict):
            _flatten_rows(user, "user", api_key, rows)
        elif user is not None:
            _flatten_rows(user, "user", api_key, rows)
        org = whoami.get("org")
        if isinstance(org, dict):
            _flatten_rows(org, "org", api_key, rows)
        elif org is not None:
            _flatten_rows(org, "org", api_key, rows)
        for key, value in whoami.items():
            if key in ("success", "user", "org"):
                continue
            _flatten_rows({key: value}, "", api_key, rows)
    if isinstance(subscriptions, dict):
        _flatten_rows(subscriptions.get("data"), "subscription", api_key, rows)
    if isinstance(credits, dict):
        _flatten_rows(credits, "", api_key, rows)
    return rows


def _verify(data: dict) -> VerifyResult:
    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return VerifyResult(status="error", message=f"厂商「{NAME}」需要填写 Base URL")

    result = probe_openai_models(base_url, api_key)
    if result.status == "valid":
        payloads = _alpha_get_many(base_url, api_key,
                                  (_CREDITS_PATH, _SUBSCRIPTIONS_PATH))
        info = _billing_info(payloads.get(_CREDITS_PATH),
                             payloads.get(_SUBSCRIPTIONS_PATH), api_key)
        if info:
            result.account_info = {**(result.account_info or {}), **info}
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


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 API Key 时才提供简单对话与账号信息）。"""
    if not ((data or {}).get("api_key") or "").strip():
        return []
    return [
        {"id": "chat", "name": "简单对话", "kind": "chat", "model": ""},
        {
            "id": "account_info", "name": "获取账号信息", "kind": "list",
            "submit": "刷新", "empty_text": "未获取到账号信息",
            "columns": [{"key": "field", "label": "字段", "width": 140},
                        {"key": "value", "label": "值"}],
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：简单对话或只读账号信息查询。"""
    data = data or {}
    if action_id == "account_info":
        api_key = (data.get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "error": "API Key 为空"}
        base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
        payloads = _alpha_get_many(base_url, api_key,
                                  (_WHOAMI_PATH, _SUBSCRIPTIONS_PATH, _CREDITS_PATH))
        whoami = payloads.get(_WHOAMI_PATH)
        subscriptions = payloads.get(_SUBSCRIPTIONS_PATH)
        credits = payloads.get(_CREDITS_PATH)
        if whoami is None and subscriptions is None and credits is None:
            return {"ok": False, "error": "获取 CommandCode 账号信息失败"}
        rows = _account_rows(whoami, subscriptions, credits, api_key)
        return {"ok": True, "rows": rows, "total": len(rows)}

    if action_id != "chat":
        return {"ok": False, "error": "未知操作"}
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
