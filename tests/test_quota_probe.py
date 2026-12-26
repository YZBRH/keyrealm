"""对话实测（quota_probe）：余额可用但对话失效时不能仍判 valid。"""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

# 插件目录里的模块以裸名互相 import（llm_common / llm_protocols），按真实插件加载方式引入。
import llm_protocols  # noqa: E402

from backend import plugin_manager  # noqa: E402
from backend.plugin_sdk import VerifyResult  # noqa: E402


def _probe(chat_results):
    results = list(chat_results)

    def fake_chat(*args, **kwargs):
        return results.pop(0)

    with patch.object(llm_protocols, "_probe_model_candidates", lambda *a, **k: ["m1", "m2"]), \
            patch.object(llm_protocols, "chat_completion", fake_chat):
        return llm_protocols.quota_chat_probe("http://relay.example/v1", "sk-test")


def test_auth_failure_marks_invalid():
    result = _probe([
        {"ok": False, "error": "鉴权或请求错误 (HTTP 401): Authentication Fails, api key invalid"},
        {"ok": False, "error": "鉴权或请求错误 (HTTP 401): Authentication Fails, api key invalid"},
    ])
    assert result["status"] == "invalid"
    assert "鉴权" in result["message"]


def test_relay_no_channel_is_model_pool_unavailable_not_error():
    # 中转模型池「无可用渠道」与 new-api 的 No available accounts 同属模型路由层，
    # 不再把已通过的凭据覆盖成 error。
    result = _probe([
        {"ok": False, "error": "HTTP 503: 无可用渠道"},
        {"ok": False, "error": "HTTP 503: 无可用渠道"},
    ])
    assert result is None


def test_provider_temporarily_unavailable_is_model_pool_unavailable_not_error():
    # 9Router 上游 provider 暂时不可用：同属模型路由/渠道层，不是客户端 Key 无效。
    result = _probe([
        {"ok": False, "error": (
            '服务端故障 (HTTP 503): {"error":{"message":"provider temporarily '
            'unavailable","type":"server_error"}}')},
        {"ok": False, "error": (
            '服务端故障 (HTTP 503): {"error":{"message":"PROVIDER TEMPORARILY '
            'UNAVAILABLE","type":"server_error"}}')},
    ])
    assert result is None


def test_rate_limit_stays_unconfirmed():
    result = _probe([
        {"ok": False, "error": "HTTP 429: rate limited"},
        {"ok": False, "error": "请求超时（20 秒）"},
    ])
    assert result is None


def test_success_marks_chat_probe_available():
    result = _probe([{"ok": True, "output": "hi"}])
    assert result == {"account_info": {"chat_probe": "可用"}}


def _apply(module, account_info):
    result = VerifyResult(status="valid", message="凭证有效", account_info=account_info)
    plugin_manager._apply_quota_probe("llm_test", module, {}, result)
    return result


def test_probe_skipped_when_balance_known():
    module = SimpleNamespace(
        quota_probe=lambda data: {"status": "invalid", "message": "对话鉴权失败"})
    result = _apply(module, {"balance": 100, "currency": "USD"})
    assert result.status == "valid"
    assert result.message == "凭证有效"
    assert result.account_info == {"balance": 100, "currency": "USD"}


def test_probe_skipped_when_plan_known():
    for info in ({"plan": "不限额度"}, {"套餐": "GLM Coding Lite"},
                 {"五小时剩余": "56%"}, {"usage_label": "已消耗 $1.00"}):
        result = _apply(SimpleNamespace(
            quota_probe=lambda data: {"status": "invalid", "message": "对话鉴权失败"}), info)
        assert result.status == "valid", info


def test_probe_runs_without_billing_info():
    module = SimpleNamespace(
        quota_probe=lambda data: {"status": "invalid", "message": "对话鉴权失败"})
    for info in (None, {}, {"account_type": "按量付费"}):
        result = _apply(module, info)
        assert result.status == "invalid", info
        assert result.message == "对话鉴权失败"


# ── 真实误判回归：有效 Key 被 probe_chat 的模型/中转问题覆盖成 error ──

