"""Google Gemini API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

参考文档：https://ai.google.dev/api

协议：GET {base}/models?key=<API_KEY>（密钥走 query 参数）。
注意：密钥在 URL 中，异常兜底（guarded）只暴露异常类型名，避免泄漏。
"""
from __future__ import annotations

from typing import Optional

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, json_any, make_client
from llm_common import make_quota_probe
from llm_protocols import (
    chat_completion,
    chat_completion_stream,
    model_items,
)

NAME = "Google Gemini"
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
PROTOCOL = "gemini"

# Key 已被 Google 吊销/停用（通常是泄漏上报或过期），消息里的特征词。
_INVALID_KEY_HINTS = (
    "reported as leaked",
    "api key expired",
    "api key not valid",
)

# 这些 reason 表示 Key 本身被 Google 识别，只是项目未启用 / 权限或来源受限 ——
# 不是「密钥无效」，统一判 restricted（有效但受限）。
_RESTRICTED_KEY_REASONS = {
    "SERVICE_DISABLED",
    "CONSUMER_SUSPENDED",
    "ACCESS_DENIED",
    "PERMISSION_DENIED",
    "API_KEY_SERVICE_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED",
    "API_KEY_IP_ADDRESS_BLOCKED",
    "API_KEY_ANDROID_APP_BLOCKED",
    "API_KEY_IOS_APP_BLOCKED",
}

# 受限消息括号里允许展示的具体 reason（其余一律归 OTHER）。
_DISPLAY_RESTRICTED_REASONS = (
    "CONSUMER_SUSPENDED",
    "API_KEY_SERVICE_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED",
    "SERVICE_DISABLED",
)

# 原生 /v1beta/models 在部分受限 Key 上只回泛化的 ACCESS_DENIED；具体根因在
# OpenAI 兼容端点 /v1beta/openai/models 的 details[].reason 中。仅在 403 restricted
# 且原生原因无法落到具体值时做一次 best-effort 补充探测，失败/超时回退 OTHER。
_REASON_PROBE_TIMEOUT = 5.0

# 余额不可用时的可选校验（设置页开关，默认关闭）：发送最小对话请求判断账户状态
quota_probe = make_quota_probe(DEFAULT_BASE_URL, "gemini")

# 模型名里出现这些词 → 不是纯文本对话模型（embedding / TTS / 图像 / 实时语音等），
# 不进入「简单对话」下拉。`generateContent` 只能过滤掉一部分：image/tts/omni 等模型
# 也声明了 generateContent，但请求文本时要么 400（需要 AUDIO/IMAGE 模态），要么只走
# Interactions API（antigravity / deep-research / omni），实测均不可用于纯文本对话。
_NON_TEXT_HINTS = (
    "embed", "rerank", "aqa", "tts", "lyria", "transcribe", "robotics",
    "omni", "antigravity", "deep-research", "computer-use",
    "image", "imagen", "banana", "veo", "sora",
)

# 默认模型优先级：稳定的 `*-latest` 别名优先（跨项目可用性最好），然后才是版本化 flash、pro。
_MODEL_PRIORITY = (
    ("flash-lite-latest", 0),
    ("flash-latest", 1),
    ("flash-lite", 2),
    ("flash", 3),
    ("pro-latest", 4),
    ("pro", 5),
    ("gemma", 6),
)

# 模型层面的失败（换一个模型可能就好了），用于「默认模型」的候选回退。
_MODEL_LEVEL_HINTS = (
    "HTTP 4", "HTTP 5",
    "Interactions API", "no longer available", "退役", "模态", "免费层",
)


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


def _org_info(payload) -> Optional[dict]:
    """从响应中提取组织信息（Gemini 通常无此字段，保持与其它协议一致的输出）。"""
    if not isinstance(payload, dict):
        return None
    info = {}
    for key in ("organization", "org_id"):
        if payload.get(key):
            info[key] = payload[key]
    return info or None


def _collect_strings(value) -> list[str]:
    """递归收集解析后 JSON 结构中的所有字符串值（对象 / 数组 / 顶层字符串）。"""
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


