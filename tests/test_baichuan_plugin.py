"""百川智能插件：manifest、校验、非标准模型列表、验证与对话/探测（离线模拟）。"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(LLM_DIR))

_spec = importlib.util.spec_from_file_location(
    "baichuan_plugin_test", LLM_DIR / "baichuan" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

BASE_URL = "https://api.baichuan-ai.com/v1"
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
    manifest = json.loads((LLM_DIR / "baichuan" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["credential_type"] == "llm_baichuan"
    assert manifest["version"] == "1.0.0"
    assert manifest["name"] == "百川智能"
    fields = {f["key"]: f for f in manifest["fields"]}
    assert fields["base_url"]["default"] == BASE_URL
    assert fields["api_key"]["sensitive"] is True
    assert fields["probe_chat"]["type"] == "checkbox"


def test_validate_missing_key():
    assert plugin.validate({}) == ["配置数据为空"]
    assert any("API Key" in e for e in plugin.validate({"api_key": "  "}))
    assert plugin.validate({"api_key": "k"}) == []


def test_parse_models_variants():
    payload = {
        "code": 0,
        "msg": "操作成功",
        "data": [
            {"model": "Baichuan-M3-Plus", "model_show_name": "M3 Plus"},
            {"model": "Baichuan-M3-Plus"},
            {"model": " Baichuan-M2 "},
            {"model": ""},
            {"id": "ignored"},
            "bad",
            {"model": 123},
        ],
    }
    assert plugin._parse_models(payload) == ["Baichuan-M3-Plus", "Baichuan-M2"]
    assert plugin._parse_models({"code": 1001, "data": [{"model": "x"}]}) == []
    assert plugin._parse_models({"code": True, "data": [{"model": "x"}]}) == []
    assert plugin._parse_models({"data": [{"model": "x"}]}) == ["x"]
    assert plugin._parse_models(None) == []
    assert plugin._parse_models({"code": 0, "data": {}}) == []
    assert plugin._parse_models({"code": 0, "data": []}) == []


def test_list_models_custom_parse_and_errors():
    response = FakeResponse(200, {"code": 0, "msg": "操作成功", "data": [
        {"model": "Baichuan-M3-Plus"}, {"model": "Baichuan-M2"}]})
    client = FakeClient(response)
    with patch.object(plugin, "make_client", lambda *a, **k: client):
        assert plugin.list_models(DATA) == ["Baichuan-M3-Plus", "Baichuan-M2"]
    assert client.calls[0][0] == "GET"
    assert client.calls[0][1] == BASE_URL + "/models"
    assert client.calls[0][2]["headers"] == {"Authorization": "Bearer test-key"}

    for status, payload in ((401, {"code": 401}), (500, {}), (200, {"code": 1001, "data": [{"model": "x"}]})):
        with patch.object(plugin, "make_client", lambda *a, **k: FakeClient(FakeResponse(status, payload))):
            assert plugin.list_models(DATA) == []
    with patch.object(plugin, "make_client", side_effect=TimeoutError()):
        assert plugin.list_models(DATA) == []


def test_verify_delegates_and_classifies_http():
    ok = plugin.VerifyResult(status="valid", message="凭证有效")
    with patch.object(plugin, "probe_openai_models", return_value=ok) as probe:
        assert plugin.verify(DATA) is ok
        probe.assert_called_once_with(BASE_URL, "test-key")
    assert plugin.verify({"api_key": ""}).status == "invalid"

    result = _verify_http(200, {"code": 0, "msg": "操作成功", "data": [{"model": "Baichuan-M3"}]})
    assert result.status == "valid"
    result = _verify_http(401, {"code": 401, "msg": "invalid api key"})
    assert result.status == "invalid"


def test_quota_probe_uses_custom_model_list():
    assert plugin.quota_probe({}) is None
    with patch.object(plugin, "quota_chat_probe") as chat_probe, \
            patch.object(plugin, "_fetch_models", return_value=["Baichuan-M3-Plus"]) as fetch_models:
        chat_probe.return_value = {"account_info": {"chat_probe": "可用"}}
        assert plugin.quota_probe({"api_key": "k", "probe_chat": True}) == {
            "account_info": {"chat_probe": "可用"}}
        fetch_models.assert_called_once_with(BASE_URL, "k")
        assert chat_probe.call_args.args[:4] == (BASE_URL, "k", "openai", "Baichuan-M3-Plus")

    with patch.object(plugin, "quota_chat_probe") as chat_probe, \
            patch.object(plugin, "_fetch_models") as fetch_models:
        chat_probe.return_value = {"account_info": {"chat_probe": "可用"}}
        data = {"api_key": "k", "probe_chat": True, "probe_model": "preferred-model"}
        assert plugin.quota_probe(data) == {"account_info": {"chat_probe": "可用"}}
        fetch_models.assert_not_called()
        assert chat_probe.call_args.args[3] == "preferred-model"

    with patch.object(plugin, "_fetch_models", return_value=[]), patch.object(plugin, "quota_chat_probe") as chat_probe:
        assert plugin.quota_probe({"api_key": "k", "probe_chat": True}) == {
            "account_info": {"chat_probe": "异常"}}
        chat_probe.assert_not_called()

    diag = {"chat_probe_error": "模型不可用"}
    def fake_probe(*args, **kwargs):
        kwargs["diagnostics"].update(diag)
        return None
    with patch.object(plugin, "_fetch_models", return_value=["m"]), \
            patch.object(plugin, "quota_chat_probe", side_effect=fake_probe):
        result = plugin.quota_probe({"api_key": "k", "probe_chat": True})
        assert "对话探测不可用" in result["message"]


def test_actions_and_chat_actions():
    assert plugin.actions({}) == []
    assert plugin.actions(DATA) == [{"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]
    assert plugin.run_action("other", {}, DATA) == {"ok": False, "error": "未知操作"}

    with patch.object(plugin, "list_models", return_value=["Baichuan-M3"]), \
            patch.object(plugin, "chat_completion", return_value={"ok": True, "output": "hi"}) as chat:
        result = plugin.run_action("chat", {"messages": [{"role": "user", "content": "hi"}]}, DATA)
        assert result == {"ok": True, "output": "hi"}
        chat.assert_called_once_with(
            BASE_URL, "test-key", "Baichuan-M3",
            [{"role": "user", "content": "hi"}], protocol="openai")

    deltas = []
    with patch.object(plugin, "list_models", return_value=["Baichuan-M3"]), \
            patch.object(plugin, "chat_completion_stream", return_value={"ok": True}) as stream:
        assert plugin.stream_action("chat", {"model": "m", "messages": []}, DATA, deltas.append) == {"ok": True}
        stream.assert_called_once_with(
            BASE_URL, "test-key", "m", [], protocol="openai", on_delta=deltas.append)


def test_display_summary():
    assert plugin.get_display_summary(DATA) == f"百川智能 | {BASE_URL}"
    assert plugin.get_display_summary({}) == f"百川智能 | {BASE_URL}"
