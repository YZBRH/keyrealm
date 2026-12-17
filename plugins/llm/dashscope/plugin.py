"""阿里云百炼 DashScope API Key 验证插件（plugins/llm/ 类别下的独立子插件）。

参考文档：https://help.aliyun.com/zh/dashscope/developer-reference/api-details
参考文档：https://help.aliyun.com/zh/model-studio/base-url

支持两种 Key：

- 普通按量付费 Key：`sk-…`，使用标准百炼端点（北京 / 新加坡）；
- Token Plan 套餐 Key：`sk-sp-…`，**只能**使用套餐所在地域的
  `https://token-plan.<region>.maas.aliyuncs.com/compatible-mode/v1`，与地域强绑定；
  打到标准百炼端点或错误地域都会 401。套餐额度只能通过阿里云 AK/SK 查控制台，
  推理 Key 本身没有额度接口（见 Keyrealm 的 New API / DashScope 账务审计结论）。

另外识别 **MaaS 专属端点**（`https://llm-<id>.<region>.maas.aliyuncs.com/api/v1`，
控制台为单个 MaaS 服务生成的推理端点）：它不是 OpenAI 兼容形状，`GET {base}/models`
回的是 `{"code":null,"success":true,"output":{"total":…,"models":[{"model":…}]}}`——
按该形状判 valid（附加信息带模型数与首个模型），其余形态仍走通用判定。
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import urlsplit

from backend.plugin_sdk import VerifyResult, guarded, json_any
from llm_common import make_quota_probe
from llm_protocols import (probe_models_response, chat_completion, fetch_models,
                           chat_completion_stream, resolve_chat_model)

NAME = "阿里云百炼 DashScope"
DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
PROTOCOL = "openai_models"

# 该兼容端点使用 `max_completion_tokens`；`max_tokens` 已标记为 deprecated。
# `chat_completion`、`chat_completion_stream` 与 `make_quota_probe` 均支持 `token_param`，其它厂商保持默认值。
TOKEN_PARAM = "max_completion_tokens"

# 余额不可用时的可选校验（设置页开关，默认关闭）：发送最小对话请求判断账户状态
quota_probe = make_quota_probe(DEFAULT_BASE_URL, "openai", TOKEN_PARAM)

TOKEN_PLAN_HINTS = (
    "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
    "https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
)


def _is_token_plan_key(api_key: str) -> bool:
    """Token Plan 套餐 Key 以 ``sk-sp-`` 开头（普通按量付费为 ``sk-``）。"""
    return str(api_key or "").strip().startswith("sk-sp-")


def _is_token_plan_base(base_url: str) -> bool:
    try:
        host = (urlsplit(base_url or "").hostname or "").lower()
    except ValueError:
        return False
    return host.startswith("token-plan.") and host.endswith(".maas.aliyuncs.com")


def _is_maas_dedicated_base(base_url: str) -> bool:
    """是否 MaaS **专属**端点：``*.maas.aliyuncs.com``，但不是 token-plan、
    也不是 OpenAI 兼容路径（``/compatible-mode/``）。专属端点的路径是 ``/api/v1``。"""
    try:
        parts = urlsplit(base_url or "")
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if not host.endswith(".maas.aliyuncs.com") or host.startswith("token-plan."):
        return False
    return "compatible-mode" not in (parts.path or "").lower()


def _maas_models_result(resp) -> Optional[VerifyResult]:
    """按 MaaS 专属端点的成功形状识别：200 + ``success:true`` + ``output.models``。

    判得足够严（JSON dict、models 为非空 dict 列表、每个元素带非空 ``model`` 名），
    HTML / 网关页 / 空列表都不会误入。不匹配返回 None（交回通用判定）。
    """
    if resp.status_code != 200:
        return None
    payload = json_any(resp)
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return None
    output = payload.get("output")
    if not isinstance(output, dict):
        return None
    models = output.get("models")
    if not isinstance(models, list) or not models:
        return None
    if not all(isinstance(item, dict) and str(item.get("model") or "").strip()
               for item in models):
        return None
    first = str(models[0].get("model") or "").strip()
    info = {"models": len(models)}
    if first:
        info["first_model"] = first
    return VerifyResult(
        status="valid",
        message=f"凭证有效（MaaS 专属端点，{len(models)} 个模型）",
        account_info=info,
    )


def _probe_models(base_url: str, api_key: str) -> VerifyResult:
    """探测 /models：MaaS 专属端点先按自家形状识别，其余走通用 OpenAI 判定。"""
    result, resp = probe_models_response(base_url, api_key)
    if result.status == "error" and _is_maas_dedicated_base(base_url):
        maas = _maas_models_result(resp)
        if maas is not None:
            return maas
    return result


def _token_plan_region(base_url: str) -> str:
    try:
        host = (urlsplit(base_url or "").hostname or "").lower()
    except ValueError:
        return ""
    if host.startswith("token-plan.cn-beijing."):
        return "华北2（北京）"
    if host.startswith("token-plan.ap-southeast-1."):
        return "新加坡（国际）"
    return ""


def _token_plan_endpoint_hint() -> str:
    return "北京：" + TOKEN_PLAN_HINTS[0] + "；新加坡：" + TOKEN_PLAN_HINTS[1]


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

    if _is_token_plan_key(api_key) and not _is_token_plan_base(base_url):
        return VerifyResult(
            status="error",
            message=("这是百炼 Token Plan 套餐 Key（sk-sp-…），必须使用套餐所在地域的 Base URL。"
                     + _token_plan_endpoint_hint()),
        )

    result = _probe_models(base_url, api_key)
    plan_base = _is_token_plan_base(base_url)

    # 401 常见于「Key 与端点类型 / 地域不匹配」，给出可操作的提示，避免误判 Key 失效。
    if result.status == "invalid" and "HTTP 401" in (result.message or ""):
        if _is_token_plan_key(api_key) and plan_base:
            region = _token_plan_region(base_url) or "当前地域"
            result.message = (
                f"凭证无效 (HTTP 401)；Token Plan Key 与地域绑定，请确认 Key 签发地域与端点"
                f"（{region}）一致"
            )
        elif not _is_token_plan_key(api_key) and plan_base:
            result.message = (
                "凭证无效 (HTTP 401)；token-plan 端点是套餐 Key（sk-sp-…）专用，"
                "普通按量付费 Key 请使用标准百炼地址"
            )

    if result.status == "valid" and _is_token_plan_key(api_key):
        info = dict(result.account_info or {})
        info["plan"] = "百炼 Token Plan"
        result.account_info = info or None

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
