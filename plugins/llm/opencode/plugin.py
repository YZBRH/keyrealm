"""OpenCode Console（原 OpenCode Zen）API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

参考文档：
- https://opencode.ai/docs/console/api/（API Overview / API keys）
- https://opencode.ai/docs/console/api/inference（Inference API 与错误语义）
- https://opencode.ai/docs/console/api/models（模型列表 API）
- https://opencode.ai/docs/console/go（Go 端点、x-opencode-session 与用量接口）
- https://opencode.ai/docs/console/harnesses（Base URLs / Sessions）

认证：``Authorization: Bearer oc_sk_...``（Console API 也支持 ``oc_at_...`` / 旧 ``sk-...``）。

验证：对配置的 OpenAI 兼容 Base URL 调用 ``GET {base}/models``（按量付费默认
``https://opencode.ai/inference/openai/v1``，Go 为 ``https://opencode.ai/inference/go/openai/v1``，
旧版 Zen 为 ``https://opencode.ai/zen/v1``）。无 Key 也能列表，但带无效 Key 会明确返回 401
（``authentication_error`` / ``Invalid credential``），因此带 Key 的 200 模型列表可判有效。

附加信息（best-effort，失败不影响验证结论）：
- ``GET {origin}/console/api/v2/me``：工作区、凭据类型、有效角色与 scopes；
- ``GET {origin}/inference/go/v1/usage``：Go 订阅的 5 小时 / 周 / 月用量百分比（未订阅时 403）。

Go 对话端点要求 ``x-opencode-session`` 请求头，插件会自动发送：优先取凭据的
``session`` 字段，其次取额外请求头里的同名头，留空则按 API Key 派生稳定会话 ID。

简单对话复用共享的 ``chat_completion`` / ``chat_completion_stream``（OpenAI 协议）。
"""
from __future__ import annotations

import hashlib
from typing import Any, Optional
from urllib.parse import quote, quote_plus, urlsplit

from backend.plugin_sdk import (
    VerifyResult,
    guarded,
    make_client,
    mask_secret,
    safe_json,
)
from llm_common import probe_model, probe_requested
from llm_protocols import (
    chat_completion,
    chat_completion_stream,
    fetch_models,
    probe_model_candidates,
    probe_openai_chat,
    probe_openai_models,
    resolve_chat_model,
)

NAME = "OpenCode Console"
DEFAULT_BASE_URL = "https://opencode.ai/inference/openai/v1"
PROTOCOL = "openai"
USER_AGENT = "Keyrealm"
CONSOLE_ME_PATH = "/console/api/v2/me"
GO_USAGE_PATH = "/inference/go/v1/usage"
SESSION_HEADER = "x-opencode-session"
SESSION_PREFIX = "ses_"


def _field(data: dict, key: str) -> str:
    value = (data or {}).get(key)
    return "" if value is None else str(value).strip()


def _base_url(data: dict) -> str:
    return (_field(data, "base_url") or DEFAULT_BASE_URL).rstrip("/")


def _valid_base_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _origin(base_url: str) -> str:
    """Base URL 的站点根（``scheme://host[:port]``），用于拼接 Console 附加接口。"""
    try:
        parts = urlsplit(base_url or "")
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _redact(text: str, secret: str) -> str:
    """把正文里回显的 API Key（含 URL 编码形态）替换为脱敏展示。"""
    text = text or ""
    if not secret:
        return text
    masked = mask_secret(secret)
    needles = {secret, quote(secret, safe=""), quote_plus(secret)}
    for needle in needles:
        if needle:
            text = text.replace(needle, masked)
    return text


def _extra_headers(data: dict) -> dict[str, str]:
    """解析「额外请求头」：每行 ``Header: value``，忽略空行与以 # 开头的注释。"""
    raw = str((data or {}).get("extra_headers") or "")
    headers: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key:
            headers[key] = value.strip()
    return headers


def _default_session(api_key: str) -> str:
    """按 API Key 派生稳定会话 ID（不可逆；Go 要求 x-opencode-session）。"""
    digest = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:24]
    return f"{SESSION_PREFIX}{digest}"


