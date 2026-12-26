"""Mistral AI 插件验证与操作测试（全部 mock，不联网）。"""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

from backend.plugin_sdk import VerifyResult  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "mistral_plugin_test", LLM_DIR / "mistral" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

BASE_URL = "https://api.mistral.ai/v1"
DATA = {"base_url": BASE_URL, "api_key": "test-key"}


def test_validate_requires_api_key():
    assert plugin.validate({}) == ["配置数据为空"]
    assert "API Key 不能为空" in plugin.validate({"api_key": "   "})
    assert plugin.validate({"api_key": "k"}) == []


def test_verify_passes_through_probe_results():
    for status in ("valid", "invalid", "error"):
        expected = VerifyResult(status=status, message="probe")
        with patch.object(plugin, "probe_openai_models", return_value=expected) as probe:
            result = plugin.verify(DATA)
        assert result is expected
        probe.assert_called_once_with(BASE_URL, "test-key")


def test_verify_uses_default_base_url_and_short_circuits_missing_key():
    with patch.object(plugin, "probe_openai_models", return_value=VerifyResult("valid", "ok")) as probe:
        plugin.verify({"api_key": "test-key"})
    probe.assert_called_once_with(plugin.DEFAULT_BASE_URL, "test-key")
    with patch.object(plugin, "probe_openai_models") as probe:
        result = plugin.verify({"api_key": "  "})
    assert result.status == "invalid"
    probe.assert_not_called()


def test_list_models_uses_base_url_key_and_force():
    with patch.object(plugin, "fetch_models", return_value=["m1"]) as fetch:
        assert plugin.list_models(DATA, force=True) == ["m1"]
    fetch.assert_called_once_with("openai", BASE_URL, "test-key", True)
    with patch.object(plugin, "fetch_models", return_value=["m2"]) as fetch:
        assert plugin.list_models({"api_key": "test-key"}) == ["m2"]
    fetch.assert_called_once_with("openai", plugin.DEFAULT_BASE_URL, "test-key", False)


def test_actions_only_with_api_key():
    assert plugin.actions({}) == []
    assert plugin.actions({"api_key": ""}) == []
    assert plugin.actions(DATA) == [
        {"id": "chat", "name": "简单对话", "kind": "chat", "model": ""},
    ]


def test_run_action_chat_delegates_and_auto_resolves_model():
    messages = [{"role": "user", "content": "hi"}]
    with patch.object(plugin, "chat_completion", return_value={"ok": True, "output": "hi"}) as chat, \
            patch.object(plugin, "resolve_chat_model", return_value="model-a") as resolve:
        result = plugin.run_action("chat", {"model": "", "messages": messages}, DATA)
    assert result == {"ok": True, "output": "hi"}
    assert resolve.call_args.args[0] == ""
    assert callable(resolve.call_args.args[1])
    chat.assert_called_once_with(BASE_URL, "test-key", "model-a", messages, protocol="openai")


def test_run_action_errors():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    with patch.object(plugin, "resolve_chat_model", return_value=""):
        assert plugin.run_action("chat", {}, DATA) == {
            "ok": False, "error": "无法确定模型：请先选择模型（自动获取模型列表失败）"}


def test_stream_action_delegates():
    messages = [{"role": "user", "content": "hi"}]
    delta_calls = []
    def on_delta(text):
        delta_calls.append(text)
    with patch.object(plugin, "chat_completion_stream", return_value={"ok": True, "output": "ok"}) as stream, \
            patch.object(plugin, "resolve_chat_model", return_value="model-b"):
        result = plugin.stream_action("chat", {"model": "m", "messages": messages}, DATA, on_delta)
    assert result == {"ok": True, "output": "ok"}
    assert delta_calls == []
    stream.assert_called_once_with(
        BASE_URL, "test-key", "model-b", messages,
        protocol="openai", on_delta=on_delta)
    assert plugin.stream_action("nope", {}, DATA, on_delta) == {"ok": False, "error": "未知操作"}
    with patch.object(plugin, "resolve_chat_model", return_value=""):
        assert plugin.stream_action("chat", {}, DATA, on_delta) == {
            "ok": False, "error": "无法确定模型：请先选择模型（自动获取模型列表失败）"}


def test_display_summary_and_defaults():
    assert plugin.DEFAULT_BASE_URL == BASE_URL
    assert plugin.get_display_summary(DATA) == f"{plugin.NAME} | {BASE_URL}"
    assert plugin.quota_probe is not None
