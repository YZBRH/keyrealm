"""LLM 协议级工具模块（供各厂商子插件复用）。

不放最底层工具（那些在 llm_common.py），只放**协议级、跨厂商完全相同**的能力：

- 校验探针：`probe_openai_models` / `probe_anthropic_models` / `probe_openai_chat`
  （统一经 `_request_with_retry` 发请求：上游 5xx 退避重试，避免把偶发故障误判为失败）
- 简单对话：`chat_completion`（openai / anthropic / gemini 三种协议）
- 欠费探测：`quota_chat_probe`（通用实现）、`is_insufficient_balance`（关键字判定，
  供自建 `quota_probe` 的插件复用）

厂商的默认地址、模型名、余额端点与解析等专属逻辑仍写在各
plugins/llm/<厂商>/plugin.py 内。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import ssl
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from backend.plugin_sdk import VerifyResult, body_snippet, json_any, log, make_client, safe_json, timeout

# 欠费/余额不足判定关键字（出现在错误正文中）
_INSUFFICIENT_BALANCE_KEYWORDS = (
    "余额不足",
    "充值",
    "欠费",
    "insufficient",
    "no balance",
    "out of balance",
    "1113",  # 智谱错误码：余额不足
    # ── 阿里云百炼：官方错误码表 help.aliyun.com/zh/model-studio/error-code ──
    # 400 Arrearage（响应原文）：{"type":"Arrearage","code":"Arrearage",
    #   "message":"Access denied, please make sure your account is in good standing.
    #    For details, see: …/error-code#overdue-payment"}
    "arrearage",
    "overdue",            # PrepaidBillOverdue / PostpaidBillOverdue
    "out_of_service",     # isv.OUT_OF_SERVICE：余额不足导致服务被暂停
    "freetieronly",       # AllocationQuota.FreeTierOnly：免费额度用尽，需认证并充值
    "budgetlimitexceeded",  # 预算管理额度用尽且开启「达预算即停」
    # ── 月之暗面 Moonshot：欠费/停用/额度不足**统一是 HTTP 429**，必须靠 error.type 区分 ──
    # `exceeded_current_quota_error`（账户欠费或已停用 / token 额度不足）
    # 同状态码的干扰项：`rate_limit_reached_error`（并发限流）、`engine_overloaded_error`
    # （节点过载，充值也不解决）——这两个**不含**下面这个词，所以不会误判。
    "exceeded_current_quota_error",
)

# **限流类关键字：必须先排除，再看欠费。**
# 阿里云百炼的限流码是 `429 Throttling.AllocationQuota`，而它同一页里另有
# `insufficient_quota` 字样 —— 只按 `insufficient` 匹配，会把「TPS/TPM 被限流」
# 误报成「账户欠费」，把用户往充值的错误方向引。命中限流一律不算欠费。
_THROTTLING_KEYWORDS = (
    "throttl",             # 百炼 Throttling.AllocationQuota
    "rate limit",
    "ratelimit",
    "too many requests",   # HTTP 429 的标准短语
)

# 「Key 有效、但该分组没有订阅/套餐」——不是密钥被拒。常见于中转站 403。
_SUBSCRIPTION_KEYWORDS = (
    "subscription_not_found",
    "no active subscription",
    "subscription not found",
    "no subscription",
    "无可用订阅",
    "订阅不存在",
    "无订阅",
    # 智谱 GLM Coding Plan：Anthropic 端点没有套餐时返回 429 code 1309，
    # 原文「您的 GLM Coding Plan 套餐已到期，暂无法使用」；不能按「限流」处理。
    "coding plan",
    "套餐已到期",
    "套餐到期",
    "套餐已过期",
    "不存在coding plan",
)

# 「Key 被识别、但账号需完成实名认证才能使用」——restricted（有效但受限），不是密钥被拒。
# 实测硅基流动 403：{"data":null,"message":"Access denied: please complete identity
# verification before trying again."}（未实名账号调 API 一律如此）；国内厂商普遍用
# 「实名」表述，同一含义统一归 restricted。
_IDENTITY_VERIFICATION_KEYWORDS = (
    "identity verification",
    "identity_verification",
    "real-name verification",
    "实名认证",
    "需实名",
    "请完成实名",
)


def is_identity_verification_required(text: str) -> bool:
    """文本是否表示「账号需完成实名认证后才能使用」。

    这类 403 与「密钥无效」必须分开：Key 已被服务端识别并接受，只是账号层面的
    限制——判成 invalid 会让人去重发 Key，实际该去平台完成实名认证。
    """
    lowered = (text or "").lower()
    return any(kw in lowered for kw in _IDENTITY_VERIFICATION_KEYWORDS)


def _anthropic_root(base_url: str) -> str:
    """Anthropic 协议的站点根：``/v1/messages`` 由本模块自己拼，Base URL 自带 ``/v1`` 要去掉。

    各插件默认值不统一——Anthropic 官方是 ``…/v1``，智谱 Anthropic 端点是
    ``…/api/anthropic``；不做归一就会拼出 ``…/v1/v1/messages``。
    """
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3].rstrip("/")
    return root


# ── 简单对话 ─────────────────────────────────────────────

def _is_integer_zero(value) -> bool:
    """业务码是否为**整数** 0（排除 bool 与 float；Python 里 ``False == 0``）。"""
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


# Gemini 的 400/404/429 里混着多种「模型层面不可用」的情况：项目退役、仅 Interactions API、
# TTS 需要音频输出、免费层该模型配额为 0。统一成「鉴权或请求错误」会误导用户去查 Key。
def _gemini_error_hint(status: int, payload, text: str) -> str:
    err = payload.get("error") if isinstance(payload, dict) else None
    message = str((err or {}).get("message") or "") if isinstance(err, dict) else ""
    fields = (message.lower(), (text or "").lower())

    def _has(phrase: str) -> bool:
        return any(phrase in field for field in fields)

    if status == 404 and _has("no longer available to new users"):
        return "该模型已对当前项目退役（no longer available to new users）；请换一个模型"
    if status == 400 and _has("only supports interactions api"):
        return "该模型不支持 generateContent（仅 Interactions API）；请换一个模型"
    if status == 400 and _has("requested combination of response modalities"):
        return "该模型是 TTS / 语音模型，不支持纯文本对话；请换一个模型"
    if status == 429 and _has("generate_content_free_tier_requests"):
        return "该模型在免费层不可用（配额为 0）；需开通计费或换一个模型"
    return ""


_SERVER_ERROR_RE = re.compile(r"\bhttp\s+5\d\d\b", re.IGNORECASE)

# 对话探针里「中转站的模型账户池没有可用账号 / 渠道」类错误：即使上游用 503 返回，
# 也说明的是模型路由/容量，不是凭据失效或整个对话端点故障。
_MODEL_POOL_UNAVAILABLE_MARKERS = (
    "no available accounts",
    "no available account",
    "no available channels",
    "no available channel",
    "provider temporarily unavailable",
    "无可用账号",
    "无可用渠道",
)

# 对话探针里「这个探测模型不可用」类错误：只说明选中的模型不可用，并不是凭据失效。
# 典型原文：Ark ``404 ModelNotOpen``、兼容站 ``400 model_not_found``、
# ``The model `foo` does not exist``、``ModelNotFound``。
_MODEL_UNAVAILABLE_MARKERS = (
    "modelnotopen",
    "model_not_open",
    "model not open",
    "modelnotfound",
    "model_not_found",
    "model not found",
    "model not exist",
    "model_not_exist",
    "model does not exist",
    "no such model",
    "invalid model",
    "model unavailable",
    "model is not available",
    "unsupported model",
    "model not supported",
    "模型不存在",
    "模型未开通",
    "模型不可用",
    "不支持该模型",
    "modelarts.81004",
)

# HTTP 404/405 只认错误前缀里的状态码（如 ``HTTP 404:`` / ``无法确认凭证状态 (HTTP 404)``），
# 不把响应正文里随便出现的 ``http 404`` 当成模型不可用。
_HTTP_MODEL_UNAVAILABLE_RE = re.compile(
    r"(?:^|[\(（]\s*)http\s*(?:404|405)\b", re.IGNORECASE)
_MODEL_DOES_NOT_EXIST_RE = re.compile(
    r"\bmodel\b.{0,80}\bdoes not exist\b", re.IGNORECASE)
# 81004 需要错误码字段 / ModelArts 错误码上下文，避免任意请求 ID 含 81004 误命中。
_MODEL_ACCESS_CODE_RE = re.compile(
    r'''(?:"(?:code|error_code|errcode)"|code)\s*[:=]\s*"?\s*81004\b''',
    re.IGNORECASE)


def is_model_pool_unavailable_error(error: str) -> bool:
    """错误文本是否表明中转模型池 / 渠道暂时无可用账号（与凭据有效性无关）。"""
    lowered = (error or "").lower()
    return any(marker in lowered for marker in _MODEL_POOL_UNAVAILABLE_MARKERS)


def is_model_unavailable_error(error: str) -> bool:
    """错误文本是否表明**探测模型 / 中转模型池**不可用（与凭据有效性无关）。"""
    text = error or ""
    lowered = text.lower()
    if is_model_pool_unavailable_error(text):
        return True
    if any(marker in lowered for marker in _MODEL_UNAVAILABLE_MARKERS):
        return True
    if _HTTP_MODEL_UNAVAILABLE_RE.search(text):
        return True
    if _MODEL_DOES_NOT_EXIST_RE.search(text):
        return True
    return bool(_MODEL_ACCESS_CODE_RE.search(text))


def is_server_error_text(error: str) -> bool:
    """错误文本是否表明 HTTP 5xx（服务端 / 网关故障，不参与凭据与欠费判定）。"""
    text = error or ""
    return "服务端故障" in text or bool(_SERVER_ERROR_RE.search(text))


def chat_completion(base_url: str, api_key: str, model: str, messages: list,
                    protocol: str = "openai", max_tokens: int = 512,
                    token_param: str = "max_tokens",
                    extra_headers: Optional[dict] = None) -> dict:
    """发起一次简单对话。返回 {"ok": bool, "output": str} 或 {"ok": False, "error": str}。

    protocol:
      - "openai"     → POST {base}/chat/completions，Bearer 头
      - "anthropic"  → POST {base}/v1/messages，x-api-key 头
      - "gemini"     → POST {base}/models/{model}:generateContent?key=…（模型名在路径里）

    ``token_param``：**只对 openai 协议生效**，默认 `max_tokens`。阿里云百炼与 MiniMax 的
    官方文档都已把 `max_tokens` 标为 **deprecated**、要求改用 `max_completion_tokens`，
    由这两家插件显式传入。anthropic 协议**必须**用 `max_tokens`（官方就这么定义的），
    gemini 用的是 `maxOutputTokens`、走的是另一条分支，都不受这个参数影响。

    ``extra_headers`` 会合并进请求头（如 OpenCode Go 要求的 ``x-opencode-session``）；
    协议自身的认证头与 ``Content-Type`` 仍由本函数写入，优先于同名的额外头。
    """
    if not model:
        return {"ok": False, "error": "未指定模型"}
    if not api_key:
        return {"ok": False, "error": "缺少 API Key"}
    root = base_url.rstrip("/")
    messages = messages or []
    try:
        with make_client() as client:
            if protocol == "gemini":
                contents = [
                    {
                        "role": "model" if (m.get("role") == "assistant") else "user",
                        "parts": [{"text": str(m.get("content", ""))}],
                    }
                    for m in messages
                ]
                resp = client.post(
                    f"{root}/models/{model}:generateContent",
                    params={"key": api_key},
                    headers={**(extra_headers or {}), "Content-Type": "application/json"},
                    json={"contents": contents},
                )
            elif protocol == "anthropic":
                resp = client.post(
                    _anthropic_root(base_url) + "/v1/messages",
                    headers={
                        **(extra_headers or {}),
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "Content-Type": "application/json",
                    },
                    json={"model": model, "max_tokens": max_tokens, "messages": messages},
                )
            else:
                resp = client.post(
                    root + "/chat/completions",
                    headers={
                        **(extra_headers or {}),
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={"model": model, "messages": messages, token_param: max_tokens},
                )
    except httpx.TimeoutException:
        return {"ok": False, "error": f"请求超时（{int(timeout())} 秒）"}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"网络请求失败（{type(exc).__name__}）"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常（{type(exc).__name__}）"}

    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    if status == 200 and isinstance(payload, dict):
        # MiniMax 的 200 响应里带 `base_resp`（官方文档：成功时 `status_code == 0`）。
        # 它的业务错误**可以藏在 200 里**，只看 HTTP 状态码会漏判成成功——这里必须叠加判断。
        # （它的 4xx 又是**另一套**信封 `{"type":"error","error":{…}}`，数字码塞在 message 文本里。）
        base = payload.get("base_resp")
        if isinstance(base, dict):
            base_code = base.get("status_code")
            # 业务码只认「整数 0」：bool（False == 0）与浮点 0.0 都不能当成功。
            if base_code is not None and not _is_integer_zero(base_code):
                msg = str(base.get("status_msg") or "")
                if is_insufficient_balance(msg):      # 1008 余额不足
                    return {"ok": False, "error": f"账户欠费或无可用额度（{msg}）"}
                return {"ok": False, "error": f"业务错误（{base_code}）：{msg}"}
        if protocol == "gemini":
            candidates = payload.get("candidates")
            if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
                parts = (candidates[0].get("content") or {}).get("parts")
                if isinstance(parts, list):
                    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                    if text.strip():
                        return {"ok": True, "output": text.strip()}
        elif protocol == "anthropic":
            # **必须遍历全部 block 拼 `text`，不能写死 `content[0].text`**：官方在 thinking
            # （扩展思考）模型下会把 `{"type":"thinking", …}`（**无 `text` 字段**）放在
            # `content[0]`，正文块排在其后；取 `[0]` 会得到空串、在严格语言里还会抛 KeyError。
            # 遍历 + `.get("text","")` 同时兼容两种排布（官方 SDK 自己也是这么容错取的）。
            blocks = payload.get("content")
            if isinstance(blocks, list):
                text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
                if text.strip():
                    return {"ok": True, "output": text.strip()}
        else:
            choices = payload.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                message = choices[0].get("message")
                if isinstance(message, dict):
                    text = str(message.get("content") or "").strip()
                    if text:
                        return {"ok": True, "output": text}
                    # **信封是完整的**（`choices[0].message` 在），只是文本为空。
                    # 最典型的成因：我们做欠费探测时发的是 `max_tokens=1`，而推理型模型会把这
                    # 1 个 token 全用在思维链上（OpenAI 兼容的 `reasoning_content`），`content`
                    # 于是为空串。请求**已经到达模型并成功返回**，就说明账号可用——
                    # 探测要的是「能不能用」，不是那句文本，所以带 `reached_model` 让探测能认。
                    #
                    # 带上响应体摘要 **只为了可诊断**：华为 MaaS 的官方文档说它**不**共用额度
                    # （``max_tokens`` 只限正文、思维链另算），与实际返回「没有可读内容」在文档层面
                    # 是矛盾的——光看文档解释不了，得有原始响应体才能定性。摘要会经
                    # `_redact_result` / 操作出口净化，不外泄密钥。
                    body = body_snippet(resp)
                    detail = f": {body}" if body else ""
                    return {"ok": False, "error": f"响应中没有可读内容{detail}", "reached_model": True}
        return {"ok": False, "error": "响应中没有可读内容"}
    # **同一个状态码含义可能完全不同**：不能见到 400 就说「鉴权或请求错误」——
    # 阿里云百炼欠费就是 HTTP 400 + `{"type":"Arrearage","code":"Arrearage"}`，
    # 判成鉴权错误会把用户往「密钥写错了」的方向引。先读响应体，欠费就说欠费。
    snippet = body_snippet(resp)
    if 500 <= status <= 599:
        detail = f": {snippet}" if snippet else ""
        return {"ok": False, "error": f"服务端故障 (HTTP {status}){detail}"}
    if protocol == "gemini":
        hint = _gemini_error_hint(status, payload, snippet)
        if hint:
            return {"ok": False, "error": hint}
    if is_insufficient_balance(snippet):
        return {"ok": False, "error": f"账户欠费或无可用额度 (HTTP {status})"}
    detail = f": {snippet}" if snippet else ""
    if status in (400, 401, 403):
        result = {"ok": False, "error": f"鉴权或请求错误 (HTTP {status}){detail}"}
        # 与 401/403 统一口径一致：只认机器可读码 / 明确点名 Key 的固定文案，
        # 不把自然语言 ``token expired`` / ``unauthorized`` 当作凭据无效证据。
        if _credential_invalid_evidence(raw_payload, snippet):
            result["auth_invalid"] = True
        return result
    return {"ok": False, "error": f"HTTP {status}{detail}"}


# ── 流式简单对话 ─────────────────────────────────────────

def _sse_payload(line: str):
    """把一行 SSE 解析成 dict；不是 `data:` 行 / 空 / `[DONE]` / 坏 JSON → None。"""
    if isinstance(line, bytes):
        line = line.decode("utf-8", "ignore")
    line = line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        obj = json.loads(payload)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _delta_of(obj: dict, protocol: str) -> str:
    """该帧里的**正文**增量（无则空串）。"""
    if protocol == "gemini":
        candidates = obj.get("candidates")
        if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
            parts = (candidates[0].get("content") or {}).get("parts")
            if isinstance(parts, list):
                return "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        return ""
    if protocol == "anthropic":
        if obj.get("type") == "content_block_delta":
            return str((obj.get("delta") or {}).get("text") or "")
        return ""
    choices = obj.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        return str((choices[0].get("delta") or {}).get("content") or "")
    return ""


def _reasoning_of(obj: dict, protocol: str) -> str:
    """该帧里的**思维链**增量（无则空串）。

    字段名各家不同——**按官方文档逐个核对过，别只认一个**：

    - 百炼 / 智谱 / 华为 MaaS / MiniMax：`delta.reasoning_content`
    - 商汤：自家 `sensenova-*` 系列是 `delta.reasoning`，而它网关里**转挂**的
      `deepseek-*` / `glm-*` 仍是 `reasoning_content` —— 同一个网关内两种字段名并存。
    - Anthropic：扩展思考走 `content_block_delta` 且 `delta.type == "thinking_delta"`，
      正文在 `delta.thinking`（不是 `text`）。
    """
    if protocol == "anthropic":
        delta = obj.get("delta") or {}
        if isinstance(delta, dict) and str(delta.get("type") or "") == "thinking_delta":
            return str(delta.get("thinking") or "")
        return ""
    choices = obj.get("choices")
    if not (isinstance(choices, list) and choices and isinstance(choices[0], dict)):
        return ""
    delta = choices[0].get("delta")
    if not isinstance(delta, dict):
        return ""
    return str(delta.get("reasoning_content") or delta.get("reasoning") or "")


def chat_completion_stream(base_url: str, api_key: str, model: str, messages: list,
                           protocol: str = "openai", max_tokens: int = 512,
                           on_delta=None, token_param: str = "max_tokens",
                           extra_headers: Optional[dict] = None) -> dict:
    """流式对话：每收到一段文本即调用 `on_delta(text)`。

    返回 {"ok": True, "output": 全文} 或 {"ok": False, "error": ..., "output": 已收到的部分}。

    **纯思考输出**（模型只产出思维链、正文为空）时，把思维链当正文返回，不留空白气泡——
    字段名各家不同，见 `_reasoning_of`。`token_param` 语义同 `chat_completion`。
    """
    if not model:
        return {"ok": False, "error": "未指定模型", "output": ""}
    if not api_key:
        return {"ok": False, "error": "缺少 API Key", "output": ""}

    root = base_url.rstrip("/")
    messages = messages or []
    parts: list = []
    reasons: list = []        # 思维链增量（纯思考输出时兜底显示，见收尾处）
    saw_frame = False         # 是否见到过数据帧（区分「模型答了但没文本」与「什么都没回」）
    emit = on_delta or (lambda _t: None)

    if protocol == "gemini":
        contents = [
            {
                "role": "model" if (m.get("role") == "assistant") else "user",
                "parts": [{"text": str(m.get("content", ""))}],
            }
            for m in messages
        ]
        request = dict(
            method="POST",
            url=f"{root}/models/{model}:streamGenerateContent",
            params={"key": api_key, "alt": "sse"},
            headers={**(extra_headers or {}), "Content-Type": "application/json"},
            json={"contents": contents},
        )
    elif protocol == "anthropic":
        request = dict(
            method="POST",
            url=_anthropic_root(base_url) + "/v1/messages",
            headers={
                **(extra_headers or {}),
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={"model": model, "max_tokens": max_tokens, "messages": messages, "stream": True},
        )
    else:
        request = dict(
            method="POST",
            url=root + "/chat/completions",
            headers={
                **(extra_headers or {}),
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={"model": model, "messages": messages, token_param: max_tokens, "stream": True},
        )

    try:
        with make_client() as client:
            with client.stream(**request) as resp:
                if resp.status_code != 200:
                    resp.read()
                    snippet = body_snippet(resp)
                    if resp.status_code >= 500:
                        detail = f": {snippet}" if snippet else ""
                        return {"ok": False,
                                "error": f"服务端故障 (HTTP {resp.status_code}){detail}",
                                "output": "".join(parts)}
                    if protocol == "gemini":
                        hint = _gemini_error_hint(resp.status_code, safe_json(resp), snippet)
                        if hint:
                            return {"ok": False, "error": hint, "output": "".join(parts)}
                    # 与 chat_completion 同一套判定：先读响应体认欠费，再说是不是鉴权问题
                    if is_insufficient_balance(snippet):
                        return {"ok": False, "error": f"账户欠费或无可用额度 (HTTP {resp.status_code})",
                                "output": "".join(parts)}
                    detail = f": {snippet}" if snippet else ""
                    if resp.status_code in (400, 401, 403):
                        return {"ok": False, "error": f"鉴权或请求错误 (HTTP {resp.status_code}){detail}",
                                "output": "".join(parts)}
                    return {"ok": False, "error": f"HTTP {resp.status_code}{detail}",
                            "output": "".join(parts)}
                for line in resp.iter_lines():
                    obj = _sse_payload(line)
                    if obj is None:
                        continue
                    saw_frame = True      # 见到过数据帧 = 模型确实回了（供 reached_model 用）
                    text = _delta_of(obj, protocol)
                    if text:
                        parts.append(text)
                        emit(text)
                    think = _reasoning_of(obj, protocol)
                    if think:
                        reasons.append(think)
    except httpx.TimeoutException:
        return {"ok": False, "error": f"请求超时（{int(timeout())} 秒）", "output": "".join(parts)}
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"网络请求失败（{type(exc).__name__}）", "output": "".join(parts)}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常（{type(exc).__name__}）", "output": "".join(parts)}

    output = "".join(parts)
    if not output.strip():
        # **纯思考输出**：模型只产出了思维链、没有正文。成因见 `_reasoning_of` 与 §2.4：
        # 思考内容走 `reasoning_content`（商汤自家走 `reasoning`），且思考 token 先于正文产生；
        # `max_tokens` 偏小时会被思考吃光，正文就空了。此时把**思维链**显示出来，
        # 而不是留一个空白气泡（用户明确要求）。
        thinking = "".join(reasons).strip()
        if thinking:
            return {"ok": True, "output": thinking}
        # 一个数据帧都没见到 → 不是「模型答了但没文本」，是真的没回东西
        return {"ok": False, "error": "响应中没有可读内容", "output": "", "reached_model": saw_frame}
    return {"ok": True, "output": output.strip()}


# ── 模型列表（供「简单对话」选择模型）────────────────────
def _fetch_model_items(protocol: str, base_url: str, api_key: str,
                       extra_headers: Optional[dict] = None) -> list:
    """请求模型列表并返回**原始条目**（**走网络、不带缓存**；失败/无权限返回 []）。

    与 `fetch_models` 的差别只是**保留全部字段**：只取 id 会把扩展字段丢掉，而欠费探测
    要用 OpenRouter 的 `architecture.output_modalities`（官方字段）排除非文本输出的模型
    —— 否则靠名字猜会挑到 `google/gemini-nano-banana-2.1` 这种图像生成模型。
    """
    if not api_key:
        return []
    root = base_url.rstrip("/")
    extra = extra_headers or {}
    try:
        with make_client() as client:
            if protocol == "gemini":
                # Gemini 默认只返回 50 条并带 nextPageToken（实测 62 个模型时会丢 12 个）。
                # pageSize 上限 1000；循环翻页直到没有 nextPageToken。
                items: list[dict] = []
                token = ""
                for _ in range(10):
                    params = {"key": api_key, "pageSize": 1000}
                    if token:
                        params["pageToken"] = token
                    if extra:
                        resp = client.get(f"{root}/models", params=params, headers=extra)
                    else:
                        resp = client.get(f"{root}/models", params=params)
                    if resp.status_code != 200:
                        return items
                    payload = safe_json(resp)
                    if not isinstance(payload, dict):
                        return items
                    items.extend(i for i in (payload.get("models") or [])
                                 if isinstance(i, dict))
                    token = str(payload.get("nextPageToken") or "")
                    if not token:
                        break
                return items
            elif protocol == "anthropic":
                # 与 `probe_anthropic_models` 同一套归一化：裸域名也要打到 `/v1/models`，
                # 别在「验证」与「列模型」两处用不同的拼法（会一个通一个不通）。
                resp = client.get(
                    _anthropic_root(base_url) + "/v1/models",
                    params={"limit": 100},
                    headers={**extra, "x-api-key": api_key,
                             "anthropic-version": "2023-06-01"},
                )
            else:
                resp = client.get(
                    root + "/models",
                    headers={**extra, "Authorization": f"Bearer {api_key}"},
                )
        if resp.status_code != 200:
            return []
        payload = safe_json(resp)
    except Exception:  # noqa: BLE001 - 取列表失败即返回空
        return []
    if not isinstance(payload, dict):
        return []
    raw = payload.get("models") if protocol == "gemini" else payload.get("data")
    return [i for i in (raw or []) if isinstance(i, dict)]


def _model_items(protocol: str, base_url: str, api_key: str, force: bool = False,
                 extra_headers: Optional[dict] = None) -> list:
    """带 **24h 缓存**的模型条目读取（`force=True` 绕过缓存，供用户手动刷新）。

    命中且未过期就直接返回、**不发请求**；否则取一次并回写（见文件上方缓存说明）。
    ``api_key`` 为空时与 `_fetch_model_items` 一致直接返回 []；**空结果不落盘**——那多半是
    临时故障/限流，固化成 24h 反而更糟。
    """
    if not api_key:
        return []
    key = _cache_key(protocol, base_url, api_key)
    now = time.time()
    if not force:
        with _MODEL_CACHE_LOCK:
            entry = _cache_read().get(key)
        if entry and now - entry["ts"] < _MODEL_CACHE_TTL:
            items = entry.get("items")
            if isinstance(items, list):
                return [i for i in items if isinstance(i, dict)]
    items = _fetch_model_items(protocol, base_url, api_key, extra_headers)
    if items:
        # 网络请求在锁外；写前重读，保留其他线程刚刷新的模型。
        with _MODEL_CACHE_LOCK:
            cache = _cache_read()
            now = time.time()
            stale_cutoff = now - 7 * 86400
            cache = {k: v for k, v in cache.items() if v["ts"] >= stale_cutoff}
            cache[key] = {"ts": now, "items": items}
            _cache_write(cache)
    return items


def _name_of(protocol: str, item: dict) -> str:
    """从一条模型条目里取模型名（gemini 的 `models/` 前缀要去掉）。"""
    raw = str(item.get("name") if protocol == "gemini" else item.get("id") or "")
    if protocol == "gemini" and raw.startswith("models/"):
        raw = raw[len("models/"):]
    return raw


def fetch_models(protocol: str, base_url: str, api_key: str, force: bool = False,
                 extra_headers: Optional[dict] = None) -> list:
    """获取该厂商可用模型列表（best-effort，失败/无权限返回 []）。

    ``force=True`` 绕过 24h 缓存并回写——**用户的「刷新模型列表」按钮走这条**，
    所以它同时刷新的还有欠费探测用的候选模型（两者共用同一份缓存）。

    protocol:
      - "openai" / "openrouter" → GET {base}/models（Bearer）→ data[].id
      - "anthropic"             → GET {base}/v1/models（x-api-key）→ data[].id
      - "gemini"                → GET {base}/models?key=… → models[].name（去掉 "models/" 前缀）
    """
    names = {_name_of(protocol, item) for item in
             _model_items(protocol, base_url, api_key, force, extra_headers)}
    return sorted(n for n in names if n)


def model_items(protocol: str, base_url: str, api_key: str, force: bool = False,
                extra_headers: Optional[dict] = None) -> list:
    """模型清单的**原始条目**（带 24h 缓存；公开封装）。

    供**需要读扩展字段**的自定义 `list_models` 用——例如方舟要按 `status` 剔除已关停模型。
    只想拿模型名就用 `fetch_models`。``force=True`` 穿透缓存（用户手动刷新走这条）。
    """
    return _model_items(protocol, base_url, api_key, force, extra_headers)


def probe_model_candidates(base_url: str, api_key: str, protocol: str = "openai",
                           force: bool = False,
                           extra_headers: Optional[dict] = None) -> list:
    """探测/欠费校验用的**候选模型名**（公开封装，供像 nvidia 这类自己遍历候选的插件复用）。

    返回按「像便宜对话模型」排序的候选（可能为空）；结果按 24h 缓存，
    ``force=True`` 穿透缓存（用户手动刷新走这条）。
    """
    return _probe_model_candidates(base_url, api_key, protocol, force, extra_headers)


def resolve_chat_model(requested: str, list_models) -> str:
    """「简单对话」的模型解析：**不写死任何模型名**。

    ① 调用方给了 model → 用它；
    ② 否则取**运行时**模型清单首项（``list_models`` 传可调用对象，延迟求值，避免无谓联网）；
    ③ 仍拿不到 → 返回空串，由调用方报错让用户手选（**绝不退回任何内置名**）。
    """
    name = str(requested or "").strip()
    if name:
        return name
    try:
        models = list_models() or []
    except Exception:  # noqa: BLE001 - 取列表失败按「没拿到」处理
        models = []
    for m in models:
        text = str(m).strip()
        if text:
            return text
    return ""


# ── 欠费探测（可选项，由应用设置开关控制）───────────────

# 便宜模型的命名线索（命中越靠前越优先）——「默认智能获取测试模型」的挑选依据
_PROBE_MODEL_HINTS = (
    "flash", "lite", "mini", "nano", "small", "haiku", "air", "turbo", "free", "8b", "7b",
)
# 不能用于对话的模型（嵌入 / 重排 / 语音 / 图像生成等），探测时排除。
# `banana` 是 Google 的 nano-banana 图像生成系列——它的名字里带 `nano`，会被「便宜款」关键词
# 误判成小型对话模型而排到候选最前面（输出里也确实含 text，光看 modality 拦不住）。
_PROBE_MODEL_EXCLUDE = (
    "embed", "rerank", "tts", "whisper", "moderation", "audio", "video", "image",
    "dall", "flux", "stable-diffusion", "sd3", "veo", "sora", "banana",
)
# 一次探测最多尝试几个候选模型（模型不可用时换下一个）。
# **别设太小**：OpenRouter 这类聚合站的模型表有几百个，靠名字猜出来的前几个未必真能对话
# （其清单头部常是 `google/gemini-nano-banana-2.1` 这类图像生成模型，以及各种冷门/受限条目）。
# 只试 3 个就放弃，会让「余额未知时发一次对话探测」这个开关**长期静默失效**——
# 用户勾了、验证也过了，界面上却什么都不显示，而且没有任何线索说明为什么。
# 每次尝试只是一发 max_tokens=1 的请求，放宽到 10 个的代价可以接受。
_PROBE_MAX_CANDIDATES = 10

# 厂商回这句 = 该模型**仅支持流式**（阿里云百炼的开源思考模型会这样回），
# 欠费探测遇到它要改用流式再试一次，否则这批模型的探测永远是「异常」。
_STREAM_ONLY_HINT = "only support stream"

# ── 模型清单缓存（默认 24h）──────────────────────────────
# **为什么要缓存**：`/models` 会在多条路径上被反复拉取——每次欠费探测、每次「简单对话」取默认
# 模型、每次打开模型下拉。同一把 key 的模型清单一天内几乎不变，反复请求纯属浪费，还可能撞限流。
# **为什么 24h**：够短——新模型上线一天内就会自动出现；够长——能把请求量压下来。
# **怎么绕过**：用户点「刷新模型列表」走 `list_models(..., force=True)`，穿透缓存并回写，
# 所以「手动刷新」永远拿到最新，无需另设清除入口。
# 位置放 `plugins/` 下（与 `.state.json` 同级，同样「临时文件 + 原子替换」写）；打包时会像
# `.state.json*` 一样排除，不进发布产物。**这份缓存只存模型名/条目，绝不存密钥明文**——
# 键里用的是密钥的 sha256 前 10 位（不可逆）。
_MODEL_CACHE_FILE = Path(__file__).resolve().parents[1] / ".model_cache.json"
_MODEL_CACHE_LOCK = threading.Lock()
_MODEL_CACHE_TTL = 24 * 3600


# 缓存结构版本：v2 起 Gemini 改为 pageSize=1000 + 翻页（旧缓存只有 50/62 条，必须作废）
_MODEL_CACHE_VERSION = 2


def _cache_key(protocol: str, base_url: str, api_key: str) -> str:
    """缓存键：协议 + Base URL + **密钥指纹**。

    带指纹是因为**不同账号在同一地址下能看到的模型可能不同**（最典型是账号级目录），
    只用 protocol+base_url 会把 A 账号的清单错给 B 账号。指纹是 sha256 前 10 位，非密钥本身。
    """
    fp = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:10]
    return f"{protocol}|{base_url.rstrip('/')}|{fp}|v{_MODEL_CACHE_VERSION}"


def _valid_cache_entries(data) -> dict:
    valid = {}
    if not isinstance(data, dict):
        return valid
    for key, entry in data.items():
        if not isinstance(entry, dict) or isinstance(entry.get("ts"), bool):
            continue
        try:
            ts = float(entry.get("ts"))
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(ts):
            valid[key] = {**entry, "ts": ts}
    return valid


def _cache_read() -> dict:
    try:
        with open(_MODEL_CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return _valid_cache_entries(data)
    except Exception:  # noqa: BLE001 - 读不动就当没有缓存
        return {}


def _cache_write(payload: dict) -> None:
    """原子写：先写同目录临时文件再 replace，避免并发下读到半截 JSON（同 `.state.json`）。"""
    try:
        _MODEL_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=_MODEL_CACHE_FILE.parent,
                                   prefix=_MODEL_CACHE_FILE.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(_valid_cache_entries(payload), f, ensure_ascii=False)
            os.replace(tmp, _MODEL_CACHE_FILE)
        finally:
            Path(tmp).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 - 缓存写失败不影响主流程
        pass


def _probe_model_candidates(base_url: str, api_key: str, protocol: str, force: bool = False,
                            extra_headers: Optional[dict] = None) -> list:
    """挑探测用的候选模型。

    先按厂商声明的输出模态排除**非文本输出**的模型（OpenRouter 的
    `architecture.output_modalities` 是官方字段；对纯图像/纯音频输出的模型有效）。

    > **但这挡不住 OpenRouter 那类问题**：其 465 个模型**全部**含 `text` 输出——包括
    > `google/gemini-nano-banana-2.1`（`text+image->text+image`，是图像生成却也能出文本）。
    > 真正把那一个挡掉的是 `_PROBE_MODEL_EXCLUDE` 里的 `banana`。
    > 也就是说「名字像便宜聊天模型、其实是生成模型」只能靠名字黑名单，modality 分不出来。

    字段不存在时（多数厂商只回 `data[].id`）退回老办法：按名字选「便宜款」，再兜底其它模型。
    """
    items = _model_items(protocol, base_url, api_key, force, extra_headers)
    # **剔掉已关停的**：方舟 `/models` 是过期超集（其中 83/135 条为 `status=="Shutdown"`，
    # 且按创建时间排序、**首项通常是关停款**）。不剔除的话，「按名字像 lite/flash 挑」会优先挑到
    # `doubao-lite-*` 这类早已关停的款，探测多次全部 404。
    items = [i for i in items if str(i.get("status") or "").strip().lower() != "shutdown"]
    if items and any(isinstance(i.get("architecture"), dict) for i in items):
        pool = [i for i in items
                if "text" in ((i.get("architecture") or {}).get("output_modalities") or [])]
    else:
        pool = items
    models = [_name_of(protocol, i) for i in pool]
    usable = [m for m in models if m and not any(x in m.lower() for x in _PROBE_MODEL_EXCLUDE)]
    hinted = [m for m in usable if any(h in m.lower() for h in _PROBE_MODEL_HINTS)]
    return hinted + [m for m in usable if m not in hinted]


def quota_chat_probe(base_url: str, api_key: str, protocol: str = "openai",
                     preferred_model: str = "", token_param: str = "max_tokens",
                     force: bool = False,
                     diagnostics: Optional[dict] = None) -> Optional[dict]:
    """发一次最小对话请求，判断账户是否真的可用（欠费探测）。

    验证通过后，如果凭据开启了 ``probe_chat``，用 ``max_tokens=1`` 的一发请求确认
    账户**实际可用**：``/v1/models`` 与余额接口都正常、但对话渠道失效（上游 Key 失效、
    无可用渠道）的情况并不少见，只有实测才能发现。

    返回 ``None``（无法判定，例如超时/限流）或：

    - ``{"account_info": {"chat_probe": "可用"}}``：实测通过；
    - ``{"account_info": {"chat_probe": "欠费"}, "message": "..."}``：实测发现账户欠费；
    - ``{"status": "invalid", ...}``：实测对话接口返回明确的凭据无效证据（如 invalid_api_key）；
    - ``{"status": "error", ...}``：实测对话接口明确不可用（通用 5xx 等）。
      模型未开通 / 中转模型池暂无可用账号（含 503 无可用渠道）不属于凭据失效，
      归入 ``None``（通过 ``diagnostics`` 说明原因，调用方保持 valid + 「异常」）。

    **``None`` 的语义保持「无法判定」不变**——`nvidia` 这类自己遍历候选、靠真值判断
    「这个模型有没有结论」的调用方依赖它（若失败也返回 dict，它们会在第一个候选失败时
    就收工）。把「异常」这一行摆到界面上是 ``make_quota_probe`` 的职责：
    它知道用户开了开关，``None`` 就说明「试过但没成」。

    具体失败原因（哪个模型、报了什么）写进日志，不塞进界面上那一行。若调用方传入
    ``diagnostics``，全部候选都只是「模型 / 中转模型池不可用」时会填入
    ``{"chat_probe_error": "模型（错误）"}``，供上层在保持 valid 的同时说明探测不可用原因。

    模型选择：``preferred_model`` 优先（用户在设置里指定），否则自动挑一个便宜的；
    候选模型不可用时换下一个，全试完仍无结论则返回 ``None``（不误报欠费）。
    """
    if not base_url or not api_key:
        return None
    candidates = [preferred_model] if preferred_model else _probe_model_candidates(
        base_url, api_key, protocol, force
    )
    candidates = [c for c in candidates if c][:_PROBE_MAX_CANDIDATES]
    if not candidates:
        log(f"欠费探测：拿不到可用的模型列表（{base_url}），无法实测")
        return None

    tried: list[str] = []
    auth_errors: list[str] = []
    unavailable_errors: list[str] = []
    model_errors: list[str] = []
    inconclusive_errors: list[str] = []
    for model in candidates:
        resp = chat_completion(
            base_url, api_key, model,
            [{"role": "user", "content": "hi"}],
            protocol=protocol, max_tokens=1, token_param=token_param,
        )
        # `reached_model`：HTTP 200 且信封完整、只是文本为空（推理型模型吃掉了那 1 个 token）。
        # 请求已经到过计费环节并成功返回 —— 对「账户能不能用」这个问题就是确证。
        if resp.get("ok") or resp.get("reached_model"):
            return {"account_info": {"chat_probe": "可用"}}
        error = str(resp.get("error") or "")
        stream_tried = False
        while True:
            entry = f"{model}（{error[:80]}）"
            lowered = error.lower()
            # 1) 中转模型池 / 渠道无可用账号：即使 HTTP 503 也属于模型路由层，不是凭据错误。
            if is_model_pool_unavailable_error(error):
                tried.append(entry)
                model_errors.append(entry)
                break
            # 2) 通用 5xx / 网关故障：优先于正文里的欠费、无订阅、模型等关键字，一律 error。
            if is_server_error_text(error):
                tried.append(entry)
                unavailable_errors.append(entry)
                break
            # 3) 只有明确凭据无效证据才判 invalid；裸 401/403 / 自然语言 token expired 不算。
            if resp.get("auth_invalid") or _credential_invalid_evidence(error, error):
                tried.append(entry)
                auth_errors.append(entry)
                break
            # 4) 402 / 欠费 / 无订阅：放在模型级匹配之前，避免被正文里的 404 等字样带偏。
            if "402" in error or is_insufficient_balance(error):
                return {
                    "account_info": {"chat_probe": "欠费"},
                    "message": "凭证有效，但账户欠费或无可用额度（已用最小对话实测）",
                }
            if is_subscription_missing(error):
                return {
                    "account_info": {"chat_probe": "无订阅"},
                    "message": "凭证有效，但无可用订阅/套餐（已用最小对话实测）",
                }
            # 5) 其它模型级不可用（ModelNotOpen / model_not_found / 404/405 前缀等）。
            if is_model_unavailable_error(error):
                tried.append(entry)
                model_errors.append(entry)
                break
            # 6) **仅支持流式的模型**：百炼有一批开源思考模型用非流式调用会直接回
            # `parameter.enable_thinking only support stream call`；用流式再试一次，
            # 失败后换用流式响应重新走完整个优先级判定。
            if not stream_tried and _STREAM_ONLY_HINT in lowered:
                stream_tried = True
                streamed = chat_completion_stream(
                    base_url, api_key, model,
                    [{"role": "user", "content": "hi"}],
                    protocol=protocol, max_tokens=1, token_param=token_param,
                )
                if streamed.get("ok") or streamed.get("reached_model"):
                    return {"account_info": {"chat_probe": "可用"}}
                error = str(streamed.get("error") or "")
                continue
            # 7) 其余错误：限流不降级；无明确证据的 4xx 归入探测不可用/不确定。
            tried.append(entry)
            if "http 429" in lowered:
                break  # 限流只说明此刻繁忙，不能据此判凭据不可用
            if ("http 400" in lowered or "http 401" in lowered
                    or "http 403" in lowered):
                inconclusive_errors.append(entry)
            elif "http " in lowered or "业务错误" in error:
                unavailable_errors.append(entry)
            break

    log("欠费探测：试了 %d 个模型都没能确认账户可用 —— %s"
        % (len(tried), "；".join(tried[:5]) + ("…" if len(tried) > 5 else "")))
    if auth_errors:
        return {
            "status": "invalid",
            "account_info": {"chat_probe": "鉴权失败"},
            "message": f"对话接口实测鉴权失败（已试 {len(tried)} 个模型）：{auth_errors[0]}",
        }
    if unavailable_errors:
        return {
            "status": "error",
            "account_info": {"chat_probe": "不可用"},
            "message": f"验证通过但对话接口实测不可用（已试 {len(tried)} 个模型）：{unavailable_errors[0]}",
        }
    if (model_errors or inconclusive_errors) and isinstance(diagnostics, dict):
        diagnostics["chat_probe_error"] = (model_errors or inconclusive_errors)[0]
    return None


# ── 校验探针 ─────────────────────────────────────────────

# 上游偶发的 5xx：智谱 Anthropic 端点在免费模型上约 1/3 概率返回
# 500 Internal Network Failure，同一请求重试即成功——不重试会把好 key 误判为失败。
# 只重试 5xx：429（限流）与 4xx 重试没有意义，反而加重对端负担。
_TRANSIENT_STATUS = (500, 502, 503, 504)
_PROBE_ATTEMPTS = 3
_RETRYABLE_CONNECTION_ERRORS = (
    httpx.ConnectError,
    httpx.ProxyError,
    httpx.ConnectTimeout,
    ConnectionResetError,
)


def _is_retryable_connection_error(exc: BaseException) -> bool:
    """连接阶段失败是否值得有限重试；TLS 证书校验失败重试无意义。"""
    seen: set[int] = set()
    retryable = False
    node: Optional[BaseException] = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        if isinstance(node, ssl.SSLCertVerificationError):
            return False
        if isinstance(node, ssl.SSLError) and "CERTIFICATE_VERIFY_FAILED" in str(node):
            return False
        if isinstance(node, _RETRYABLE_CONNECTION_ERRORS):
            retryable = True
        node = node.__cause__ or node.__context__
    return retryable


def _request_with_retry(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    """发一次请求；连接阶段瞬时异常或上游 5xx 时退避重试，最多 ``_PROBE_ATTEMPTS`` 次。

    仅用于已缓冲的探针请求；流式请求不经过本函数，避免已收到数据后重放。
    """
    for attempt in range(_PROBE_ATTEMPTS):
        try:
            resp = client.request(method, url, **kwargs)
        except Exception as exc:
            if (attempt == _PROBE_ATTEMPTS - 1
                    or not _is_retryable_connection_error(exc)):
                raise
            time.sleep(0.4 * (attempt + 1))
            continue
        if resp.status_code not in _TRANSIENT_STATUS or attempt == _PROBE_ATTEMPTS - 1:
            return resp
        time.sleep(0.4 * (attempt + 1))
    raise AssertionError("unreachable")


def probe_models_response(base_url: str, api_key: str,
                          extra_headers: Optional[dict] = None
                          ) -> tuple[VerifyResult, httpx.Response]:
    """OpenAI 协议：GET {base}/models，Bearer 认证；返回 ``(判定结果, 原始响应)``。

    供厂商插件做**自家专属成功形状**的二次识别（如百炼 MaaS 专属端点的
    ``{"success":true,"output":{"models":[…]}}``）：通用判定不认识时拿到原始响应再判，
    不必重发请求。不需要原始响应的调用方直接用 `probe_openai_models`。
    """
    url = base_url.rstrip("/") + "/models"
    headers = {**(extra_headers or {}), "Authorization": f"Bearer {api_key}"}
    with make_client() as client:
        resp = _request_with_retry(client, "GET", url, headers=headers)
    return _interpret_simple(resp), resp


def probe_openai_models(base_url: str, api_key: str,
                        extra_headers: Optional[dict] = None) -> VerifyResult:
    """OpenAI 协议：GET {base}/models，Bearer 认证。"""
    result, _ = probe_models_response(base_url, api_key, extra_headers)
    return result


def probe_openai_responses(base_url: str, api_key: str, model: str,
                           extra_headers: Optional[dict] = None) -> VerifyResult:
    """OpenAI Responses 协议：POST {base}/responses 发一次最小请求。

    部分网关（如 opencode）没有 ``/models``，且要求额外的会话头；这类站点只能
    通过真实对话探测判断。模型名由凭据的「探测使用的模型」指定。
    """
    if not model:
        return VerifyResult(status="error", message="Responses 接口需要填写「探测使用的模型」")
    url = base_url.rstrip("/") + "/responses"
    headers = {
        **(extra_headers or {}),
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body = {"model": model, "input": "hi", "max_output_tokens": 1}
    with make_client() as client:
        resp = _request_with_retry(client, "POST", url, headers=headers, json=body)
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    snippet = body_snippet(resp)
    # 5xx = 服务端故障，不能据此判 valid/invalid（也不能被欠费关键字带偏）。
    if 500 <= status <= 599:
        message = f"服务端故障 (HTTP {status})"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    if status == 200:
        # 200 必须带 Responses 的成功结构（output 列表 / object=response / resp_ 身份）。
        if isinstance(payload, dict) and _responses_success_shape(payload):
            return VerifyResult(status="valid", message="凭证有效")
        message = "Responses 端点返回了非预期内容（HTTP 200，缺少 output/id 等成功结构）"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    if status == 402 or is_insufficient_balance(snippet):
        return VerifyResult(status="valid", message="凭证有效，但账户欠费或无可用额度")
    if is_subscription_missing(snippet):
        return VerifyResult(status="valid", message="凭证有效，但无可用订阅/套餐")
    if status in (401, 403):
        # 裸 401/403 更可能来自 WAF/代理；有明确鉴权证据才判 invalid。
        if _credential_invalid_evidence(raw_payload, snippet):
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
        # Key 被识别、但账号需实名认证：同 `_interpret_simple`，归 restricted。
        if is_identity_verification_required(snippet):
            return VerifyResult(
                status="restricted",
                message=f"Key 有效，但账号需完成实名认证后才能使用 (HTTP {status})",
            )
        denial = _structured_denial(status, raw_payload)
        if denial is not None:
            return denial
        message = (f"无法确认凭证状态 (HTTP {status})：响应未明确指向凭据无效，"
                   f"可能来自 WAF/代理或上游异常")
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    if status == 400 and (_is_auth_failure_text(snippet)
                          or _credential_invalid_evidence(raw_payload, snippet)):
        # 与 `_interpret_simple` / `_interpret_chat` 同一套 400 鉴权证据口径。
        return VerifyResult(
            status="invalid",
            message=f"凭证无效（HTTP 400 鉴权失败）：{snippet}",
        )
    if status == 400 and "model" in snippet.lower():
        return VerifyResult(
            status="error",
            message=f"验证模型不可用，无法确认凭据（HTTP 400）：{snippet}",
        )
    return _unconfirmed(status, snippet)


def probe_anthropic_models(base_url: str, api_key: str, verify_path: str = "/models",
                           extra_headers: Optional[dict] = None) -> VerifyResult:
    """Anthropic 协议：GET {base}/v1{verify_path}，x-api-key 认证。

    ``base_url`` 先经 `_anthropic_root()` 归一化、再补 ``/v1``——与 chat 的 ``/v1/messages``
    同一套规则。**归一化只用在这两处、必须一起用**：否则用户填裸域名（``https://x``，大量
    Claude 中转站的接入文档给的就是裸域名）时，chat 会打到 ``/v1/messages``（对）、
    而本探针会打到 ``/models``（错，应为 ``/v1/models``）→ 出现「验证失败但简单对话却能用」的矛盾。

    ``verify_path`` **不要**自带 ``/v1`` 前缀（默认 ``/models``）；对 Anthropic 官方
    （默认 base 以 ``/v1`` 结尾）归一化后结果与旧实现完全一致，无回归。
    """
    url = _anthropic_root(base_url) + "/v1" + verify_path
    headers = {
        **(extra_headers or {}),
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    with make_client() as client:
        resp = _request_with_retry(client, "GET", url, headers=headers)
    return _interpret_simple(resp)


def probe_anthropic_messages(base_url: str, api_key: str, model: str,
                             extra_headers: Optional[dict] = None) -> VerifyResult:
    """Anthropic 协议：POST {base}/v1/messages 发一次最小对话。

    很多 Anthropic 兼容中转站只实现 ``/v1/messages``、没有 ``/models``；当模型列表
    探针 404/405 时，用它做回退验证。模型名由调用方给出。
    """
    if not model:
        return VerifyResult(status="error", message="Anthropic 对话验证需要模型名")
    url = _anthropic_root(base_url) + "/v1/messages"
    headers = {
        **(extra_headers or {}),
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    body = {"model": model, "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}]}
    with make_client() as client:
        resp = _request_with_retry(client, "POST", url, headers=headers, json=body)
    return _interpret_chat(resp)


def probe_openai_chat(base_url: str, api_key: str, model: str,
                      timeout: Optional[float] = None,
                      token_param: str = "max_tokens",
                      extra_headers: Optional[dict] = None) -> VerifyResult:
    """OpenAI 协议：POST {base}/chat/completions（消耗极小额度，可识别欠费）。

    ``timeout`` 为空时用全局超时；显式传入则单次请求用它（用于「连试多个候选
    模型、每个只给短超时」的验证策略）。

    ``token_param`` 语义同 `chat_completion`：默认 ``max_tokens``；对官方已弃用旧名、
    且与 o 系列**不兼容**的厂商（如 OpenAI 本家）由调用方传 ``max_completion_tokens``，
    否则这唯一一条探测路径仍会带旧名、被 o 系列直接 400。
    """
    url = base_url.rstrip("/") + "/chat/completions"
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}], token_param: 1}
    with make_client(request_timeout=timeout) as client:
        resp = _request_with_retry(
            client, "POST", url,
            headers={
                **(extra_headers or {}),
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
        )
    return _interpret_chat(resp)


# ── 响应判定 ─────────────────────────────────────────────

# 「HTTP 200 但正文是鉴权失败」的常见文案：z.ai / bigmodel 的 Anthropic 兼容
# `/v1/models` 会这么回（`{"code":401,"msg":"token expired or incorrect"}`），
# 只看状态码会把过期 Key 判成「有效」。这里只匹配鉴权语义，避免把模型名错误等
# 业务失败误判成 Key 失效。
_AUTH_FAILURE_HINTS = (
    "token", "api key", "apikey", "api_key", "access key", "authentication",
    "authorization", "unauthorized", "forbidden", "令牌", "密钥", "鉴权",
    "认证", "未授权",
)

# **HTTP 400 里明确指向「Key 本身无效」的文案**（大小写不敏感）。
# 400 通常是请求参数问题，但兼容接口/中转站也会用它回鉴权失败——实测两条：
#   · 某兼容接口 400 `{"error":{"message":"Please pass a valid API key"}}`
#   · 百度千帆 400/401 `invalid_iam_token`
# 这类必须判 invalid，否则会被 `_unconfirmed` 归成 error，让用户以为「只是没验证成功」。
# 只收**鉴权语义明确**的短语；`model` / `parameter` 等请求级文案不在此列。
_AUTH_FAILURE_MESSAGES = (
    "invalid api key",
    "api key not valid",
    "please pass a valid api key",
    "invalid_iam_token",
    "incorrect api key",
    "invalid_api_key",
    "api key is invalid",
    "api key invalid",
    "token expired",
)


def _is_auth_failure_text(text: str) -> bool:
    """正文是否包含明确的「鉴权失败」文案（大小写不敏感）。"""
    lowered = (text or "").lower()
    return any(phrase in lowered for phrase in _AUTH_FAILURE_MESSAGES)


# 4xx 响应体里**明确指向凭据本身无效**的证据（大小写不敏感）。
# 只收两类：
#   1) 机器可读错误码：``invalid_api_key`` / ``invalid_client`` / ``invalid_token`` /
#      ``invalid_grant`` / ``unauthorized_client`` / ``authentication_error`` 等；
#   2) 明确点名 API Key 的固定错误文案（如 relay 的 ``Incorrect API key provided``）。
# 不收泛化的认证状态词 / 自然语言短语（``unauthorized`` / ``unauthenticated`` /
# ``authentication failed`` / ``invalid credentials`` / ``token expired`` /
# ``forbidden`` 等）：WAF、反向代理与通用网关都会这么写，裸 401/403 据此判
# invalid 是假红（比漏报更坑人）。
_CREDENTIAL_INVALID_MARKERS = (
    "invalid_api_key",
    "invalid api key",
    "invalid api-key",
    "invalidapikey",
    "api key not valid",
    "please pass a valid api key",
    "incorrect api key",
    "api key is invalid",
    "api key invalid",
    "api key status is not active",
    "invalid_iam_token",
    "invalid_client",
    "invalid_credentials",
    "invalid_token",
    "token_expired",
    "key_expired",
    "api key required for remote api access",
    "token is invalid",
    "invalid key",
    "api key doesn't exist",
    "api key does not exist",
    "authentication_error",
    "invalid_grant",
    "unauthorized_client",
    "expired_key",
    "expired key",
    "身份验证失败",
    "tidak valid",
)

# 单看一个字段不足以判 invalid、但固定配对后属于凭据失效证据的组合。
# NewAPI 的 401 用 ``type=new_api_error`` + ``message="Invalid token …"`` 表示令牌失效；
# 裸 ``Invalid token`` 是通用/WAF 也会写的自然语言，不能单独作为证据。
_INVALID_EVIDENCE_PAIRS = (
    ("new_api_error", "invalid token"),
)


def _collect_json_strings(value) -> list[str]:
    """递归收集解析后 JSON 结构中的所有字符串**值**（dict / list 都下钻）。"""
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


def _credential_invalid_evidence(payload, snippet: str) -> bool:
    """4xx 响应体是否**明确**指向凭据无效。

    - 可解析的 JSON（对象 / 数组 / 顶层字符串）：递归收集其中所有字符串值，
      **逐个字符串值独立匹配**机器可读错误码 / 明确点名 API Key 的文案，不跨字段拼接
      （避免 ``{"error":"invalid","field":"api key"}`` 或 ``["invalid","api key"]``
      拼出 ``invalid api key``）；解析后的字符串值也覆盖原始 JSON 里的 Unicode 转义；
      泛化的 ``unauthorized`` / ``unauthenticated`` 等自然语言不算证据；
    - 非 JSON（HTML / 纯文本）：只接受 ``invalid_api_key`` / ``invalid_client`` 这类
      不可能出现在普通 WAF 页面上的短语。

    空正文、只有状态码的裸 401/403 一律**不算**证据，交由调用方判 error。
    """
    if isinstance(payload, (dict, list, str)):
        texts = [text.lower() for text in _collect_json_strings(payload)]
        if any(
            marker in text
            for text in texts
            for marker in _CREDENTIAL_INVALID_MARKERS
        ):
            return True
        # 成对证据仍要求每个短语各自出现在某个字符串值里（不跨值拼接字符）。
        return any(
            any(left in text for text in texts)
            and any(right in text for text in texts)
            for left, right in _INVALID_EVIDENCE_PAIRS
        )
    lowered = (snippet or "").lower()
    return any(marker in lowered for marker in (
        "invalid_api_key", "invalid_client", "invalid_token", "invalid_credentials",
    ))


def _structured_denial(status: int, payload):
    """仅在同一错误对象内匹配类型与文案，不从裸状态码或网关文本推断。"""
    if not isinstance(payload, dict):
        return None
    error = payload.get("error", payload)
    if not isinstance(error, dict):
        return None
    kind = str(error.get("type") or "").lower()
    code = str(error.get("code") or "").lower()
    message = str(error.get("message") or "").strip().lower()
    if status == 401 and (
        "authentication_failed" in (kind, code)
        or (kind == "authorized_error" and message.startswith("login fail")
            and (code == "1004" or "1004" in message))
        or (kind == "invalid_request_error" and message.startswith("invalid authentication credentials"))
    ):
        return VerifyResult(status="invalid", message="凭证无效 (HTTP 401)")
    if status == 403 and (
        (kind in ("permission_error", "new_api_error") and (
            message.startswith("workspace access denied")
            or message.startswith("no permission to access")
        ))
        or (kind == "new_api_error" and "无权限" in message)
    ):
        return VerifyResult(status="restricted", message="当前凭证无权访问该资源 (HTTP 403)")
    # DashScope：Key 已被识别，但当前出口 IP 不在该 API Key 的访问白名单内。
    if status == 403 and "ip access denied" in message and (
            "api-key restriction" in message or "api key restriction" in message):
        return VerifyResult(
            status="restricted",
            message="Key 有效，但当前 IP 不在该 API Key 的访问白名单内 (HTTP 403)",
        )
    return None


def _models_success_shape(payload) -> bool:
    """GET /models 类探针的预期成功结构：含 ``data`` 或 ``models`` 列表。"""
    if not isinstance(payload, dict):
        return False
    return (isinstance(payload.get("data"), list)
            or isinstance(payload.get("models"), list))


def _chat_success_shape(payload) -> bool:
    """对话探针的预期成功结构（OpenAI ``choices`` / Anthropic ``content``）。"""
    if not isinstance(payload, dict):
        return False
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        return True
    # Anthropic /v1/messages：content 块列表，或 type=message / msg_ 身份字段
    content = payload.get("content")
    if isinstance(content, list) and content:
        return True
    if str(payload.get("type") or "").lower() == "message":
        return True
    return str(payload.get("id") or "").startswith("msg_")


def _responses_success_shape(payload) -> bool:
    """OpenAI Responses 探针的预期成功结构：``output`` 列表 / response 身份字段。"""
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get("output"), list):
        return True
    if str(payload.get("object") or "").lower() == "response":
        return True
    return str(payload.get("id") or "").startswith("resp_")


def _business_auth_error(payload) -> str:
    """从 HTTP 200 的正文里识别鉴权失败；无鉴权语义返回空串。"""
    if not isinstance(payload, dict):
        return ""
    nodes = [payload]
    for key in ("error", "base_resp"):
        node = payload.get(key)
        if isinstance(node, dict):
            nodes.append(node)
    # 1) 明确的业务码 401/403（有的网关用 200 包着它返回）
    for node in nodes:
        for code_key in ("code", "status", "status_code", "error_code"):
            raw = node.get(code_key)
            if raw is None or isinstance(raw, bool):
                continue
            if str(raw).strip() in ("401", "403"):
                message = (node.get("msg") or node.get("message")
                           or payload.get("msg") or payload.get("message") or "")
                return str(message).strip()[:200] or f"业务码 {raw}"
    # 2) success=false / error 对象 + 鉴权文案
    parts = []
    for node in nodes:
        for key in ("msg", "message", "error_message", "errorMsg", "detail", "status_msg"):
            value = node.get(key)
            if value:
                parts.append(str(value))
    message = " ".join(parts).strip()
    if not message:
        return ""
    # 逐字段匹配鉴权语义，不能把不同字段拼成人为短语（如 access + key）。
    auth_hint = any(hint in text.lower() for text in parts for hint in _AUTH_FAILURE_HINTS)
    if not auth_hint:
        return ""
    if payload.get("success") is False or isinstance(payload.get("error"), dict):
        return message[:200]
    return ""


def _interpret_simple(resp: httpx.Response) -> VerifyResult:
    """简单 GET 探针（models 类）的通用判定。"""
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    snippet = body_snippet(resp)
    if status == 200:
        auth_error = _business_auth_error(payload)
        if auth_error:
            return VerifyResult(
                status="invalid",
                message=f"凭证无效（HTTP 200 但业务返回鉴权失败）：{auth_error}",
            )
        # 200 不等于成功：必须看到预期的模型列表结构。HTML / `{}` / `{"success":false}`
        # / `{"error":"…"}` 都是上游异常或网关拦截，不能判 valid。
        if not _models_success_shape(payload):
            message = "验证端点返回了非预期内容（HTTP 200，缺少模型列表 data/models）"
            if snippet:
                message = f"{message}: {snippet}"
            return VerifyResult(status="error", message=message)
        return VerifyResult(status="valid", message="凭证有效", account_info=_extract_account_info(payload))
    # 5xx 一律是服务端故障：不能再被「欠费 / 订阅」等关键字引向 valid 或 invalid。
    if 500 <= status <= 599:
        message = f"服务端故障 (HTTP {status})"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    # 402 / 欠费 / 额度不足：Key 已被识别，只是账户不能继续用。
    # 这一步必须放在 401/403 之前：部分中转站把欠费也包在 403 里。
    if status == 402 or is_insufficient_balance(snippet):
        return VerifyResult(
            status="valid",
            message=f"凭证有效，但账户欠费或无可用额度 (HTTP {status})",
        )
    # 有 Key、但该分组没有可用订阅/套餐：同样不是密钥无效。
    if is_subscription_missing(snippet):
        return VerifyResult(status="valid", message="凭证有效，但无可用订阅/套餐")
    if status in (401, 403):
        # **裸 401/403 不能判 invalid**：WAF / 反向代理 / 上游故障都会回这两个码。
        # 只有响应体明确指向凭据无效（invalid_api_key / invalid_client / invalid_token
        # 等机器可读码）才是 invalid；泛化的 unauthorized 等文案认不出，归 error。
        if _credential_invalid_evidence(raw_payload, snippet):
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
        # Key 被识别、但账号需实名认证：归 restricted（有效但受限），让人去平台实名。
        if is_identity_verification_required(snippet):
            return VerifyResult(
                status="restricted",
                message=f"Key 有效，但账号需完成实名认证后才能使用 (HTTP {status})",
            )
        denial = _structured_denial(status, raw_payload)
        if denial is not None:
            return denial
        message = (f"无法确认凭证状态 (HTTP {status})：响应未明确指向凭据无效，"
                   f"可能来自 WAF/代理或上游异常")
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    if status == 400 and (_is_auth_failure_text(snippet)
                          or _credential_invalid_evidence(raw_payload, snippet)):
        # 与 `_interpret_chat` 同一套 400 鉴权证据口径（兼容接口 / 百度千帆等），
        # 同样识别顶层非对象 JSON、Unicode 转义与机器码。
        return VerifyResult(
            status="invalid",
            message=f"凭证无效（HTTP 400 鉴权失败）：{snippet}",
        )
    if status == 429:
        # **429 不能判 valid**：GET /models 的 429 只说明端点限流，鉴权是否通过并未被证明
        # （中转站常先限流、后鉴权，直接判 valid 会产生假阳性；百度千帆曾出现 429 但外部
        # 实测 401 invalid_iam_token）。归 restricted：密钥可能有效但受限，需复核。
        return VerifyResult(
            status="restricted",
            message="端点返回限流（HTTP 429），未能完成鉴权确认；密钥可能有效但受限",
        )
    if status in (404, 405):
        message = (f"该端点未提供 /models，无法确认凭证；可填写「探测使用的模型」后"
                   f"改用对话验证 (HTTP {status})")
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    return _unconfirmed(status, snippet)


# 「密钥没问题、是**请求本身**被拒」的业务码：命中就报「有效 + 具体原因」，
# 而不是含糊的「无法确认凭证状态」。**按业务码判，不按文案**——智谱官方错误码表
# （docs.bigmodel.cn/cn/api/api-code）里 `1113` 写的是「您的账户已欠费，请充值后重试」，
# 线上实际回的是「余额不足或无可用资源包,请充值。」，同一个码两套文案。
#   1211 模型不存在 / 1221 API 已下线 / 1222 API 不存在 / 1261 Prompt 超长 /
#   1301 内容被安全审核拦截
_REQUEST_LEVEL_CODES = frozenset({"1211", "1221", "1222", "1261", "1301"})


def _error_code(payload) -> str:
    """取错误响应体里的业务码（`{"error":{"code": …}}`）；取不到返回空串。"""
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if isinstance(err, dict) and err.get("code") is not None:
        return str(err["code"]).strip()
    return ""


def _interpret_chat(resp: httpx.Response) -> VerifyResult:
    """chat 探针判定：额外识别 429 余额不足（欠费）与速率限制。"""
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    snippet = body_snippet(resp)
    if status == 200:
        auth_error = _business_auth_error(payload)
        if auth_error:
            return VerifyResult(
                status="invalid",
                message=f"凭证无效（HTTP 200 但业务返回鉴权失败）：{auth_error}",
            )
        # 200 必须带预期的对话成功结构；HTML / `{}` / 业务失败信封一律 error。
        if not _chat_success_shape(payload):
            message = "对话端点返回了非预期内容（HTTP 200，缺少 choices/content 等成功结构）"
            if snippet:
                message = f"{message}: {snippet}"
            return VerifyResult(status="error", message=message)
        return VerifyResult(status="valid", message="凭证有效", account_info=_extract_account_info(payload))
    # 5xx 一律服务端故障，不参与 valid/invalid 判定。
    if 500 <= status <= 599:
        message = f"服务端故障 (HTTP {status})"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    # 400 不一定是「密钥有问题」。智谱那批码说明**密钥有效、是请求本身被拒**
    # （模型名写错 / 接口下线 / prompt 超长 / 内容被审核），报成「无法确认凭证状态」
    # 会把用户往「是不是 key 填错了」的方向引 —— 那是**假异常**。
    code = _error_code(payload)
    if status == 400 and code in _REQUEST_LEVEL_CODES:
        return VerifyResult(status="valid", message=f"凭证有效，但请求被拒（{code}）：{snippet}")
    if status == 400 and (_is_auth_failure_text(snippet)
                          or _credential_invalid_evidence(raw_payload, snippet)):
        # 与 `_interpret_simple` 同一套 400 鉴权文案（兼容接口 / 百度千帆等）。
        return VerifyResult(
            status="invalid",
            message=f"凭证无效（HTTP 400 鉴权失败）：{snippet}",
        )
    if is_subscription_missing(snippet):
        return VerifyResult(status="valid", message="凭证有效，但无可用订阅/套餐")
    if status in (401, 403):
        # 先读响应体，认得出欠费就报「有效 + 账户欠费」；否则只有明确证据才 invalid，
        # 裸 401/403 一律 error（WAF / 代理 / 上游故障都可能）。
        if is_insufficient_balance(body_snippet(resp)):
            return VerifyResult(status="valid", message="凭证有效，但账户欠费或无可用额度")
        if _credential_invalid_evidence(raw_payload, snippet):
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
        # Key 被识别、但账号需实名认证：同 `_interpret_simple`，归 restricted。
        if is_identity_verification_required(snippet):
            return VerifyResult(
                status="restricted",
                message=f"Key 有效，但账号需完成实名认证后才能使用 (HTTP {status})",
            )
        denial = _structured_denial(status, raw_payload)
        if denial is not None:
            return denial
        message = (f"无法确认凭证状态 (HTTP {status})：响应未明确指向凭据无效，"
                   f"可能来自 WAF/代理或上游异常")
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)
    if status == 429:
        if is_insufficient_balance(snippet):
            # 欠费不算失效：密钥本身有效，仅账户余额不足
            return VerifyResult(status="valid", message="凭证有效，但账户欠费或无可用资源包")
        if is_subscription_missing(snippet):
            # 智谱 GLM Coding Plan 到期 / 未开通也走 429（code 1309），不是限流
            return VerifyResult(status="valid", message="凭证有效，但无可用订阅/套餐")
        return VerifyResult(status="valid", message="凭证有效，但触发速率限制 (HTTP 429)")
    if status == 402:
        # 402 Payment Required：欠费不算失效
        return VerifyResult(status="valid", message="凭证有效，但账户欠费或无可用额度 (HTTP 402)")
    return _unconfirmed(status, snippet)


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def is_insufficient_balance(text: str) -> bool:
    """文本里是否表示「欠费 / 余额不足 / 无可用额度」。

    各协议通用；子插件自己实现 ``quota_probe`` 时直接复用这个判定（另可按需叠加厂商
    专属错误码，如华为云 MaaS 的 81004）。

    **先排除限流**：同一个词在不同厂商的含义可能相反——百炼的 ``insufficient_quota``
    出现在 ``Throttling.AllocationQuota``（**限流**）里，而 OpenAI 的 ``insufficient_quota``
    是**欠费**。命中限流关键字就直接返回 False，否则会把「被限流」误报成「欠费」。

    **只排除英文限流词，中文侧刻意不加泛词**：智谱的 ``1316/1317`` 原文是
    「主账号**余额不足**，无法使用超额按量付费。您的**限额**将在…重置」——它**同时**含
    「余额不足」和「限额/使用上限」，若把 `限额`、`使用上限` 当限流词先排除，就会把这条
    真·余额问题误判成限流。而智谱其余那些纯额度码（``1308 已达到 N 使用上限``、
    ``1318–1321 消费上限``）本来就不含任何欠费词，返回 False 是对的，不需要额外规则。
    """
    lowered = (text or "").lower()
    if any(kw in lowered for kw in _THROTTLING_KEYWORDS):
        return False
    return any(kw in lowered for kw in _INSUFFICIENT_BALANCE_KEYWORDS)


def is_subscription_missing(text: str) -> bool:
    """文本是否表示「Key 被识别、但没有可用订阅/套餐」。

    这类 403 与「密钥无效」必须分开：前者是账户/套餐问题，判成 invalid 会让人
    去重发 Key，实际应该去开通或续费。
    """
    lowered = (text or "").lower()
    return any(kw in lowered for kw in _SUBSCRIPTION_KEYWORDS)


def _extract_account_info(payload: Any) -> Optional[dict]:
    """从响应中提取账号信息（organization / org_id）。

    LLM 的「附加信息」只展示余额 / 使用率；余额由各厂商 plugin.py 自行查询后合并。
    """
    if not isinstance(payload, dict):
        return None
    info: dict[str, Any] = {}
    for key in ("organization", "org_id"):
        if payload.get(key):
            info[key] = payload[key]
    return info or None