# details[].reason 里已知值的优先顺序（多份 details 时优先取更具体的根因）。
_REASON_PRIORITY = (
    "API_KEY_INVALID",
    "UNAUTHENTICATED",
    "SERVICE_DISABLED",
    "CONSUMER_SUSPENDED",
    "API_KEY_SERVICE_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED",
    "ACCESS_DENIED",
    "PERMISSION_DENIED",
    "API_KEY_IP_ADDRESS_BLOCKED",
    "API_KEY_ANDROID_APP_BLOCKED",
    "API_KEY_IOS_APP_BLOCKED",
)


def _normalize_code(value) -> str:
    """把错误码/状态统一成去空白大写串；非字符串或空串返回空串。"""
    if isinstance(value, str) and value.strip():
        return value.strip().upper()
    return ""


def _iter_detail_reasons(value):
    """递归收集 payload 中所有 ``details[].reason``（兼容顶层与嵌套 details）。"""
    if isinstance(value, dict):
        details = value.get("details")
        if isinstance(details, list):
            items = details
        elif isinstance(details, dict):
            items = [details]
        else:
            items = []
        for item in items:
            if isinstance(item, dict):
                reason = _normalize_code(item.get("reason"))
                if reason:
                    yield reason
        for key, child in value.items():
            if key != "details":
                yield from _iter_detail_reasons(child)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_detail_reasons(item)


def _first_error_status(value) -> str:
    """提取错误 status；优先嵌套的 error.status，再回退当前层 status。"""
    if isinstance(value, dict):
        nested = value.get("error")
        if isinstance(nested, dict):
            status = _first_error_status(nested)
            if status:
                return status
        status = _normalize_code(value.get("status"))
        if status:
            return status
    elif isinstance(value, list):
        for item in value:
            status = _first_error_status(item)
            if status:
                return status
    return ""


def _google_error(payload) -> tuple[str, str]:
    """从 Google 错误响应中提取 ``(status, reason)``。

    相关字段通常位于 ``error.status`` 与 ``error.details[].reason``；兼容顶层/嵌套
    details 与大小写不一致的上游返回。"""
    if not isinstance(payload, dict):
        return "", ""
    status = _first_error_status(payload)
    reasons = list(_iter_detail_reasons(payload))
    reason = ""
    if reasons:
        for candidate in _REASON_PRIORITY:
            if candidate in reasons:
                reason = candidate
                break
        if not reason:
            reason = reasons[0]
    return status, reason


def _display_reason(reason: str) -> str:
    """把上游 reason 映射为受限消息括号内允许的 5 种展示值之一。"""
    normalized = _normalize_code(reason)
    if normalized in _DISPLAY_RESTRICTED_REASONS:
        return normalized
    return "OTHER"


def _openai_compat_models_url(base_url: str) -> str:
    """由原生 Gemini Base URL 推出 OpenAI 兼容端点的 /models 地址。"""
    root = base_url.rstrip("/")
    if root.endswith("/openai"):
        return root + "/models"
    return root + "/openai/models"


def _refine_restricted_reason(base_url: str, api_key: str) -> str:
    """403 restricted 时 best-effort 从 OpenAI 兼容端点拿具体受限原因。

    仅接受 403 响应且 reason 属于允许展示的具体值；任何网络/TLS/解析失败、超时或
    非 403 一律返回空串，由调用方回退 OTHER，不影响原有 restricted 结论。
    """
    url = _openai_compat_models_url(base_url)
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        try:
            client_cm = make_client(request_timeout=_REASON_PROBE_TIMEOUT)
        except TypeError:
            # 兼容不接受 request_timeout 的测试桩 / 旧客户端封装
            client_cm = make_client()
        with client_cm as client:
            resp = client.get(url, headers=headers)
    except Exception:  # noqa: BLE001 - 补充探测失败不影响验证结论
        return ""
    if getattr(resp, "status_code", None) != 403:
        return ""
    try:
        _, reason = _google_error(json_any(resp))
    except Exception:  # noqa: BLE001
        return ""
    return reason if reason in _DISPLAY_RESTRICTED_REASONS else ""


def _models_success(payload) -> bool:
    """`/models` 的预期成功结构：含 ``models``（或兼容的 ``data``）列表。"""
    if not isinstance(payload, dict):
        return False
    return (isinstance(payload.get("models"), list)
            or isinstance(payload.get("data"), list))


