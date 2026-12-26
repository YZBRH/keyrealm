"""9Router 插件：manifest、校验、版本查询、模型列表与简单对话（离线模拟）。"""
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
    "nine_router_plugin_test", LLM_DIR / "nine_router" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)
import llm_protocols  # noqa: E402

BASE_URL = "http://192.0.2.10:20128/v1"
DATA = {"api_key": "test-key", "base_url": BASE_URL}


class FakeClient:
    def __init__(self, responses=None, error=None):
        self.responses = list(responses or [])
        self.error = error
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if self.error:
            raise self.error
        return self.responses.pop(0)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.error:
            raise self.error
        return self.responses.pop(0)


def test_manifest_and_logo():
    manifest = json.loads((LLM_DIR / "nine_router" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["name"] == plugin.NAME == "9Router"
    assert manifest["version"] == "1.0.0"
    assert manifest["credential_type"] == "llm_9router"
    assert manifest["icon"] == "logo.png"
    assert (LLM_DIR / "nine_router" / "logo.png").is_file()
    fields = {f["key"]: f for f in manifest["fields"]}
    assert fields["base_url"]["default"] == "http://localhost:20128/v1"
    assert fields["api_key"]["sensitive"] is True
    assert fields["probe_chat"]["type"] == "checkbox"
    assert fields["probe_model"]["type"] == "model"


def test_validate():
    assert plugin.validate({}) == ["配置数据为空"]
    assert any("API Key" in e for e in plugin.validate({"api_key": "  "}))
    assert plugin.validate({"api_key": "k"}) == []


def test_parse_version_info_node_and_go_shapes():
    assert plugin._parse_version_info({
        "currentVersion": "0.5.111", "latestVersion": "0.6.5", "hasUpdate": True,
    }) == {"9Router 版本": "0.5.111", "网关更新": "有新版本 0.6.5"}
    assert plugin._parse_version_info({
        "version": "1.9.16", "latest": "1.9.20", "goVersion": "go1.24",
    }) == {"9Router 版本": "1.9.16", "网关更新": "有新版本 1.9.20"}
    assert plugin._parse_version_info({
        "version": "1.9.20", "latestVersion": "1.9.20", "hasUpdate": False,
    }) == {"9Router 版本": "1.9.20", "网关更新": "已是最新"}
    assert plugin._parse_version_info({"current_version": "0.6.5"}) == {
        "9Router 版本": "0.6.5"}
    assert plugin._parse_version_info({"hasUpdate": True}) == {"网关更新": "有更新"}
    assert plugin._parse_version_info({"currentVersion": True, "version": 12}) == {
        "9Router 版本": "12"}
    assert plugin._parse_version_info({}) == {}


def test_fetch_version_uses_origin_and_is_best_effort():
    client = FakeClient([httpx.Response(200, json={
        "currentVersion": "0.6.5", "latestVersion": "0.6.5", "hasUpdate": False})])
    with patch.object(plugin, "make_client", lambda *a, **k: client):
        info = plugin._fetch_version_info(BASE_URL)
    assert info == {"9Router 版本": "0.6.5", "网关更新": "已是最新"}
    assert client.calls[0][1] == "http://192.0.2.10:20128/api/version"
    assert "Authorization" not in client.calls[0][2].get("headers", {})

    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient(error=TimeoutError())):
        assert plugin._fetch_version_info(BASE_URL) == {}
    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient([httpx.Response(404)])):
        assert plugin._fetch_version_info(BASE_URL) == {}
    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient([httpx.Response(200, json=[])])):
        assert plugin._fetch_version_info(BASE_URL) == {}
    assert plugin._fetch_version_info("/relative") == {}


def test_verify_adds_version_without_changing_status():
    ok = plugin.VerifyResult(status="valid", message="凭证有效")
    with patch.object(plugin, "probe_openai_models", return_value=ok) as probe, \
            patch.object(plugin, "_fetch_version_info", return_value={"9Router 版本": "0.6.5"}) as ver:
        result = plugin.verify(DATA)
    assert result is ok
    probe.assert_called_once_with(BASE_URL, "test-key")
    ver.assert_called_once_with(BASE_URL)
    assert result.account_info == {"9Router 版本": "0.6.5"}

    with patch.object(plugin, "probe_openai_models", return_value=ok) as probe, \
            patch.object(plugin, "_fetch_version_info") as ver:
        result = plugin.verify(DATA)
    assert result.status == "valid"
    ver.assert_called_once_with(BASE_URL)

    for status in ("invalid", "error", "restricted"):
        expected = plugin.VerifyResult(status=status, message="mock")
        with patch.object(plugin, "probe_openai_models", return_value=expected), \
                patch.object(plugin, "_fetch_version_info") as ver:
            assert plugin.verify(DATA) is expected
            ver.assert_not_called()


