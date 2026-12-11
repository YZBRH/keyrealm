"""兼容接口插件：/models 404/405 的对话回退与 400 鉴权结论。

运行：.venv/bin/python tests/test_compatible_classify.py
"""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

import llm_protocols  # noqa: E402
from backend.plugin_sdk import VerifyResult  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "compat_classify_test", LLM_DIR / "openai_compatible" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


def _base_data(**extra):
    data = {"api_style": "openai", "base_url": "https://relay.example/v1",
            "api_key": "sk-test"}
    data.update(extra)
    return data


def _verify(data, models_result, chat_result=None):
    """执行 verify，同时把两个探针与余额查询替换为桩。"""
    models_mock = Mock(return_value=models_result)
    chat_mock = Mock(return_value=chat_result)
    with patch.object(plugin, "probe_openai_models", models_mock), \
            patch.object(plugin, "probe_openai_chat", chat_mock), \
            patch.object(plugin, "_fetch_balance", lambda *a, **k: None):
        result = plugin.verify(data)
    return result, models_mock, chat_mock


def test_models_404_with_probe_model_uses_chat_conclusion():
    models = VerifyResult(status="error", message="无法确认凭证状态 (HTTP 404)")
    chat = VerifyResult(status="valid", message="凭证有效")
    result, _, chat_mock = _verify(_base_data(probe_model="gpt-4o-mini"), models, chat)

    assert result.status == "valid"
    chat_mock.assert_called_once()
    args, kwargs = chat_mock.call_args
    assert args == ("https://relay.example/v1", "sk-test", "gpt-4o-mini")
    assert kwargs.get("token_param") == plugin.TOKEN_PARAM == "max_completion_tokens"


def test_models_405_with_probe_model_uses_chat_invalid():
    models = VerifyResult(status="error", message="无法确认凭证状态 (HTTP 405)")
    chat = VerifyResult(status="invalid", message="凭证无效 (HTTP 401)")
    result, _, chat_mock = _verify(_base_data(probe_model="gpt-4o-mini"), models, chat)

    assert result.status == "invalid"
    assert result.message == "凭证无效 (HTTP 401)"
    chat_mock.assert_called_once()


def test_models_404_without_probe_model_asks_for_model():
    models = VerifyResult(status="error", message="无法确认凭证状态 (HTTP 404)")
    result, _, chat_mock = _verify(_base_data(), models)

    assert result.status == "error"
    assert "探测使用的模型" in result.message
    chat_mock.assert_not_called()


def test_models_valid_does_not_trigger_chat_and_keeps_org_info():
    models = VerifyResult(status="valid", message="凭证有效",
                          account_info={"organization": "org-42"})
    result, _, chat_mock = _verify(_base_data(probe_model="gpt-4o-mini"), models)

    assert result.status == "valid"
    assert result.account_info["organization"] == "org-42"
    chat_mock.assert_not_called()


def test_chat_fallback_keeps_models_account_info():
    models = VerifyResult(status="error", message="无法确认凭证状态 (HTTP 404)",
                          account_info={"organization": "org-42"})
    chat = VerifyResult(status="valid", message="凭证有效")
    result, _, chat_mock = _verify(_base_data(probe_model="gpt-4o-mini"), models, chat)

    assert result.status == "valid"
    assert result.account_info["organization"] == "org-42"
    chat_mock.assert_called_once()


def test_chat_fallback_request_error_keeps_original_error():
    models = VerifyResult(status="error", message="无法确认凭证状态 (HTTP 404)")
    chat = VerifyResult(status="error",
                        message="验证模型不可用，无法确认凭据（HTTP 400）：model_not_found")
    result, _, chat_mock = _verify(_base_data(probe_model="no-such-model"), models, chat)

    assert result.status == "error"
    assert "HTTP 404" in result.message
    assert "no-such-model" in result.message
    assert "model_not_found" in result.message
    chat_mock.assert_called_once()


def test_models_400_auth_invalid_passes_through():
    models = VerifyResult(
        status="invalid",
        message="凭证无效 (HTTP 400): Please pass a valid API key")
    result, _, chat_mock = _verify(_base_data(probe_model="gpt-4o-mini"), models)

    assert result.status == "invalid"
    assert "Please pass a valid API key" in result.message
    chat_mock.assert_not_called()


def test_chat_fallback_400_auth_invalid_passes_through():
    models = VerifyResult(status="error", message="无法确认凭证状态 (HTTP 404)")
    chat = VerifyResult(
        status="invalid",
        message="凭证无效 (HTTP 400): Please pass a valid API key")
    result, _, chat_mock = _verify(_base_data(probe_model="gpt-4o-mini"), models, chat)

    assert result.status == "invalid"
    assert "Please pass a valid API key" in result.message
    chat_mock.assert_called_once()


class _FakeClient:
    """给 llm_protocols 用：/models 回 404，chat/completions 回 400 鉴权失败。"""

    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        if url.endswith("/models"):
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(
            400, json={"error": {"message": "Please pass a valid API key"}})


def test_plugin_path_400_auth_text_becomes_invalid():
    """不 mock 探针：走真实协议判定，确认 400 鉴权文案经插件路径得到 invalid。"""
    client = _FakeClient()
    with patch.object(llm_protocols, "make_client", lambda *a, **k: client):
        result = plugin.verify(_base_data(probe_model="gpt-4o-mini"))

    assert result.status == "invalid"
    assert "Please pass a valid API key" in result.message
    assert any(url.endswith("/chat/completions") for _, url in client.calls)


def test_anthropic_fallback_unchanged():
    fallback = Mock(return_value=VerifyResult(status="valid", message="凭证有效（deepseek-chat）"))
    with patch.object(plugin, "probe_anthropic_models",
                      lambda *a, **k: VerifyResult(
                          status="error", message="无法确认凭证状态 (HTTP 404)")), \
            patch.object(plugin, "probe_anthropic_messages", fallback), \
            patch.object(plugin, "_fetch_balance", lambda *a, **k: None):
        result = plugin.verify({
            "api_style": "anthropic", "base_url": "https://api.deepseek.com/anthropic",
            "api_key": "sk-test",
        })

    assert result.status == "valid"
    assert "deepseek-chat" in result.message
    fallback.assert_called_once()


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
