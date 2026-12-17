"""Cursor 插件单测：validate + verify + actions 分支（FakeClient，不联网）。"""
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


class SeqClient(FakeClient):
    def __init__(self, *responses):
        super().__init__()
        self.responses = list(responses)

    def get(self, url, headers=None, params=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _verify(response, data=None):
    client = FakeClient(response)
    original = plugin.make_client
    plugin.make_client = lambda *a, **k: client
    try:
        result = plugin.verify(data if data is not None else DATA)
    finally:
        plugin.make_client = original
    return result, client


def _action(action_id, params=None, data=None, *responses):
    client = SeqClient(*responses)
    original = plugin.make_client
    plugin.make_client = lambda *a, **k: client
    try:
        result = plugin.run_action(action_id, params or {}, data if data is not None else DATA)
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


def test_verify_valid_real_v0_and_v1_shapes():
    result, _ = _verify(FakeResponse({
        "apiKeyName": "AI_Coding",
        "createdAt": "2026-08-04T07:06:55.378Z",
        "userEmail": "dev@example.com",
    }))
    assert result.status == "valid", result
    assert result.account_info == {
        "email": "dev@example.com", "key_name": "AI_Coding"}

    result, _ = _verify(FakeResponse({
        "apiKeyName": "Prod", "userEmail": "dev@example.com", "userId": 314,
        "userFirstName": "Bo", "userLastName": "He",
    }))
    assert result.status == "valid", result
    assert result.account_info == {
        "email": "dev@example.com", "name": "Bo He",
        "user_id": 314, "key_name": "Prod"}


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
        FakeResponse({"apiKeyName": "  ", "userEmail": ""}, 200),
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


def test_actions_declared_only_with_valid_credentials():
    assert plugin.actions(None) == []
    assert plugin.actions({}) == []
    assert plugin.actions({"api_key": "  "}) == []
    assert plugin.actions({"api_key": API_KEY, "base_url": "ftp://x"}) == []

    acts = plugin.actions(DATA)
    assert [a["id"] for a in acts] == [
        "account_info", "list_models", "list_agents", "get_agent"]
    by_id = {a["id"]: a for a in acts}
    assert by_id["list_agents"]["kind"] == "list"
    assert [f["key"] for f in by_id["list_agents"]["fields"]] == ["limit", "cursor"]
    assert by_id["list_agents"]["row_actions"][0]["id"] == "get_agent"
    assert by_id["list_agents"]["row_actions"][0]["params"] == {"id": "$row.id"}
    assert by_id["get_agent"]["fields"][0]["key"] == "id"
    assert by_id["get_agent"]["fields"][0]["required"] is True


def test_action_account_info_success_and_errors():
    payload = {
        "apiKeyName": "AI_Coding",
        "createdAt": "2026-08-04T07:06:55.378Z",
        "userEmail": "dev@example.com",
    }
    result, client = _action("account_info", {}, DATA, FakeResponse(payload))
    assert result["ok"] is True, result
    fields = {row["field"]: row["value"] for row in result["rows"]}
    assert fields["Key 名称"] == "AI_Coding"
    assert fields["邮箱"] == "dev@example.com"
    assert fields["创建时间"] == "2026-08-04T07:06:55.378Z"
    call = client.calls[0]
    assert call["url"] == "https://api.cursor.com/v0/me"
    assert call["headers"]["Authorization"] == f"Bearer {API_KEY}"

    result, _ = _action(
        "account_info", {}, DATA,
        FakeResponse({"error": f"bad {API_KEY}"}, status=401))
    assert result["ok"] is False
    assert "401" in result["error"]
    assert API_KEY not in result["error"]

    result, _ = _action("account_info", {}, DATA, FakeResponse({"status": "ok"}))
    assert result["ok"] is False
    assert "无法确认账号信息" in result["error"]

    result, _ = _action("account_info", {}, DATA, FakeResponse(_NOT_JSON, 200))
    assert result["ok"] is False
    assert "不是预期的 JSON" in result["error"]


def test_action_list_models_success_and_errors():
    payload = {"models": ["composer-2.5", "gpt-5.6-sol-high"]}
    result, client = _action("list_models", {}, DATA, FakeResponse(payload))
    assert result["ok"] is True, result
    assert result["rows"] == [
        {"model": "composer-2.5"}, {"model": "gpt-5.6-sol-high"}]
    assert client.calls[0]["url"] == "https://api.cursor.com/v0/models"

    result, _ = _action("list_models", {}, DATA, FakeResponse({"models": "x"}))
    assert result["ok"] is False
    assert "格式异常" in result["error"]

    result, _ = _action(
        "list_models", {}, DATA,
        FakeResponse({"message": f"denied {API_KEY}"}, status=403))
    assert result["ok"] is False
    assert "403" in result["error"]
    assert API_KEY not in result["error"]


def test_action_list_agents_success_params_and_errors():
    payload = {
        "agents": [
            {
                "id": "bc-1", "name": "Agent One", "status": "RUNNING",
                "source": {"repository": "github.com/o/r", "ref": "main"},
                "createdAt": "2026-08-06T03:45:51.407Z",
                "linesAdded": 5, "filesChanged": 2,
            },
            {
                "id": "bc-2", "name": "Agent Two", "status": "FINISHED",
                "source": {}, "target": {"url": "https://cursor.com/agents/bc-2"},
            },
        ],
        "nextCursor": "next-token",
    }
    result, client = _action(
        "list_agents", {"limit": "999", "cursor": "abc"}, DATA, FakeResponse(payload))
    assert result["ok"] is True, result
    assert result["total"] == 2
    assert result["has_more"] is True
    assert result["rows"][0]["id"] == "bc-1"
    assert result["rows"][0]["repository"] == "github.com/o/r"
    assert result["rows"][0]["lines_added"] == 5
    assert result["rows"][1]["repository"] == "—"
    call = client.calls[0]
    assert call["url"] == "https://api.cursor.com/v0/agents"
    assert call["params"] == {"limit": 100, "cursor": "abc"}

    result, client = _action(
        "list_agents", {}, DATA, FakeResponse({"agents": [], "nextCursor": None}))
    assert result["ok"] is True and result["has_more"] is False
    assert client.calls[0]["params"] == {"limit": 20}

    result, _ = _action("list_agents", {}, DATA, FakeResponse({"agents": "x"}))
    assert result["ok"] is False
    assert "格式异常" in result["error"]

    result, _ = _action(
        "list_agents", {}, DATA,
        FakeResponse({"message": f"missing {API_KEY}"}, status=404))
    assert result["ok"] is False
    assert "404" in result["error"]
    assert API_KEY not in result["error"]


def test_action_get_agent_success_and_errors():
    payload = {
        "id": "bc/1", "name": "Agent", "status": "FINISHED",
        "source": {"repository": "github.com/o/r", "ref": "main",
                   "prUrl": "https://github.com/o/r/pull/1"},
        "target": {"url": "https://cursor.com/agents/bc/1",
                   "branchName": "agent-branch", "prUrl": "https://github.com/o/r/pull/1"},
        "createdAt": "2026-08-06T03:45:51.407Z",
        "linesAdded": 1, "filesChanged": 2,
    }
    result, client = _action("get_agent", {"id": "bc/1"}, DATA, FakeResponse(payload))
    assert result["ok"] is True, result
    fields = {row["field"]: row["value"] for row in result["rows"]}
    assert fields["ID"] == "bc/1"
    assert fields["目标分支"] == "agent-branch"
    assert fields["变更文件数"] == "2"
    assert client.calls[0]["url"] == "https://api.cursor.com/v0/agents/bc%2F1"

    result, _ = _action("get_agent", {}, DATA, FakeResponse(payload))
    assert result["ok"] is False
    assert "缺少智能体 ID" in result["error"]

    result, _ = _action(
        "get_agent", {"id": "bc-1"}, DATA,
        FakeResponse({"message": f"bad {API_KEY}"}, status=401))
    assert result["ok"] is False
    assert API_KEY not in result["error"]

    result, _ = _action(
        "get_agent", {"id": "bc-1"}, DATA, FakeResponse({"message": "x"}, status=200))
    assert result["ok"] is False
    assert "格式异常" in result["error"]


def test_action_errors_missing_key_bad_base_unknown_and_exception():
    result, client = _action("account_info", {}, {}, FakeResponse({}))
    assert result["ok"] is False
    assert "缺少 API Key" in result["error"]
    assert client.calls == []

    result, client = _action(
        "account_info", {}, {"api_key": API_KEY, "base_url": "api.cursor.com"},
        FakeResponse({}))
    assert result["ok"] is False
    assert "Base URL" in result["error"]
    assert client.calls == []

    result, _ = _action("nope", {}, DATA, FakeResponse({}))
    assert result["ok"] is False
    assert "未知操作" in result["error"]

    result, _ = _action(
        "account_info", {}, DATA, httpx.ConnectError(f"boom {API_KEY}"))
    assert result["ok"] is False
    assert "执行异常" in result["error"]
    assert API_KEY not in result["error"]


def test_display_summary():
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