def _request_headers(data: dict, api_key: str) -> dict[str, str]:
    """构造请求头：额外头 + User-Agent + 会话 ID + Accept + Authorization。

    协议必需的 Authorization 始终由 API Key 字段写入；会话 ID 优先取 ``session`` 字段，
    其次保留额外头里已有的 ``x-opencode-session``，都没有则用按 Key 派生的稳定值。
    """
    headers = dict(_extra_headers(data))

    def put(name: str, value: str) -> None:
        for existing in list(headers):
            if existing.lower() == name.lower():
                del headers[existing]
        headers[name] = value

    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = USER_AGENT

    explicit_session = _field(data, "session")
    existing_session = next(
        (value for key, value in headers.items() if key.lower() == SESSION_HEADER),
        "",
    )
    if explicit_session:
        put(SESSION_HEADER, explicit_session)
    elif existing_session:
        put(SESSION_HEADER, existing_session)
    else:
        put(SESSION_HEADER, _default_session(api_key))

    put("Accept", "application/json")
    put("Authorization", f"Bearer {api_key}")
    return headers


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]
    errors: list[str] = []
    if not _field(data, "api_key"):
        errors.append("API Key 不能为空")
    base_url = _field(data, "base_url")
    if base_url and not _valid_base_url(base_url):
        errors.append("Base URL 需为 http:// 或 https:// 开头的有效地址")
    return errors


# ── 附加信息（best-effort）─────────────────────────────────

def _me_success(payload: Any) -> bool:
    """``GET /console/api/v2/me`` 的预期成功结构。

    HTML / ``{}`` / 业务错误信封缺少 workspace / credential / role / scopes，不能当成功。
    """
    if not isinstance(payload, dict):
        return False
    workspace = payload.get("workspace")
    credential = payload.get("credential")
    role = payload.get("effective_role")
    scopes = payload.get("scopes")
    return (
        isinstance(workspace, dict)
        and bool(str(workspace.get("id") or "").strip())
        and isinstance(credential, dict)
        and bool(str(credential.get("kind") or "").strip())
        and isinstance(role, str)
        and bool(role.strip())
        and isinstance(scopes, list)
    )


def _profile_info(payload: dict) -> dict[str, Any]:
    """从 ``/me`` 响应提取非敏感展示字段（工作区 / 邮箱 / 凭据类型 / scopes）。"""
    info: dict[str, Any] = {}
    workspace = payload.get("workspace") if isinstance(payload, dict) else None
    if isinstance(workspace, dict):
        name = str(workspace.get("name") or workspace.get("id") or "").strip()
        if name:
            info["organization"] = name
    credential = payload.get("credential") if isinstance(payload, dict) else None
    if isinstance(credential, dict):
        user = credential.get("user")
        if isinstance(user, dict):
            email = str(user.get("email") or "").strip()
            if email:
                info["email"] = email
        kind = str(credential.get("kind") or "").strip()
        if kind:
            labels = {
                "personal_key": "个人 API Key",
                "service_account": "服务账号 Key",
                "service_key": "服务账号 Key",
                "access_token": "访问令牌",
                "browser_session": "浏览器会话",
            }
            info["account_type"] = labels.get(kind, kind)
    scopes = payload.get("scopes") if isinstance(payload, dict) else None
    if isinstance(scopes, list):
        joined = ", ".join(str(s).strip() for s in scopes if str(s).strip())
        info["scopes"] = joined or "无"
    return info


def _fetch_profile(base_url: str, headers: dict) -> Optional[dict]:
    """查询 Console 当前凭据/工作区（best-effort）；非 200 或形状不符返回 None。"""
    origin = _origin(base_url)
    if not origin:
        return None
    try:
        with make_client() as client:
            resp = client.get(origin + CONSOLE_ME_PATH, headers=headers)
        if resp.status_code != 200:
            return None
        payload = safe_json(resp)
        return payload if _me_success(payload) else None
    except Exception:  # noqa: BLE001 - 附加信息失败不影响验证结论
        return None


def _go_usage_info(payload: Any) -> Optional[dict]:
    """解析 ``GET /inference/go/v1/usage``：5 小时 / 周 / 月用量百分比。"""
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    labels = (("rolling", "5 小时"), ("weekly", "本周"), ("monthly", "本月"))
    parts: list[str] = []
    for key, label in labels:
        meter = usage.get(key)
        if not isinstance(meter, dict):
            continue
        percent = meter.get("percent")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)):
            continue
        pct = round(float(percent))
        if pct < 0 or pct > 100:
            continue
        suffix = "（已限流）" if str(meter.get("status") or "").strip().lower() == "rate-limited" else ""
        parts.append(f"{label} {pct}%{suffix}")
    if not parts:
        return None
    return {"plan": "OpenCode Go", "usage_label": "Go 用量：" + " · ".join(parts)}