def _probe(base_url: str, api_key: str) -> VerifyResult:
    url = base_url.rstrip("/") + "/models"
    with make_client() as client:
        resp = client.get(url, params={"key": api_key})
    status = resp.status_code
    payload = json_any(resp)
    snippet = body_snippet(resp)
    # 5xx 是服务端故障：不能据此判 valid 或 invalid。
    if 500 <= status <= 599:
        message = f"服务端故障 (HTTP {status})"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    if status == 200:
        # 200 不等于成功：HTML / `{}` / 业务错误信封都不能判 valid。
        if not _models_success(payload):
            message = "验证端点返回了非预期内容（HTTP 200，缺少 models/data 列表）"
            if snippet:
                message = f"{message}: {snippet}"
            return VerifyResult(status="error", message=message)
        return VerifyResult(
            status="valid",
            message="凭证有效",
            account_info=_org_info(payload),
        )

    # 400/403 不统一判为无效：先看是否是 Key 被吊销（invalid），再看是否只是
    # 项目/权限/来源受限（restricted，Key 本身有效），其余保留 error。
    err_status, reason = _google_error(payload)
    # 已解析 JSON（对象 / 数组 / 顶层字符串）逐字符串值独立匹配，覆盖 Unicode 转义；
    # 非 JSON 正文才回退原始 snippet。
    texts = ([text.lower() for text in _collect_strings(payload)]
             if isinstance(payload, (dict, list, str)) else [snippet.lower()])
    signal = reason or err_status
    # 401 也是 Google 契约里的「凭据无效」，但必须由结构化错误信封给出明确证据
    # （status=UNAUTHENTICATED / reason=API_KEY_INVALID / 点名 API Key 的固定文案）：
    # WAF / 代理返回的 HTML 401、空 401 或只有泛化文案的 JSON 401 不能判 invalid。
    # error.status 与 details[].reason 都要看：reason 可能是更细的 ACCOUNT_STATE_INVALID，
    # 不能让它遮蔽 status=UNAUTHENTICATED。
    if (reason == "API_KEY_INVALID"
            or err_status == "UNAUTHENTICATED"
            or signal == "UNAUTHENTICATED"
            or any(hint in text for text in texts for hint in _INVALID_KEY_HINTS)):
        return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")

    # 429 说明 Key 已被识别，只是触发限流，无法确认完整权限 → restricted。
    if status == 429:
        return VerifyResult(
            status="restricted",
            message="触发限流 (HTTP 429)，未能确认凭证权限，请稍后重试",
        )

    if status == 403 and signal in _RESTRICTED_KEY_REASONS:
        display_reason = _display_reason(signal)
        if display_reason == "OTHER":
            refined = _refine_restricted_reason(base_url, api_key)
            if refined:
                display_reason = refined
        if display_reason == "SERVICE_DISABLED":
            return VerifyResult(
                status="restricted",
                message="Key 有效，但项目未启用 Gemini API（SERVICE_DISABLED）；"
                        "请在 Google Cloud 控制台启用 Generative Language API",
            )
        if display_reason in ("API_KEY_SERVICE_BLOCKED", "API_KEY_HTTP_REFERRER_BLOCKED"):
            return VerifyResult(
                status="restricted",
                message=f"API Key 有效，但被 API 限制禁止调用 Gemini API（{display_reason}）；"
                        "请检查 Key 的 API 限制或项目是否已启用 Generative Language API",
            )
        return VerifyResult(
            status="restricted",
            message=f"Key 有效，但权限被拒绝/项目受限（{display_reason}）",
        )

    if err_status == "FAILED_PRECONDITION" or any(
            "location is not supported" in text for text in texts):
        return VerifyResult(
            status="error",
            message=f"出口地区不被 Gemini 支持，未能确认凭证状态（{snippet}）",
        )
    # 其他 403、5xx 及未知 400 保留 Google 返回原因，状态设为 error。
    message = f"无法确认凭证状态 (HTTP {status})"
    if err_status or reason:
        message += f" [{reason or err_status}]"
    return VerifyResult(status="error", message=f"{message}: {snippet}" if snippet else message)


def _verify(data: dict) -> VerifyResult:
    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return VerifyResult(status="error", message=f"厂商「{NAME}」需要填写 Base URL")

    return _probe(base_url, api_key)


@guarded
def verify(data: dict) -> VerifyResult:
    """验证 API Key 是否有效。保证不抛出异常。"""
    return _verify(data or {})


