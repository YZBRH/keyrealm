"""npm 插件单测：验证分支 + 三个只读操作（FakeClient，不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "npm_plugin_test", ROOT / "plugins" / "dev" / "npm" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {"token": "npm_test_token_1234567890"}


class FakeResponse:
    def __init__(self, payload, status=200, text=None, json_raises=False):
        self._payload = payload
        self.status_code = status
        self.text = text if text is not None else json.dumps(payload, ensure_ascii=False)
        self.json_raises = json_raises

    def json(self):
        if self.json_raises:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None, params=None):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        for key, value in self.responses.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        return FakeResponse({}, 404)


def use_client(client):
    plugin.make_client = lambda *a, **k: client


def test_validate():
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"token": ""}) == ["Token 不能为空"]
    assert plugin.validate(DATA) == []


def test_verify_valid():
    use_client(FakeClient({"/-/whoami": FakeResponse({"username": "alice"})}))
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert result.account_info == {"username": "alice"}


def test_verify_invalid_401():
    use_client(FakeClient({"/-/whoami": FakeResponse({}, 401)}))
    result = plugin.verify(DATA)
    assert result.status == "invalid"
    assert "401" in result.message


def test_verify_unconfirmed_500():
    use_client(FakeClient({"/-/whoami": FakeResponse({"message": "boom"}, 500)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "500" in result.message and "boom" in result.message


def test_verify_403_is_error_not_invalid():
    use_client(FakeClient({"/-/whoami": FakeResponse({}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "403" in result.message


def test_verify_200_non_json_is_error():
    use_client(FakeClient({"/-/whoami": FakeResponse(
        None, 200, text="<html>proxy</html>", json_raises=True)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "JSON" in result.message


def test_verify_200_without_username_is_error():
    use_client(FakeClient({"/-/whoami": FakeResponse({"user": "alice"})}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "username" in result.message


def test_verify_network_exception_is_error():
    use_client(FakeClient({"/-/whoami": RuntimeError("network")}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "RuntimeError" in result.message


def test_verify_missing_token():
    result = plugin.verify({})
    assert result.status == "invalid"
    assert "为空" in result.message


def test_actions():
    assert plugin.actions({}) == []
    actions = plugin.actions(DATA)
    assert [a["id"] for a in actions] == ["whoami", "list_tokens", "user_profile"]
    assert not any(a.get("write") for a in actions)
    assert actions[1]["kind"] == "list"
    assert {c["key"] for c in actions[1]["columns"]} == {
        "fingerprint", "readonly", "cidr", "created", "updated"}


def test_run_action_unknown_and_missing():
    assert plugin.run_action("nope", {}, DATA)["ok"] is False
    result = plugin.run_action("whoami", {}, {})
    assert result["ok"] is False
    assert "缺少" in result["error"]


def test_whoami():
    client = FakeClient({"/-/whoami": FakeResponse({"username": "alice"})})
    use_client(client)
    result = plugin.run_action("whoami", {}, DATA)
    assert result["ok"] is True
    assert "alice" in result["output"]
    assert client.calls[0]["headers"]["Authorization"] == f"Bearer {DATA['token']}"


def test_whoami_401():
    use_client(FakeClient({"/-/whoami": FakeResponse({}, 401)}))
    result = plugin.run_action("whoami", {}, DATA)
    assert result["ok"] is False
    assert "401" in result["error"]


def test_whoami_non_json():
    use_client(FakeClient({"/-/whoami": FakeResponse(
        None, 200, text="<html>proxy</html>", json_raises=True)}))
    result = plugin.run_action("whoami", {}, DATA)
    assert result["ok"] is False
    assert "username" in result["error"]


def test_list_tokens_500():
    use_client(FakeClient({"/-/npm/v1/tokens": FakeResponse({"message": "boom"}, 500)}))
    result = plugin.run_action("list_tokens", {}, DATA)
    assert result["ok"] is False
    assert "500" in result["error"]


def test_user_profile_403():
    use_client(FakeClient({"/-/npm/v1/user": FakeResponse({}, 403)}))
    result = plugin.run_action("user_profile", {}, DATA)
    assert result["ok"] is False
    assert "403" in result["error"]


def test_user_profile_200_non_json_is_error():
    use_client(FakeClient({"/-/npm/v1/user": FakeResponse(
        None, 200, text="<html>proxy</html>", json_raises=True)}))
    result = plugin.run_action("user_profile", {}, DATA)
    assert result["ok"] is False
    assert "JSON" in result["error"]


def test_user_profile_200_empty_object_is_error():
    use_client(FakeClient({"/-/npm/v1/user": FakeResponse({})}))
    result = plugin.run_action("user_profile", {}, DATA)
    assert result["ok"] is False
    assert "空对象" in result["error"]


def test_user_profile_200_without_identity_is_error():
    """与 verify 一致：200 但没有 username/name 身份字段不算有效资料。"""
    for payload in (
        {"email": "alice@example.com", "email_verified": True},
        {"email": "alice@example.com", "username": "", "name": ""},
        {"username": "   ", "name": None},
    ):
        use_client(FakeClient({"/-/npm/v1/user": FakeResponse(payload)}))
        result = plugin.run_action("user_profile", {}, DATA)
        assert result["ok"] is False, payload
        assert "username/name" in result["error"], payload


def test_list_tokens():
    client = FakeClient({"/-/npm/v1/tokens": FakeResponse({
        "total": 1,
        "objects": [{
            "token": "[REDACTED]",
            "key": "48297953007cfb44e3451902d39c5bacf7a4f49369591e511de9f174afa90288",
            "cidr_whitelist": ["192.168.1.1/32"],
            "readonly": True,
            "created": "2026-01-01T00:00:00.000Z",
            "updated": "2026-02-01T00:00:00.000Z",
        }],
    })})
    use_client(client)
    result = plugin.run_action("list_tokens", {}, DATA)
    assert result["ok"] is True
    assert result["total"] == 1
    row = result["rows"][0]
    assert row["readonly"] == "只读"
    assert row["cidr"] == "192.168.1.1/32"
    assert row["fingerprint"].startswith("48297953007cfb44")
    assert "token" not in row
    assert client.calls[0]["params"] == {"perPage": 100}


def test_list_tokens_403():
    use_client(FakeClient({"/-/npm/v1/tokens": FakeResponse({}, 403)}))
    result = plugin.run_action("list_tokens", {}, DATA)
    assert result["ok"] is False
    assert "403" in result["error"]


def test_list_tokens_malformed():
    use_client(FakeClient({"/-/npm/v1/tokens": FakeResponse({"foo": []})}))
    result = plugin.run_action("list_tokens", {}, DATA)
    assert result["ok"] is False
    assert "objects" in result["error"]


def test_tfa_state_dict_pending_field():
    """pending=False 才是已启用；pending=True / 缺失 → 待确认。"""
    assert plugin._tfa_state({"pending": False, "mode": "auth-only"}) == "已启用（auth-only）"
    assert plugin._tfa_state({"pending": True, "mode": "auth-only"}) == "待确认（auth-only）"
    assert plugin._tfa_state({"mode": "auth-only"}) == "待确认（auth-only）"


def test_user_profile_does_not_leak_recovery_codes():
    client = FakeClient({"/-/npm/v1/user": FakeResponse({
        "name": "alice",
        "email": "alice@example.com",
        "email_verified": True,
        "tfa": ["RECOVERY-CODE-1", "RECOVERY-CODE-2"],
        "created": "2020-01-01T00:00:00.000Z",
        "updated": "2026-01-01T00:00:00.000Z",
    })})
    use_client(client)
    result = plugin.run_action("user_profile", {}, DATA)
    assert result["ok"] is True
    assert "alice@example.com" in result["output"]
    assert "恢复码已生成" in result["output"]
    assert "RECOVERY-CODE" not in result["output"]


def test_user_profile_401():
    use_client(FakeClient({"/-/npm/v1/user": FakeResponse({"message": "unauthorized"}, 401)}))
    result = plugin.run_action("user_profile", {}, DATA)
    assert result["ok"] is False
    assert "401" in result["error"]


def test_run_action_exception_boundary():
    use_client(FakeClient({"/-/whoami": RuntimeError("network")}))
    result = plugin.run_action("whoami", {}, DATA)
    assert result["ok"] is False
    assert "RuntimeError" in result["error"]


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