def _fetch_go_usage(base_url: str, headers: dict) -> Optional[dict]:
    """查询 Go 订阅用量（best-effort）；未订阅（403）或失败返回 None。"""
    origin = _origin(base_url)
    if not origin:
        return None
    try:
        with make_client() as client:
            resp = client.get(origin + GO_USAGE_PATH, headers=headers)
        if resp.status_code != 200:
            return None
        return _go_usage_info(safe_json(resp))
    except Exception:  # noqa: BLE001 - 附加信息失败不影响验证结论
        return None


def _merge_info(result: VerifyResult, profile: Optional[dict], usage: Optional[dict]) -> None:
    info = dict(result.account_info or {})
    if profile:
        info.update(_profile_info(profile))
    if usage:
        info.update(usage)
    result.account_info = info or None


def _verify(data: dict) -> VerifyResult:
    api_key = _field(data, "api_key")
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = _base_url(data)
    if not _valid_base_url(base_url):
        return VerifyResult(
            status="error",
            message="Base URL 格式无效（需以 http:// 或 https:// 开头）",
        )

    headers = _request_headers(data, api_key)
    result = probe_openai_models(base_url, api_key, headers)
    message = result.message or ""

    # 有效但缺少 models:read 的 Custom Key 会得到 403 missing_scope；/me 对任意有效 Key 开放，
    # 用它补做一次鉴权确认，避免把「权限不足」误报成无法确认。
    profile: Optional[dict] = None
    if result.status == "error" and "HTTP 403" in message and "missing_scope" in message:
        profile = _fetch_profile(base_url, headers)
        if profile:
            result = VerifyResult(
                status="valid",
                message="凭证有效（Key 缺少 models:read 权限，无法列出模型）",
                account_info=_profile_info(profile) or None,
            )

    if result.status == "valid":
        if profile is None:
            profile = _fetch_profile(base_url, headers)
        usage = _fetch_go_usage(base_url, headers)
        _merge_info(result, profile, usage)

    result.message = _redact(result.message or "", api_key)
    if isinstance(result.account_info, dict):
        result.account_info = {
            key: (_redact(value, api_key) if isinstance(value, str) else value)
            for key, value in result.account_info.items()
        }
    return result


@guarded
def verify(data: dict) -> VerifyResult:
    """验证 API Key 是否有效。保证不抛出异常。"""
    return _verify(data or {})


def list_models(data: dict, force: bool = False) -> list:
    """获取该厂商可用模型列表（供「简单对话」选择模型）。"""
    data = data or {}
    api_key = _field(data, "api_key")
    base_url = _base_url(data)
    return fetch_models(PROTOCOL, base_url, api_key, force,
                        extra_headers=_request_headers(data, api_key))


# ── 欠费 / 可用性探测（probe_chat，默认关闭）───────────────

