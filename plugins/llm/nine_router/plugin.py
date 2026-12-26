"""9Router API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

9Router 提供 OpenAI 兼容接口：

- 模型列表：GET {base_url}/models
- 简单对话：POST {base_url}/chat/completions

验证通过后 best-effort 请求同源 ``GET {origin}/api/version`` 展示网关版本/更新状态；
该接口失败不影响验证结论。
"""
from __future__ import annotations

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

NAME = "9Router"
DEFAULT_BASE_URL = "http://localhost:20128/v1"
PROTOCOL = "openai_models"
_VERSION_PATH = "/api/version"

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
        return ""
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _version_text(value) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, (str, int, float)):
        text = str(value).strip()
        return text if 0 < len(text) <= 64 else ""
    return ""


def _first_version(payload: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        text = _version_text(payload.get(key))
        if text:
            return text
    return ""


def _parse_version_info(payload: dict) -> dict:
    """解析 Node 版与 Go 版 /api/version 的版本字段。"""
    current = _first_version(
        payload, ("currentVersion", "version", "current_version", "current"))
    latest = _first_version(
        payload, ("latestVersion", "latest", "latest_version"))
    has_update = payload.get("hasUpdate")
    if not isinstance(has_update, bool):
        has_update = payload.get("has_update") if isinstance(payload.get("has_update"), bool) else None
    if has_update is None and current and latest:
        has_update = current != latest

    info: dict[str, str] = {}
    if current:
        info["9Router 版本"] = current
    if isinstance(has_update, bool):
        if has_update:
            info["网关更新"] = f"有新版本 {latest}" if latest else "有更新"
        else:
            info["网关更新"] = "已是最新"
    return info


def _fetch_version_info(base_url: str) -> dict:
    """best-effort 查询网关版本；失败/非 JSON 返回空 dict。"""
    origin = _origin(base_url)
    if not origin:
        return {}
    try:
        with make_client() as client:
            resp = client.get(origin + _VERSION_PATH)
        if resp.status_code != 200:
            return {}
        payload = safe_json(resp)
        return _parse_version_info(payload) if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001 - 版本查询失败绝不能影响验证结论
        return {}


def _verify(data: dict) -> VerifyResult:
    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return VerifyResult(status="error", message=f"厂商「{NAME}」需要填写 Base URL")

    result = probe_openai_models(base_url, api_key)
    if result.status == "valid":
        info = _fetch_version_info(base_url)
        if info:
            result.account_info = {**(result.account_info or {}), **info}
    return result


@guarded
def verify(data: dict) -> VerifyResult:
    """验证 API Key 是否有效。保证不抛出异常。"""
    return _verify(data or {})


def list_models(data: dict, force: bool = False) -> list:
    """获取该网关可用模型列表（供「简单对话」选择模型）。"""
    data = data or {}
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    return fetch_models("openai", base_url, (data.get("api_key") or "").strip(), force)


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 API Key 时才提供简单对话）。"""
    if not str((data or {}).get("api_key") or "").strip():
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
