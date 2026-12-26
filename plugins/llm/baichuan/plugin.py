"""百川智能 API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

百川 `/v1/models` 返回 ``{"code": 0, "msg": "操作成功", "data": [{"model": "..."}]}``，
与标准 OpenAI ``data[].id`` 不同，模型列表由插件内单独解析；对话走 OpenAI 兼容
`POST {base}/chat/completions`。
"""
from __future__ import annotations

from backend.plugin_sdk import VerifyResult, guarded, log, make_client, safe_json
from llm_common import probe_model, probe_requested, quota_unknown
from llm_protocols import (
    chat_completion,
    chat_completion_stream,
    probe_openai_models,
    quota_chat_probe,
    resolve_chat_model,
)

NAME = "百川智能"
DEFAULT_BASE_URL = "https://api.baichuan-ai.com/v1"
MODELS_PATH = "/models"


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


def _verify(data: dict) -> VerifyResult:
    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return VerifyResult(status="error", message=f"厂商「{NAME}」需要填写 Base URL")

    return probe_openai_models(base_url, api_key)


@guarded
def verify(data: dict) -> VerifyResult:
    """验证 API Key 是否有效。保证不抛出异常。"""
    return _verify(data or {})


def _parse_models(payload) -> list[str]:
    """解析百川模型列表：只认业务成功（code 缺失或为 0）的 data[].model，去重保序。"""
    if not isinstance(payload, dict):
        return []
    code = payload.get("code")
    if code is not None and (isinstance(code, bool) or str(code).strip() not in ("0", "")):
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    names: list[str] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        raw = item.get("model")
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _fetch_models(base_url: str, api_key: str) -> list[str]:
    """读取百川模型列表（best-effort）；失败返回空列表。"""
    if not api_key:
        return []
    try:
        with make_client() as client:
            resp = client.get(
                base_url.rstrip("/") + MODELS_PATH,
                headers={"Authorization": f"Bearer {api_key}"},
            )
        if resp.status_code != 200:
            return []
        return _parse_models(safe_json(resp))
    except Exception:  # noqa: BLE001 - 列表失败不应影响调用方
        return []


def list_models(data: dict, force: bool = False) -> list:
    """获取该厂商可用模型列表（供「简单对话」选择模型）。"""
    data = data or {}
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    return _fetch_models(base_url, (data.get("api_key") or "").strip())


def quota_probe(data: dict):
    """验证通过后的欠费/可用性实测：模型列表不是标准 OpenAI 形状，需自己选模型。"""
    data = data or {}
    if not probe_requested(data):
        return None
    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    api_key = (data.get("api_key") or "").strip()
    if not base_url or not api_key:
        return None

    model = probe_model(data)
    if not model:
        models = _fetch_models(base_url, api_key)
        model = models[0] if models else ""
    if not model:
        log(f"欠费探测：拿不到可用的模型列表（{base_url}），无法实测")
        return quota_unknown()

    diag: dict = {}
    verdict = quota_chat_probe(base_url, api_key, "openai", model, "max_tokens",
                               diagnostics=diag)
    if verdict:
        return verdict
    if diag.get("chat_probe_error"):
        return {
            "account_info": {"chat_probe": "异常"},
            "message": f"凭证有效，但对话探测不可用（{diag['chat_probe_error']}）",
        }
    return quota_unknown()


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