def test_verify_validation_and_http_classification():
    assert plugin.verify({"api_key": ""}).status == "invalid"

    def fake_probe(resp):
        with patch.object(llm_protocols, "make_client", lambda *a, **k: FakeClient([resp])), \
                patch.object(plugin, "make_client", lambda *a, **k: FakeClient([httpx.Response(404)])), \
                patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
            return plugin.verify(DATA)

    valid = fake_probe(httpx.Response(200, json={
        "object": "list", "data": [{"id": "openai/gpt-5.5"}]}))
    assert valid.status == "valid"
    explicit_invalid = fake_probe(httpx.Response(401, json={
        "error": {"code": "invalid_api_key", "message": "Authentication required",
                  "type": "authentication_error"}}))
    assert explicit_invalid.status == "invalid"
    expired = fake_probe(httpx.Response(401, json={
        "error": {"code": "key_expired", "message": "Key expired"}}))
    assert expired.status == "invalid"
    node_missing = fake_probe(httpx.Response(401, json={
        "error": "API key required for remote API access"}))
    assert node_missing.status == "invalid"
    generic = fake_probe(httpx.Response(401, text="unauthorized"))
    assert generic.status == "error"


def test_key_expired_markers_shared():
    assert llm_protocols._credential_invalid_evidence(
        {"error": {"code": "key_expired", "message": "expired"}}, "")
    assert llm_protocols._credential_invalid_evidence(
        {"error": "API key required for remote API access"}, "")
    assert not llm_protocols._credential_invalid_evidence({"error": "unauthorized"}, "unauthorized")


def test_list_models_uses_openai_fetcher():
    with patch.object(plugin, "fetch_models", return_value=["openai/gpt-5.5"]) as fetch:
        assert plugin.list_models(DATA, force=True) == ["openai/gpt-5.5"]
        fetch.assert_called_once_with("openai", BASE_URL, "test-key", True)


def test_actions_and_chat_actions():
    assert plugin.actions({}) == []
    assert plugin.actions({"api_key": "  "}) == []
    assert plugin.actions(DATA) == [
        {"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]
    assert plugin.run_action("other", {}, DATA) == {"ok": False, "error": "未知操作"}

    with patch.object(plugin, "list_models", return_value=["openai/gpt-5.5"]), \
            patch.object(plugin, "chat_completion", return_value={"ok": True, "output": "hi"}) as chat:
        result = plugin.run_action("chat", {"messages": [{"role": "user", "content": "hi"}]}, DATA)
        assert result == {"ok": True, "output": "hi"}
        chat.assert_called_once_with(
            BASE_URL, "test-key", "openai/gpt-5.5",
            [{"role": "user", "content": "hi"}], protocol="openai")

    with patch.object(plugin, "list_models", return_value=[]), \
            patch.object(plugin, "chat_completion") as chat:
        assert plugin.run_action("chat", {}, DATA)["ok"] is False
        chat.assert_not_called()

    deltas = []
    with patch.object(plugin, "list_models", return_value=["openai/gpt-5.5"]), \
            patch.object(plugin, "chat_completion_stream", return_value={"ok": True}) as stream:
        assert plugin.stream_action(
            "chat", {"model": "m", "messages": []}, DATA, deltas.append) == {"ok": True}
        stream.assert_called_once_with(
            BASE_URL, "test-key", "m", [], protocol="openai", on_delta=deltas.append)
    assert plugin.stream_action("other", {}, DATA, deltas.append) == {
        "ok": False, "error": "未知操作"}


def test_display_summary_and_quota_probe_wiring():
    assert plugin.get_display_summary(DATA) == f"9Router | {BASE_URL}"
    assert plugin.get_display_summary({}) == f"9Router | {plugin.DEFAULT_BASE_URL}"
    assert plugin.quota_probe({"api_key": "k", "probe_chat": False}) is None
    with patch.object(llm_protocols, "quota_chat_probe",
                      return_value={"account_info": {"chat_probe": "可用"}}) as probe:
        assert plugin.quota_probe({"api_key": "k", "probe_chat": True}) == {
            "account_info": {"chat_probe": "可用"}}
        assert probe.call_args.args[:5] == (
            plugin.DEFAULT_BASE_URL, "k", "openai", "", "max_tokens")
