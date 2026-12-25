"""OpenRouter `/auth/key` 判定：成功结构、5xx、401/403 分层。

运行：.venv/bin/python tests/test_openrouter_plugin.py
"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

_spec = importlib.util.spec_from_file_location(
    "openrouter_plugin_test", LLM_DIR / "openrouter" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

BASE_URL = "https://openrouter.ai/api/v1"


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = body

    def json(self):
        return json.loads(self.text)


class FakeClient:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, *args, **kwargs):
        return self._response


def _probe(status, body):
    response = FakeResponse(status, body)
    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient(response)):
        return plugin._probe_auth_key(BASE_URL, "sk-test")


def test_auth_key_data_is_valid():
    result = _probe(200, '{"data":{"label":"sk-or-v1-abc","usage":0,"limit":null}}')
    assert result.status == "valid"
    assert result.account_info == {"plan": "不限额度"}


def test_auth_key_usage_only_is_valid():
    result = _probe(200, '{"data":{"usage":1.5,"limit":10,"limit_remaining":8.5}}')
    assert result.status == "valid"
    assert result.account_info["balance"] == 8.5


def test_empty_object_is_error():
    assert _probe(200, "{}").status == "error"


def test_html_200_is_error():
    assert _probe(200, "<html>gateway</html>").status == "error"


def test_data_without_identity_fields_is_error():
    assert _probe(200, '{"data":{}}').status == "error"
    assert _probe(200, '{"data":{"unexpected":"x"}}').status == "error"


def test_data_list_requires_nonempty_identity_dicts():
    for body in ('{"data":[]}', '{"data":["x"]}', '{"data":[{}]}',
                 '{"data":[{"unexpected":"x"}]}',
                 '{"data":[{"label":"sk-or-v1-abc"}, "x"]}'):
        assert _probe(200, body).status == "error", body
    for body in ('{"data":[{"label":"sk-or-v1-abc"}]}',
                 '{"data":[{"usage":0,"limit":null}, {"label":"sk-or"}]}'):
        assert _probe(200, body).status == "valid", body


def test_403_html_or_json_is_error():
    for body in ("<html><title>403 Forbidden</title></html>",
                 '{"error":"Forbidden"}'):
        assert _probe(403, body).status == "error", body


def test_403_explicit_evidence_is_invalid():
    for body in ('{"error":"invalid_api_key"}',
                 '{"error":"invalid_token"}',
                 '{"error":{"message":"No auth credentials found"}}',
                 '{"error":{"code":"invalid_client"}}'):
        assert _probe(403, body).status == "invalid", body


def test_401_json_error_is_invalid():
    result = _probe(401, '{"error":{"code":401,"message":"No auth credentials found"}}')
    assert result.status == "invalid"


def test_401_error_string_is_invalid():
    result = _probe(401, '{"error":"No auth credentials found"}')
    assert result.status == "invalid"


def test_401_bare_is_error():
    for body in ("", "{}", "<html>401 Unauthorized</html>"):
        assert _probe(401, body).status == "error", body


def test_401_generic_error_is_error():
    """泛化 JSON 401 不是凭据无效证据，不能判 invalid。"""
    for body in (
        '{"error":"Unauthorized"}',
        '{"error":{"message":"Unauthorized"}}',
        '{"error":{"code":401,"message":"authentication failed"}}',
        '{"error":"invalid credentials"}',
    ):
        result = _probe(401, body)
        assert result.status == "error", (body, result.status)


def test_401_machine_code_or_fixed_phrase_is_invalid():
    for body in (
        '{"error":{"code":"invalid_api_key","message":"bad key"}}',
        '{"error":"invalid_token"}',
        '{"error":{"message":"No auth credentials found"}}',
    ):
        assert _probe(401, body).status == "invalid", body


def test_500_is_error():
    result = _probe(500, '{"error":{"message":"upstream"}}')
    assert result.status == "error"
    assert "服务端故障" in result.message


def test_verify_uses_same_contract():
    response = FakeResponse(200, "<html>gateway</html>")
    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient(response)), \
            patch.object(plugin, "_fetch_balance", lambda *a, **k: None):
        result = plugin.verify({"base_url": BASE_URL, "api_key": "sk-test"})
    assert result.status == "error"


class _RecordingClient:
    """按 URL 片段返回预设响应，并记录所有请求 URL。"""

    def __init__(self, routes):
        self.routes = routes
        self.urls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, *args, **kwargs):
        self.urls.append(url)
        for fragment, resp in self.routes:
            if fragment in url:
                return resp
        return FakeResponse(404, '{"error":"not found"}')


def test_fetch_balance_builds_url_from_base_url():
    seen = []

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None, **kwargs):
            seen.append(url)
            return FakeResponse(200, '{"data":{"total_credits":10,"total_usage":2.5}}')

    with patch.object(plugin, "make_client", lambda *a, **k: Client()):
        result = plugin._fetch_balance("sk-test", "https://relay.example/v1/")
        default = plugin._fetch_balance("sk-test")
    assert seen == ["https://relay.example/v1/credits",
                    "https://openrouter.ai/api/v1/credits"], seen
    assert result["balance"] == 7.5, result
    assert default["balance"] == 7.5, default


def test_verify_balance_uses_credential_base_url_not_official():
    client = _RecordingClient([
        ("/auth/key", FakeResponse(200, '{"data":{"usage":0,"limit":null}}')),
        ("/credits", FakeResponse(200, '{"data":{"total_credits":10,"total_usage":1}}')),
    ])
    with patch.object(plugin, "make_client", lambda *a, **k: client):
        result = plugin.verify({"base_url": "https://relay.example/v1",
                                "api_key": "sk-test"})
    assert result.status == "valid", result
    assert "https://relay.example/v1/auth/key" in client.urls, client.urls
    assert "https://relay.example/v1/credits" in client.urls, client.urls
    assert all("openrouter.ai" not in url for url in client.urls), client.urls


def test_missing_limit_is_not_unlimited():
    result = _probe(200, '{"data":{"usage":1}}')
    assert result.status == "valid" and not result.account_info


def test_zero_limit_keeps_zero_remaining_without_rate():
    result = _probe(200, '{"data":{"usage":0,"limit":0,"limit_remaining":0}}')
    assert result.account_info == {"balance": 0, "currency": "USD"}


def test_missing_usage_is_not_zero():
    assert plugin._parse_balance({"data": {"total_credits": 10}}) is None
    assert plugin._parse_balance({"data": {"total_credits": 10, "total_usage": 0}})["balance"] == 10
    assert not _probe(200, '{"data":{"limit":10,"label":"test"}}').account_info


def test_key_and_account_balances_are_distinct():
    client = _RecordingClient([
        ("/auth/key", FakeResponse(200, '{"data":{"usage":2,"limit":8,"limit_remaining":6}}')),
        ("/credits", FakeResponse(200, '{"data":{"total_credits":10,"total_usage":1}}')),
    ])
    with patch.object(plugin, "make_client", lambda *a, **k: client):
        result = plugin.verify({"api_key": "sk-test"})
    assert result.status == "valid"
    assert result.account_info == {
        "balance": 9, "currency": "USD", "usage_rate": 0.1,
        "单 Key 剩余额度（USD）": 6, "单 Key 使用率": "25.00%",
    }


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