def _probe_candidates(data: dict, base_url: str, api_key: str,
                      headers: dict) -> list[str]:
    preferred = probe_model(data)
    if preferred:
        return [preferred]
    try:
        names = probe_model_candidates(base_url, api_key, PROTOCOL,
                                       extra_headers=headers)
    except Exception:  # noqa: BLE001 - 取清单失败按无候选处理
        names = []
    if not names:
        names = list_models(data)
    # free 款在其他客户端容易直接撞限额（429 / 403）；付费款优先试，free 款垫底。
    ordered = ([m for m in names if "free" not in str(m).lower()]
               + [m for m in names if "free" in str(m).lower()])
    seen: set[str] = set()
    out: list[str] = []
    for name in ordered:
        text = str(name or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out[:5]


def _chat_probe_verdict(result: VerifyResult, model: str) -> tuple[str, dict]:
    """把一次 ``probe_openai_chat`` 结果映射为 quota_probe 契约里的动作与返回值。"""
    msg = result.message or ""
    lowered = msg.lower()
    if result.status == "valid":
        if "欠费" in msg or "额度" in msg or "http 402" in lowered:
            return "done", {
                "account_info": {"chat_probe": "欠费"},
                "message": "凭证有效，但账户欠费或无可用额度（已用最小对话实测）",
            }
        if "http 429" in lowered or "限流" in msg or "速率限制" in msg:
            return "next", {"error": f"{model}（{msg[:80]}）"}
        return "done", {"account_info": {"chat_probe": "可用"}}
    if result.status == "invalid":
        return "done", {
            "status": "invalid",
            "account_info": {"chat_probe": "鉴权失败"},
            "message": f"对话接口实测鉴权失败（模型「{model}」）：{msg}",
        }
    if result.status == "restricted":
        return "next", {"error": f"{model}（{msg[:80]}）"}
    # error：模型不存在 / 未开通 → 换下一个；其余（5xx / 网关故障）直接如实报不可用。
    if ("http 400" in lowered or "http 404" in lowered or "http 405" in lowered
            or "model" in lowered):
        return "next", {"error": f"{model}（{msg[:80]}）"}
    return "done", {
        "status": "error",
        "account_info": {"chat_probe": "不可用"},
        "message": f"验证通过但对话接口实测不可用（模型「{model}」）：{msg}",
    }


def quota_probe(data: dict) -> Optional[dict]:
    """验证通过且未查到 Go 用量时的可选最小对话探测（凭据字段 ``probe_chat``，默认关）。"""
    data = data or {}
    if not probe_requested(data):
        return None
    api_key = _field(data, "api_key")
    base_url = _base_url(data)
    if not api_key or not _valid_base_url(base_url):
        return None
    headers = _request_headers(data, api_key)
    candidates = _probe_candidates(data, base_url, api_key, headers)
    if not candidates:
        return {"account_info": {"chat_probe": "异常"}}
    last_error = ""
    for model in candidates:
        result = probe_openai_chat(base_url, api_key, model, extra_headers=headers)
        action, payload = _chat_probe_verdict(result, model)
        if action == "done":
            return payload
        last_error = str(payload.get("error") or last_error)
    if last_error:
        return {
            "account_info": {"chat_probe": "异常"},
            "message": f"凭证有效，但对话探测不可用（{last_error}）",
        }
    return {"account_info": {"chat_probe": "异常"}}


# ── 可选操作：简单对话 ──────────────────────────────────


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 API Key 时才提供简单对话）。"""
    if not (data or {}).get("api_key"):
        return []
    return [{"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]


def _sanitize_result(result: Any, api_key: str) -> Any:
    if isinstance(result, dict):
        for key in ("error", "output"):
            if isinstance(result.get(key), str):
                result[key] = _redact(result[key], api_key)
    return result


def _chat_inputs(data: dict, params: dict) -> tuple[Optional[dict], Optional[str]]:
    """校验对话参数并解析模型；失败返回 ``(None, 错误文本)``。"""
    api_key = _field(data, "api_key")
    if not api_key:
        return None, "缺少 API Key"
    base_url = _base_url(data)
    if not _valid_base_url(base_url):
        return None, "Base URL 格式无效（需以 http:// 或 https:// 开头）"
    params = params or {}
    model = resolve_chat_model(params.get("model"), lambda: list_models(data))
    if not model:
        return None, "无法确定模型：请先选择模型（自动获取模型列表失败）"
    return {
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "messages": params.get("messages") or [],
        "headers": _request_headers(data, api_key),
    }, None


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：简单对话。"""
    if action_id != "chat":
        return {"ok": False, "error": "未知操作"}
    data = data or {}
    kwargs, error = _chat_inputs(data, params or {})
    if error:
        return {"ok": False, "error": error}
    result = chat_completion(
        kwargs["base_url"],
        kwargs["api_key"],
        kwargs["model"],
        kwargs["messages"],
        protocol=PROTOCOL,
        extra_headers=kwargs["headers"],
    )
    return _sanitize_result(result, kwargs["api_key"])


def stream_action(action_id: str, params: dict, data: dict, on_delta) -> dict:
    """流式执行操作：简单对话（每段文本调用 on_delta(text)）。"""
    if action_id != "chat":
        return {"ok": False, "error": "未知操作"}
    data = data or {}
    kwargs, error = _chat_inputs(data, params or {})
    if error:
        return {"ok": False, "error": error}
    result = chat_completion_stream(
        kwargs["base_url"],
        kwargs["api_key"],
        kwargs["model"],
        kwargs["messages"],
        protocol=PROTOCOL,
        on_delta=on_delta,
        extra_headers=kwargs["headers"],
    )
    return _sanitize_result(result, kwargs["api_key"])


def get_display_summary(data: dict) -> str:
    """凭据列表中的简短展示文本。"""
    data = data or {}
    return f"{NAME} | {_base_url(data)}"
