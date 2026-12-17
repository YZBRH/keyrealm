"""Gitee 插件单测：validate + verify 分支（FakeClient，不联网）。"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "dev" / "gitee" / "plugin.py"
spec = importlib.util.spec_from_file_location("gitee_plugin_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

TOKEN = "fake-gitee-token-0123456789"
DATA = {"access_token": TOKEN}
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
    assert plugin.validate({"access_token": "   "}) == ["私人令牌不能为空"]
    assert plugin.validate(DATA) == []


def test_verify_valid_extracts_account_info_and_uses_expected_endpoint():
    result, client = _verify(FakeResponse(
        {"id": 12345, "login": "alice", "name": "Alice"}))
    assert result.status == "valid", result
    assert result.account_info == {
        "username": "alice", "user_id": 12345, "name": "Alice"}
    call = client.calls[0]
    assert call["url"] == "https://gitee.com/api/v5/user"
    assert call["params"] == {"access_token": TOKEN}
    assert call["headers"]["Accept"] == "application/json"


def test_verify_valid_minimal_shapes():
    for payload, info in (
        ({"login": "bob"}, {"username": "bob"}),
        ({"id": "99"}, {"user_id": "99"}),
    ):
        result, _ = _verify(FakeResponse(payload))
        assert result.status == "valid", (payload, result)
        assert result.account_info == info


def test_verify_missing_token():
    for data in ({}, {"access_token": "  "}):
        result, client = _verify(FakeResponse({}), data)
        assert result.status == "invalid"
        assert "为空" in result.message
        assert client.calls == []


def test_verify_200_non_expected_json_is_error():
    for response in (
        FakeResponse(_NOT_JSON, 200),
        FakeResponse({}, 200),
        FakeResponse({"message": "ok"}, 200),
        FakeResponse(["not", "a", "user"], 200),
        FakeResponse({"login": "", "id": None}, 200),
    ):
        result, _ = _verify(response)
        assert result.status == "error", (response.text, result)
        assert "无法确认" in result.message


def test_verify_401_invalid_evidence_vs_bare():
    result, _ = _verify(FakeResponse({"error": "invalid_token"}, 401))
    assert result.status == "invalid"
    assert "401" in result.message

    result, _ = _verify(FakeResponse({"message": "401 Unauthorized"}, 401))
    assert result.status == "error", result

    result, _ = _verify(FakeResponse(_NOT_JSON, 401))
    assert result.status == "error", result


def test_verify_403_permission_restricted_and_invalid_evidence():
    result, _ = _verify(FakeResponse({"message": "没有权限执行此操作"}, 403))
    assert result.status == "restricted", result
    assert "403" in result.message

    result, _ = _verify(FakeResponse({"error": "invalid_access_token"}, 403))
    assert result.status == "invalid", result

    result, _ = _verify(FakeResponse({"message": "request rejected"}, 403))
    assert result.status == "error", result

    result, _ = _verify(FakeResponse(_NOT_JSON, 403))
    assert result.status == "error", result


def test_verify_5xx_and_429_are_error():
    result, _ = _verify(FakeResponse({"error": "invalid_token"}, 500))
    assert result.status == "error"
    assert "500" in result.message

    result, _ = _verify(FakeResponse({"message": "slow down"}, 429))
    assert result.status == "error"
    assert "429" in result.message


def test_verify_timeout_and_network_errors_do_not_leak_token():
    result, _ = _verify(httpx.ReadTimeout(f"timeout for {TOKEN}"))
    assert result.status == "error"
    assert "超时" in result.message
    assert TOKEN not in result.message

    result, _ = _verify(httpx.ConnectError(f"boom {TOKEN}"))
    assert result.status == "error"
    assert "网络请求失败" in result.message
    assert TOKEN not in result.message


def test_verify_redacts_token_in_error_snippet():
    body = json.dumps({"message": f"token {TOKEN} rejected"})
    result, _ = _verify(FakeResponse({"message": "x"}, status=400, text=body))
    assert result.status == "error"
    assert TOKEN not in result.message
    assert "rejected" in result.message


def test_no_actions_declared():
    assert not hasattr(plugin, "actions")
    assert plugin.get_display_summary(DATA) == "Gitee"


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
