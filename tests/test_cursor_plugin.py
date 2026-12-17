"""Cursor 插件单测：validate + verify 分支（FakeClient，不联网）。"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "api" / "cursor" / "plugin.py"
spec = importlib.util.spec_from_file_location("cursor_plugin_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

API_KEY = "crsr_fake_key_0123456789"
DATA = {"api_key": API_KEY}
_NOT_JSON = object()


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self._payload = payload
        self.status_code = status
        if text is not None:
            self.text = text
        elif payload is _NOT_JSON:
            self.text = "<html>portal page</html>"
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is _NOT_JSON:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, response=None):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None, params=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _verify(response, data=None):
    client = FakeClient(response)
    original = plugin.make_client
    plugin.make_client = lambda *a, **k: client
    try:
        result = plugin.verify(data if data is not None else DATA)
    finally:
        plugin.make_client = original
    return result, client


def test_validate():
    assert plugin.validate(None) == ["配置数据为空"]
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"api_key": "  "}) == ["API Key 不能为空"]
    assert plugin.validate({**DATA, "base_url": "api.cursor.com"}) == [
        "Base URL 需为 http:// 或 https:// 开头的有效地址"]
    assert plugin.validate({**DATA, "base_url": "ftp://x"}) == [
        "Base URL 需为 http:// 或 https:// 开头的有效地址"]
    assert plugin.validate({**DATA, "base_url": "https://"}) == [
        "Base URL 需为 http:// 或 https:// 开头的有效地址"]
    # 前缀仅为提示，不硬拒
    assert plugin.validate({"api_key": "legacy-key"}) == []
    assert plugin.validate(DATA) == []
    assert plugin.validate({**DATA, "base_url": "https://api.cursor.com"}) == []


def test_verify_valid_extracts_account_info():
    result, client = _verify(FakeResponse(
        {"email": "user@example.com", "name": "Test User", "id": "u_123"}))
    assert result.status == "valid", result
    assert result.account_info == {
        "email": "user@example.com", "name": "Test User", "user_id": "u_123"}
    call = client.calls[0]
    assert call["url"] == "https://api.cursor.com/v0/me"
    assert call["headers"]["Authorization"] == f"Bearer {API_KEY}"
    assert call["headers"]["Accept"] == "application/json"


def test_verify_valid_custom_base_url_and_nested_identity():
    result, client = _verify(
        FakeResponse({"user": {"email": "nested@example.com", "userId": "u_9"}}),
        data={"api_key": "legacy-key", "base_url": "https://api.example.test/"},
    )
    assert result.status == "valid", result
    assert result.account_info == {
        "email": "nested@example.com", "user_id": "u_9"}
    assert client.calls[0]["url"] == "https://api.example.test/v0/me"


def test_verify_missing_key_and_bad_base_url():
    result, client = _verify(FakeResponse({}), data={})
    assert result.status == "invalid"
    assert "为空" in result.message
    assert client.calls == []

    result, client = _verify(FakeResponse({}), data={
        "api_key": API_KEY, "base_url": "api.cursor.com"})
    assert result.status == "error"
    assert client.calls == []


def test_verify_200_non_expected_json_is_error():
    for response in (
        FakeResponse(_NOT_JSON, 200),
        FakeResponse({}, 200),
        FakeResponse({"status": "ok"}, 200),
        FakeResponse({"name": "portal"}, 200),
        FakeResponse({"error": "invalid_api_key"}, 200),
        FakeResponse(["not", "a", "user"], 200),
        FakeResponse({"email": "", "id": None}, 200),
    ):
        result, _ = _verify(response)
        assert result.status == "error", (response.text, result)
        assert "无法确认" in result.message


def test_verify_401_invalid_evidence_vs_bare():
    result, _ = _verify(FakeResponse(
        {"error": {"code": "invalid_api_key", "message": "bad key"}}, 401))
    assert result.status == "invalid"
    assert "401" in result.message

    for body in (
        FakeResponse({"error": "Unauthorized"}, 401),
        FakeResponse({"error": "invalid credentials"}, 401),
        FakeResponse(_NOT_JSON, 401),
    ):
        result, _ = _verify(body)
        assert result.status == "error", (body.text, result)


def test_verify_403_restricted_permission_and_invalid_evidence():
    result, _ = _verify(FakeResponse({"error": "insufficient_scope"}, 403))
    assert result.status == "restricted", result
    assert "403" in result.message

    result, _ = _verify(FakeResponse({"error": "invalid_token"}, 403))
    assert result.status == "invalid", result

    result, _ = _verify(FakeResponse({"error": "request rejected"}, 403))
    assert result.status == "error", result

    result, _ = _verify(FakeResponse(_NOT_JSON, 403))
    assert result.status == "error", result


def test_verify_5xx_and_429_are_error():
    result, _ = _verify(FakeResponse({"error": "invalid_api_key"}, 500))
    assert result.status == "error"
    assert "500" in result.message

    result, _ = _verify(FakeResponse({"message": "slow down"}, 429))
    assert result.status == "error"
    assert "429" in result.message


def test_verify_timeout_and_network_errors_do_not_leak_key():
    result, _ = _verify(httpx.ReadTimeout(f"timeout for {API_KEY}"))
    assert result.status == "error"
    assert "超时" in result.message
    assert API_KEY not in result.message

    result, _ = _verify(httpx.ConnectError(f"boom {API_KEY}"))
    assert result.status == "error"
    assert "网络请求失败" in result.message
    assert API_KEY not in result.message


def test_verify_redacts_key_in_error_snippet():
    body = json.dumps({"message": f"api key {API_KEY} rejected"})
    result, _ = _verify(FakeResponse({"message": "x"}, status=400, text=body))
    assert result.status == "error"
    assert API_KEY not in result.message
    assert "rejected" in result.message


def test_no_actions_declared():
    assert not hasattr(plugin, "actions")
    assert plugin.get_display_summary(DATA) == "Cursor"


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
