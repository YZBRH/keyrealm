"""百度千帆插件：manifest、校验、验证、模型列表与简单对话（离线模拟）。"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(LLM_DIR))

_spec = importlib.util.spec_from_file_location(
    "qianfan_plugin_test", LLM_DIR / "qianfan" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

BASE_URL = "https://qianfan.baidubce.com/v2"
DATA = {"api_key": "test-key", "base_url": BASE_URL}


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)
        self.content = self.text.encode("utf-8")

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.response

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.response


def _verify_http(status, payload):
    client = FakeClient(FakeResponse(status, payload))
    import llm_protocols
    with patch.object(llm_protocols, "make_client", lambda *a, **k: client), \
            patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
        return plugin.verify(DATA)


def test_manifest_and_defaults():
    manifest = json.loads((LLM_DIR / "qianfan" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["credential_type"] == "llm_qianfan"
    assert manifest["version"] == "1.0.0"
    assert manifest["name"] == "百度千帆"
    fields = {f["key"]: f for f in manifest["fields"]}
    assert fields["base_url"]["default"] == BASE_URL
    assert fields["api_key"]["sensitive"] is True
    assert fields["probe_chat"]["type"] == "checkbox"


def test_validate_missing_key():
    assert plugin.validate({}) == ["配置数据为空"]
    assert any("API Key" in e for e in plugin.validate({"api_key": "  "}))
    assert plugin.validate({"api_key": "k"}) == []


def test_verify_delegates_and_classifies_http():
    ok = plugin.VerifyResult(status="valid", message="凭证有效")
    with patch.object(plugin, "probe_openai_models", return_value=ok) as probe:
        assert plugin.verify(DATA) is ok
        probe.assert_called_once_with(BASE_URL, "test-key")
    assert plugin.verify({"api_key": ""}).status == "invalid"

    result = _verify_http(200, {"object": "list", "data": [{"id": "ernie-5.1"}]})
    assert result.status == "valid"
    result = _verify_http(401, {"error": {"message": "Invalid API key", "code": "invalid_api_key"}})
    assert result.status == "invalid"


def test_list_models_uses_openai_fetcher():
    with patch.object(plugin, "fetch_models", return_value=["ernie-5.1"]) as fetch:
        assert plugin.list_models(DATA, force=True) == ["ernie-5.1"]
        fetch.assert_called_once_with("openai", BASE_URL, "test-key", True)


def test_actions_and_chat_actions():
    assert plugin.actions({}) == []
    assert plugin.actions(DATA) == [{"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]
    assert plugin.run_action("other", {}, DATA) == {"ok": False, "error": "未知操作"}

    with patch.object(plugin, "list_models", return_value=["ernie-5.1"]), \
            patch.object(plugin, "chat_completion", return_value={"ok": True, "output": "hi"}) as chat:
        result = plugin.run_action("chat", {"messages": [{"role": "user", "content": "hi"}]}, DATA)
        assert result == {"ok": True, "output": "hi"}
        chat.assert_called_once_with(
            BASE_URL, "test-key", "ernie-5.1",
            [{"role": "user", "content": "hi"}], protocol="openai")

    deltas = []
    with patch.object(plugin, "list_models", return_value=["ernie-5.1"]), \
            patch.object(plugin, "chat_completion_stream", return_value={"ok": True}) as stream:
        assert plugin.stream_action("chat", {"model": "m", "messages": []}, DATA, deltas.append) == {"ok": True}
        stream.assert_called_once_with(
            BASE_URL, "test-key", "m", [], protocol="openai", on_delta=deltas.append)


def test_display_summary_and_quota_probe_wiring():
    assert plugin.get_display_summary(DATA) == f"百度千帆 | {BASE_URL}"
    assert plugin.get_display_summary({}) == f"百度千帆 | {BASE_URL}"
    # probe_chat 关闭时通用 quota_probe 直接返回 None；开启后透传对话探测结果
    assert plugin.quota_probe({"api_key": "k", "probe_chat": False}) is None
    import llm_protocols
    with patch.object(llm_protocols, "quota_chat_probe",
                      return_value={"account_info": {"chat_probe": "可用"}}) as probe:
        assert plugin.quota_probe({"api_key": "k", "probe_chat": True}) == {
            "account_info": {"chat_probe": "可用"}}
        assert probe.call_args.args[:5] == (BASE_URL, "k", "openai", "", "max_tokens")