def _is_text_chat_model(item: dict) -> bool:
    """该模型是否可能用于纯文本 generateContent（静态过滤，不等于项目级一定有权限）。"""
    methods = item.get("supportedGenerationMethods") or []
    if "generateContent" not in methods:
        return False
    name = str(item.get("name") or "").lower()
    return not any(hint in name for hint in _NON_TEXT_HINTS)


def _model_rank(name: str) -> int:
    lowered = name.lower()
    for hint, rank in _MODEL_PRIORITY:
        if hint in lowered:
            return rank
    return 9


def _ordered_models(names) -> list:
    return sorted(set(names), key=lambda name: (_model_rank(name), name))


def list_models(data: dict, force: bool = False) -> list:
    """获取可用于文本对话的模型（供「简单对话」选择与默认模型）。

    - 读 `/models` 的**原始条目**（已分页），保留 `supportedGenerationMethods`；
    - 过滤非文本族（embedding / TTS / image / omni / antigravity / deep-research 等）；
    - **按默认模型优先级排序**：`*-flash-lite-latest` / `*-flash-latest` 在首位，
      避免 `sorted()` 把 antigravity 这类模型排到默认位置。
    """
    data = data or {}
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    items = model_items("gemini", base_url, (data.get("api_key") or "").strip(), force)
    names = []
    for item in items:
        if not _is_text_chat_model(item):
            continue
        name = str(item.get("name") or "")
        if name.startswith("models/"):
            name = name[len("models/"):]
        if name:
            names.append(name)
    return _ordered_models(names)


def _chat_candidates(data: dict, requested: str) -> list:
    """本次对话要尝试的模型：用户明确选择时只用它；否则取默认排序前几个。"""
    requested = str(requested or "").strip()
    if requested:
        return [requested]
    return list_models(data)[:4]


def _is_model_level_error(message: str) -> bool:
    return any(hint in (message or "") for hint in _MODEL_LEVEL_HINTS)


# ── 可选操作：简单对话 ──────────────────────────────────


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 API Key 时才提供简单对话）。"""
    if not (data or {}).get("api_key"):
        return []
    return [{"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：简单对话（Gemini generateContent）。"""
    if action_id != "chat":
        return {"ok": False, "error": "未知操作"}
    data = data or {}
    params = params or {}
    requested = str(params.get("model") or "").strip()
    candidates = _chat_candidates(data, requested)
    if not candidates:
        return {"ok": False, "error": "无法确定模型：请先选择模型（自动获取模型列表失败）"}
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    api_key = (data.get("api_key") or "").strip()
    last = None
    for model in candidates:
        result = chat_completion(
            base_url, api_key, model, params.get("messages") or [], protocol="gemini")
        if result.get("ok"):
            return result
        last = result
        # 用户明确选定的模型不做静默替换；默认模型的「模型层面失败」才换下一个。
        if requested or not _is_model_level_error(str(result.get("error") or "")):
            return result
    return last or {"ok": False, "error": "没有可用模型"}


def stream_action(action_id: str, params: dict, data: dict, on_delta) -> dict:
    """流式执行操作：简单对话（每段文本调用 on_delta(text)）。"""
    if action_id != "chat":
        return {"ok": False, "error": "未知操作"}
    data = data or {}
    params = params or {}
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return {"ok": False, "error": "需要填写 Base URL"}
    requested = str(params.get("model") or "").strip()
    candidates = _chat_candidates(data, requested)
    if not candidates:
        return {"ok": False, "error": "无法确定模型：请先选择模型（自动获取模型列表失败）"}
    api_key = (data.get("api_key") or "").strip()
    last = None
    for model in candidates:
        emitted = {"count": 0}

        def _delta(text, _emit=on_delta, _state=emitted):
            _state["count"] += 1
            _emit(text)

        result = chat_completion_stream(
            base_url, api_key, model, params.get("messages") or [],
            protocol="gemini", on_delta=_delta,
        )
        if result.get("ok"):
            return result
        last = result
        # 已经吐出过内容是中途失败，不能换模型重来（会重复）；用户明确选择也不替换。
        if requested or emitted["count"] or not _is_model_level_error(str(result.get("error") or "")):
            return result
    return last or {"ok": False, "error": "没有可用模型"}


def get_display_summary(data: dict) -> str:
    """凭据列表中的简短展示文本。"""
    data = data or {}
    base_url = data.get("base_url") or DEFAULT_BASE_URL
    return f"{NAME} | {base_url}"