def _load_plugin(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _apply_plugin(module, data):
    result = module.verify(data)
    plugin_manager._apply_quota_probe("llm_test", module, data, result)
    return result


def test_model_not_open_and_relay_account_pool_are_unconfirmed_not_error():
    for error in (
        'HTTP 404: {"error":{"code":"ModelNotOpen","message":"Your account has not activated this model"}}',
        '鉴权或请求错误 (HTTP 400): {"error":{"code":"model_not_found","message":"no such model"}}',
        'HTTP 404: {"error":{"code":"ModelNotFound","message":"missing"}}',
        'HTTP 404: {"error":{"message":"The model `foo` does not exist"}}',
        '服务端故障 (HTTP 503): {"error":{"message":"No available accounts: no available accounts"}}',
    ):
        result = _probe([{"ok": False, "error": error}] * 2)
        assert result is None, (error, result)


def test_quota_probe_priority_5xx_insufficient_subscription():
    # 通用 5xx 即使正文带 model not found 也仍是 error。
    result = _probe([
        {"ok": False, "error": '服务端故障 (HTTP 500): {"error":{"message":"model not found"}}'}
    ] * 2)
    assert result is not None and result["status"] == "error"

    # HTTP 404 + 欠费：应判欠费而不是被 404 前缀归成模型不可用。
    result = _probe([
        {"ok": False, "error": "账户欠费或无可用额度 (HTTP 404)"}
    ] * 2)
    assert result is not None
    assert result["account_info"]["chat_probe"] == "欠费"
    assert "status" not in result

    # HTTP 404 + 无订阅：应判无订阅。
    result = _probe([
        {"ok": False,
         "error": 'HTTP 404: {"code":"SUBSCRIPTION_NOT_FOUND","message":"No active subscription"}'}
    ] * 2)
    assert result is not None
    assert result["account_info"]["chat_probe"] == "无订阅"
    assert "status" not in result


def test_quota_probe_marker_precision():
    assert llm_protocols.is_model_unavailable_error(
        "HTTP 404: not found")
    assert llm_protocols.is_model_unavailable_error(
        '服务端故障 (HTTP 503): {"error":{"code":"ModelArts.81004"}}')
    # 裸 81004 / 泛化文案 / 正文中的 http 404 不能触发模型不可用。
    for error in (
        "服务端故障 (HTTP 500): request id 81004 failed",
        "鉴权或请求错误 (HTTP 403): do not have access",
        '服务端故障 (HTTP 500): {"message":"upstream said http 404"}',
    ):
        assert not llm_protocols.is_model_unavailable_error(error), error


def test_quota_probe_stream_fallback_reclassifies_stream_error():
    def run(streamed):
        with patch.object(llm_protocols, "_probe_model_candidates", lambda *a, **k: ["m1", "m2"]), \
                patch.object(llm_protocols, "chat_completion",
                             lambda *a, **k: {
                                 "ok": False,
                                 "error": ("鉴权或请求错误 (HTTP 400): "
                                           "parameter.enable_thinking only support stream call"),
                             }), \
                patch.object(llm_protocols, "chat_completion_stream",
                             lambda *a, **k: streamed):
            return llm_protocols.quota_chat_probe("http://relay.example/v1", "sk-test")

    error = run({"ok": False, "error": "服务端故障 (HTTP 503): upstream panic"})
    assert error is not None and error["status"] == "error"

    invalid = run({"ok": False,
                   "error": '鉴权或请求错误 (HTTP 401): {"error":{"code":"invalid_api_key"}}'})
    assert invalid is not None and invalid["status"] == "invalid"


def test_quota_probe_token_expired_natural_language_not_invalid():
    result = _probe([
        {"ok": False,
         "error": '鉴权或请求错误 (HTTP 401): {"error":{"message":"token expired"}}'}
    ] * 2)
    assert result is None


def test_quota_probe_keeps_generic_5xx_as_error():
    result = _probe([{"ok": False, "error": "服务端故障 (HTTP 500): upstream panic"}] * 2)
    assert result is not None
    assert result["status"] == "error"


def test_quota_probe_bare_401_is_inconclusive_not_invalid_or_error():
    result = _probe([
        {"ok": False, "error": "鉴权或请求错误 (HTTP 401): <html>401 Unauthorized</html>"}
    ] * 2)
    assert result is None


def test_quota_probe_request_level_400_is_inconclusive_not_error():
    result = _probe([
        {"ok": False, "error": "鉴权或请求错误 (HTTP 400): unsupported parameter max_tokens"}
    ] * 2)
    assert result is None


def test_quota_probe_explicit_invalid_evidence_still_invalid():
    result = _probe([
        {"ok": False,
         "error": '鉴权或请求错误 (HTTP 401): {"error":{"code":"invalid_api_key","message":"bad key"}}'}
    ] * 2)
    assert result is not None
    assert result["status"] == "invalid"


def test_compatible_anthropic_relay_no_available_accounts_stays_valid():
    """ARTEX 形态：api_style=anthropic，10 个候选全回 503 No available accounts。"""
    compat = _load_plugin("plugins/llm/openai_compatible/plugin.py", "qp_compat")
    data = {
        "api_key": "sk-test",
        "base_url": "https://www.unisguard.top",
        "api_style": "anthropic",
        "probe_chat": True,
        "probe_model": "",
    }
    calls = []

    def fake_chat(base_url, api_key, model, *args, **kwargs):
        calls.append(model)
        return {
            "ok": False,
            "error": ('服务端故障 (HTTP 503): '
                      '{"error":{"message":"No available accounts: no available accounts"}}'),
        }

    with patch.object(compat, "probe_anthropic_models",
                      lambda *a, **k: VerifyResult(status="valid", message="凭证有效")), \
            patch.object(compat, "_fetch_balance", lambda *a, **k: None), \
            patch.object(llm_protocols, "_probe_model_candidates",
                         lambda *a, **k: ["glm-4.5", "glm-5.3-flash"]), \
            patch.object(llm_protocols, "chat_completion", fake_chat):
        result = _apply_plugin(compat, data)

    assert result.status == "valid"
    assert result.message.startswith("凭证有效，但对话探测不可用")
    assert "No available accounts" in result.message
    assert result.account_info == {"chat_probe": "异常"}
    assert len(calls) == 2


def test_glm_custom_relay_prefers_flash_and_falls_back_to_models_probe():
    """GLM 自定义/中转 + glm-5.3-flash：模型不可用时不误判 Key。"""
    glm = _load_plugin("plugins/llm/glm/plugin.py", "qp_glm")
    data = {
        "api_key": "sk-test",
        "base_url": "https://relay.example/v1",
        "probe_chat": True,
        "probe_model": "",
    }
    chat_calls = []
    models_mock = ['sentinel']

    def fake_probe_chat(base_url, api_key, model):
        chat_calls.append(model)
        return VerifyResult(
            status="error",
            message='服务端故障 (HTTP 503): {"error":{"message":"No available accounts: no available accounts"}}',
        )

    def fake_models_probe(*args, **kwargs):
        models_mock.append("called")
        return VerifyResult(status="valid", message="凭证有效")

    with patch.object(glm, "list_models", lambda d, force=False: ["glm-4.5", "glm-5.3-flash"]), \
            patch.object(glm, "probe_openai_chat", fake_probe_chat), \
            patch.object(glm, "probe_openai_models", fake_models_probe), \
            patch.object(glm, "_fetch_plan", lambda *a, **k: None), \
            patch.object(glm, "_fetch_balance", lambda *a, **k: None), \
            patch.object(llm_protocols, "_probe_model_candidates",
                         lambda *a, **k: ["glm-5.3-flash", "glm-4.5"]), \
            patch.object(llm_protocols, "chat_completion",
                         lambda *a, **k: {
                             "ok": False,
                             "error": ('服务端故障 (HTTP 503): '
                                       '{"error":{"message":"No available accounts: no available accounts"}}'),
                         }):
        result = _apply_plugin(glm, data)

    assert chat_calls == ["glm-5.3-flash"]
    assert "called" in models_mock
    assert result.status == "valid"
    assert result.message.startswith("凭证有效，但对话探测不可用")
    assert "No available accounts" in result.message
    assert result.account_info == {"chat_probe": "异常"}


def test_glm_verify_fallback_keeps_real_invalid_evidence():
    glm = _load_plugin("plugins/llm/glm/plugin.py", "qp_glm_invalid")
    data = {"api_key": "sk-bad", "base_url": "https://relay.example/v1"}
    with patch.object(glm, "list_models", lambda d, force=False: ["glm-5.3-flash"]), \
            patch.object(glm, "probe_openai_chat",
                         lambda *a, **k: VerifyResult(
                             status="invalid",
                             message='凭证无效 (HTTP 401): {"error":{"code":"invalid_api_key"}}')), \
            patch.object(glm, "probe_openai_models") as models_probe, \
            patch.object(glm, "_fetch_plan", lambda *a, **k: None), \
            patch.object(glm, "_fetch_balance", lambda *a, **k: None):
        result = glm.verify(data)
    assert result.status == "invalid"
    models_probe.assert_not_called()


def test_glm_preferred_model_order_excludes_embedding_models():
    glm = _load_plugin("plugins/llm/glm/plugin.py", "qp_glm_embed")
    assert glm._preferred_model_order(
        ["text-embedding-3-small", "glm-4.5"]) == ["glm-4.5"]
    assert glm._preferred_model_order(
        ["text-embedding-3-small", "glm-5.3-flash", "glm-4.5"])[0] == "glm-5.3-flash"

    chat_calls = []

    def fake_probe_chat(base_url, api_key, model):
        chat_calls.append(model)
        return VerifyResult(status="valid", message="凭证有效")

    with patch.object(glm, "list_models",
                      lambda d, force=False: ["text-embedding-3-small", "glm-4.5"]), \
            patch.object(glm, "probe_openai_chat", fake_probe_chat), \
            patch.object(glm, "_fetch_plan", lambda *a, **k: None), \
            patch.object(glm, "_fetch_balance", lambda *a, **k: None):
        result = glm.verify({"api_key": "sk-test",
                             "base_url": "https://relay.example/v1"})
    assert result.status == "valid"
    assert chat_calls == ["glm-4.5"]


def test_ark_model_not_open_keeps_default_credentials_valid():
    """xaut / annoval-* 形态：/models 已通过，探测唯一候选 coze 未开通 (ModelNotOpen)。"""
    ark = _load_plugin("plugins/llm/ark/plugin.py", "qp_ark_notopen")
    data = {
        "api_key": "sk-test",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "probe_chat": True,
        "probe_model": "",
    }
    with patch.object(ark, "probe_openai_models",
                      lambda *a, **k: VerifyResult(status="valid", message="凭证有效")), \
            patch.object(ark, "list_models", lambda d, force=False: ["coze-2-2-turbo-261215"]), \
            patch.object(llm_protocols, "chat_completion",
                         lambda *a, **k: {
                             "ok": False,
                             "error": ('HTTP 404: {"error":{"code":"ModelNotOpen","message":'
                                       '"Your account 2101265210 has not activated this model"}}'),
                         }):
        result = _apply_plugin(ark, data)

    assert result.status == "valid"
    assert result.message.startswith("凭证有效，但对话探测不可用")
    assert "ModelNotOpen" in result.message
    assert result.account_info == {"chat_probe": "异常"}


def test_ark_custom_base_retries_next_model_after_model_not_open():
    ark = _load_plugin("plugins/llm/ark/plugin.py", "qp_ark_retry")
    data = {
        "api_key": "sk-test",
        "base_url": "https://ark-relay.example/api/v3",
        "probe_chat": True,
        "probe_model": "ep-custom-endpoint",
    }
    calls = []

    def fake_chat(base_url, api_key, model, *args, **kwargs):
        calls.append(model)
        if model == "ep-custom-endpoint":
            return {"ok": False,
                    "error": 'HTTP 404: {"error":{"code":"ModelNotOpen","message":"not activated"}}'}
        return {"ok": True, "output": "hi"}

    with patch.object(ark, "probe_openai_models",
                      lambda *a, **k: VerifyResult(status="valid", message="凭证有效")), \
            patch.object(ark, "list_models",
                         lambda d, force=False: ["doubao-seed-1-6-flash"]), \
            patch.object(llm_protocols, "chat_completion", fake_chat):
        result = _apply_plugin(ark, data)

    assert result.status == "valid"
    assert result.account_info == {"chat_probe": "可用"}
    assert calls == ["ep-custom-endpoint", "doubao-seed-1-6-flash"]


def test_ark_list_models_prefers_doubao_chat_models_and_filters_shutdown():
    ark = _load_plugin("plugins/llm/ark/plugin.py", "qp_ark_models")
    items = [
        {"id": "coze-2-2-turbo-261215"},
        {"id": "doubao-seed-1-6-flash"},
        {"id": "text-embedding-3-large"},
        {"id": "old-doubao", "status": "Shutdown"},
    ]
    with patch.object(ark, "model_items", lambda *a, **k: items):
        names = ark.list_models({"api_key": "sk-test",
                                 "base_url": "https://ark-relay.example/api/v3"})
    assert names[0] == "doubao-seed-1-6-flash"
    assert "old-doubao" not in names
    assert names[-1] == "text-embedding-3-large"


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {exc}")
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
