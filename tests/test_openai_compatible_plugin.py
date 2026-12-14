"""兼容接口插件的 Responses / Anthropic 回退与额外请求头。"""
import importlib.util
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

import llm_protocols  # noqa: E402
from backend.plugin_sdk import VerifyResult  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "compat_plugin_test", LLM_DIR / "openai_compatible" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


@contextmanager
def _fake_http(client):
    """同时替换 llm_protocols 与插件模块自己的 make_client。

    插件模块通过 ``from backend.plugin_sdk import ... make_client`` 把函数绑进了
    自己的命名空间，只 patch ``llm_protocols.make_client`` 时，插件内部的余额查询
    （``_fetch_openai_billing``）仍会调用真实 make_client → 真实联网并打开真实 DB。
    """
    with patch.object(llm_protocols, "make_client", lambda *a, **k: client), \
            patch.object(plugin, "make_client", lambda *a, **k: client):
        yield client


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = body
        self._payload = None

    def json(self):
        if self._payload is not None:
            return self._payload
        import json
        try:
            self._payload = json.loads(self.text)
        except Exception:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.last_headers = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **kwargs):
        self.last_headers = kwargs.get("headers")
        return self.response

    def get(self, url, **kwargs):
        # ``_fetch_openai_billing`` 用 client.get；给它一个假响应，避免落到真实客户端。
        self.last_headers = kwargs.get("headers")
        return self.response


def test_extra_headers_parsing():
    headers = plugin._extra_headers({
        "extra_headers": "# comment\nx-opencode-session: abc\nX-Test: 1:2\nbad line\n",
    })
    assert headers == {"x-opencode-session": "abc", "X-Test": "1:2"}


def test_responses_style_needs_model():
    result = plugin.verify({
        "api_style": "openai-responses", "base_url": "https://relay.example/v1",
        "api_key": "sk-test",
    })
    assert result.status == "error"
    assert "模型" in result.message


def test_responses_probe_sends_session_header_and_valid():
    client = FakeClient(FakeResponse(200, '{"id":"resp_1","status":"incomplete"}'))
    with _fake_http(client):
        result = plugin.verify({
            "api_style": "openai-responses", "base_url": "https://relay.example/v1",
            "api_key": "sk-test", "probe_model": "deepseek-v4-pro",
            "extra_headers": "x-opencode-session: session-1",
        })
    assert result.status == "valid"
    assert client.last_headers["x-opencode-session"] == "session-1"
    assert client.last_headers["Authorization"] == "Bearer sk-test"


def test_responses_probe_insufficient_is_valid():
    client = FakeClient(FakeResponse(402, '{"code":"INSUFFICIENT_BALANCE"}'))
    with _fake_http(client):
        result = plugin.verify({
            "api_style": "openai-responses", "base_url": "https://relay.example/v1",
            "api_key": "sk-test", "probe_model": "deepseek-v4-pro",
        })
    assert result.status == "valid"
    assert "欠费" in result.message or "额度" in result.message


def test_anthropic_falls_back_to_messages_when_models_missing():
    fallback = Mock(return_value=VerifyResult(status="valid", message="凭证有效（deepseek-chat）"))
    # 回退成功后 verify 还会查一次余额（_fetch_balance→_fetch_openai_billing→make_client）。
    # 必须把它也换成假客户端，否则该用例会打开默认 data/credentials.db 并真实外网。
    client = FakeClient(FakeResponse(404, '{"message":"not found"}'))
    with _fake_http(client), \
            patch.object(plugin, "probe_anthropic_models",
                         lambda *a, **k: VerifyResult(status="error", message="无法确认凭证状态 (HTTP 404)")), \
            patch.object(plugin, "probe_anthropic_messages", fallback):
        result = plugin.verify({
            "api_style": "anthropic", "base_url": "https://api.deepseek.com/anthropic",
            "api_key": "sk-test",
        })
    assert result.status == "valid"
    assert "deepseek-chat" in result.message
    assert fallback.called


def test_actions_hidden_for_responses():
    assert plugin.actions({
        "api_style": "openai-responses", "api_key": "sk-test"}) == []


# ── 统一判定契约：200 成功结构 / 5xx / 裸 401-403 ──────────

def _verify_with(status, body, data):
    client = FakeClient(FakeResponse(status, body))
    with _fake_http(client), \
            patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
        return plugin.verify(data)


def test_openai_models_html_is_error():
    result = _verify_with(200, "<html>gateway</html>", {
        "base_url": "https://relay.example/v1", "api_key": "sk-test"})
    assert result.status == "error"


def test_openai_models_empty_object_is_error():
    result = _verify_with(200, "{}", {
        "base_url": "https://relay.example/v1", "api_key": "sk-test"})
    assert result.status == "error"


def test_openai_models_bare_401_is_error():
    result = _verify_with(401, "<html>401 Unauthorized</html>", {
        "base_url": "https://relay.example/v1", "api_key": "sk-test"})
    assert result.status == "error"


def test_anthropic_models_html_is_error():
    result = _verify_with(200, "<html>gateway</html>", {
        "api_style": "anthropic", "base_url": "https://relay.example",
        "api_key": "sk-test"})
    assert result.status == "error"


def test_responses_html_and_empty_are_error():
    for body in ("<html>gateway</html>", "{}"):
        result = _verify_with(200, body, {
            "api_style": "openai-responses", "base_url": "https://relay.example/v1",
            "api_key": "sk-test", "probe_model": "deepseek-v4-pro"})
        assert result.status == "error", body


def test_responses_500_is_error():
    result = _verify_with(500, '{"error":{"message":"upstream"}}', {
        "api_style": "openai-responses", "base_url": "https://relay.example/v1",
        "api_key": "sk-test", "probe_model": "deepseek-v4-pro"})
    assert result.status == "error"
    assert "服务端故障" in result.message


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
    if failed == 0:
        print("ALL PASSED")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
