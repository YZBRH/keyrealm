"""CommandCode 插件：离线 mock 验证、模型列表与对话操作。"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

from backend.plugin_sdk import VerifyResult  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "commandcode_plugin_test", LLM_DIR / "commandcode" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

BASE = "https://api.commandcode.ai/provider/v1"
DATA = {"api_key": "sk-test", "base_url": BASE}


def test_manifest_shape():
    manifest = json.loads((LLM_DIR / "commandcode" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["name"] == plugin.NAME == "CommandCode"
    assert manifest["version"] == "1.0.0"
    assert manifest["credential_type"] == "llm_commandcode"
    assert manifest["author"] == "Keyrealm"
    assert manifest["icon"] == "logo.png"
    fields = {f["key"]: f for f in manifest["fields"]}
    assert set(fields) == {"base_url", "api_key", "probe_chat", "probe_model", "notes"}
    assert fields["base_url"]["default"] == BASE
    assert fields["base_url"]["presets"] == [
        {"label": "CommandCode 官方 provider", "value": BASE}]
    assert fields["api_key"]["type"] == "password" and fields["api_key"]["sensitive"] is True
    assert fields["probe_chat"]["type"] == "checkbox"
    assert fields["probe_model"]["type"] == "model"


def test_validate_requires_api_key():
    assert plugin.validate(None) == ["配置数据为空"]
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"base_url": "https://example.test/v1"}) == ["API Key 不能为空"]
    assert plugin.validate({"base_url": "https://example.test/v1", "api_key": "  "}) == [
        "API Key 不能为空"]
    assert plugin.validate({"api_key": "sk-test"}) == []
    assert plugin.validate({"api_key": "sk-test", "base_url": BASE}) == []


def test_verify_uses_openai_models_probe():
    expected = VerifyResult(status="valid", message="凭证有效")
    with patch.object(plugin, "probe_openai_models", return_value=expected) as probe:
        result = plugin.verify(DATA)
    probe.assert_called_once_with(BASE, "sk-test")
    assert result is expected

    custom = "https://example.test/provider/v1"
    with patch.object(plugin, "probe_openai_models",
                      return_value=VerifyResult(status="error", message="x")) as probe:
        result = plugin.verify({"api_key": " sk2 ", "base_url": custom})
    probe.assert_called_once_with(custom, "sk2")
    assert result.status == "error"


def test_verify_empty_key_and_guarded_exception():
    with patch.object(plugin, "probe_openai_models") as probe:
        assert plugin.verify({"base_url": BASE}).status == "invalid"
        probe.assert_not_called()
    with patch.object(plugin, "probe_openai_models", side_effect=RuntimeError("boom")):
        result = plugin.verify(DATA)
    assert result.status == "error"


def test_list_models_delegates_to_fetch_models():
    for force in (False, True):
        with patch.object(plugin, "fetch_models", return_value=["claude-sonnet-5-6"]) as fetch:
            assert plugin.list_models(DATA, force=force) == ["claude-sonnet-5-6"]
        fetch.assert_called_once_with("openai", BASE, "sk-test", force)


def test_actions_require_api_key():
    assert plugin.actions({}) == []
    assert plugin.actions({"api_key": "  "}) == []
    assert plugin.actions(DATA) == [
        {"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]


def test_run_action_chat_explicit_and_auto_model():
    messages = [{"role": "user", "content": "hi"}]
    with patch.object(plugin, "chat_completion", return_value={"ok": True}) as chat, \
            patch.object(plugin, "list_models", side_effect=AssertionError("should not list")):
        assert plugin.run_action("chat", {"model": "claude-sonnet-5-6", "messages": messages}, DATA) == {
            "ok": True}
    chat.assert_called_once_with(
        BASE, "sk-test", "claude-sonnet-5-6", messages, protocol="openai")

    with patch.object(plugin, "chat_completion", return_value={"ok": True}) as chat, \
            patch.object(plugin, "list_models", return_value=["auto-model"]):
        assert plugin.run_action("chat", {"messages": messages}, DATA) == {"ok": True}
    assert chat.call_args.args[2] == "auto-model"


def test_run_action_errors_and_no_model():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    with patch.object(plugin, "list_models", return_value=[]):
        result = plugin.run_action("chat", {}, DATA)
    assert result["ok"] is False and "无法确定模型" in result["error"]


def test_stream_action_delegates_and_handles_unknown():
    on_delta = lambda text: None  # noqa: E731
    messages = [{"role": "user", "content": "hi"}]
    with patch.object(plugin, "chat_completion_stream", return_value={"ok": True}) as stream:
        result = plugin.stream_action(
            "chat", {"model": "claude-sonnet-5-6", "messages": messages}, DATA, on_delta)
    assert result == {"ok": True}
    stream.assert_called_once_with(
        BASE, "sk-test", "claude-sonnet-5-6", messages, protocol="openai", on_delta=on_delta)
    assert plugin.stream_action("nope", {}, DATA, on_delta) == {
        "ok": False, "error": "未知操作"}


def test_display_summary_and_quota_probe_default_off():
    assert plugin.get_display_summary({}) == f"CommandCode | {BASE}"
    assert plugin.get_display_summary({"base_url": "https://x/v1"}) == "CommandCode | https://x/v1"
    assert callable(plugin.quota_probe)
    assert plugin.quota_probe({"api_key": "sk-test", "base_url": BASE}) is None
