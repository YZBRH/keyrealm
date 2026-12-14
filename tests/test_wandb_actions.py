"""W&B 插件单测：验证分支 + 账号信息 + 项目列表（FakeClient，不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "wandb_plugin_test", ROOT / "plugins" / "dev" / "wandb" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {"api_key": "wandb_v1_test_key_1234567890"}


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
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers or {}, "json": json or {}})
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def use_client(client):
    plugin.make_client = lambda *a, **k: client


def test_validate():
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"api_key": ""}) == ["API Key 不能为空"]
    assert plugin.validate(DATA) == []


def test_verify_valid():
    use_client(FakeClient(FakeResponse({"data": {"viewer": {"username": "alice", "email": "a@x.com"}}})))
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert result.account_info == {"username": "alice", "email": "a@x.com"}


def test_verify_invalid_401():
    use_client(FakeClient(FakeResponse({}, 401)))
    result = plugin.verify(DATA)
    assert result.status == "invalid"


def test_verify_403_html_is_error():
    """403 的 HTML / 边缘拦截页无法确认认证状态 → error，不能判 restricted。"""
    use_client(FakeClient(FakeResponse(
        None, 403, text="<html>403 Forbidden</html>", json_raises=True)))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "403" in result.message
    assert "无法确认" in result.message


def test_verify_403_json_auth_error_is_restricted():
    """只有明确 JSON 鉴权 / 权限错误才 restricted。"""
    use_client(FakeClient(FakeResponse(
        {"errors": [{"message": "permission denied",
                     "extensions": {"code": "PERMISSION_DENIED"}}]}, 403)))
    result = plugin.verify(DATA)
    assert result.status == "restricted"
    assert "permission denied" in result.message


def test_verify_403_json_non_auth_is_error():
    use_client(FakeClient(FakeResponse({"message": "server under maintenance"}, 403)))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "无法确认" in result.message


def test_verify_200_non_json_is_error():
    """200 但返回 HTML（门户 / 边缘拦截）不能判无效。"""
    use_client(FakeClient(FakeResponse(
        None, 200, text="<html>sign in</html>", json_raises=True)))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "JSON" in result.message


def test_verify_200_without_viewer_is_invalid():
    use_client(FakeClient(FakeResponse({"errors": [{"message": "invalid api key"}]})))
    result = plugin.verify(DATA)
    assert result.status == "invalid"


def test_verify_200_non_auth_error_is_error():
    use_client(FakeClient(FakeResponse({"errors": [{"message": "service unavailable"}]})))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "无法确认" in result.message


def test_verify_500():
    use_client(FakeClient(FakeResponse({"message": "boom"}, 500)))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "500" in result.message


def test_verify_missing_key():
    result = plugin.verify({})
    assert result.status == "invalid"
    assert "为空" in result.message


def test_actions():
    assert plugin.actions({}) == []
    actions = plugin.actions(DATA)
    assert [a["id"] for a in actions] == ["account_info", "list_projects"]
    assert not any(a.get("write") for a in actions)
    assert actions[1]["kind"] == "list"


def test_account_info():
    client = FakeClient(FakeResponse({"data": {"viewer": {"username": "alice", "email": "a@x.com"}}}))
    use_client(client)
    result = plugin.run_action("account_info", {}, DATA)
    assert result["ok"] is True
    assert "alice" in result["output"]
    assert client.calls[0]["headers"]["Authorization"] == f"Bearer {DATA['api_key']}"


def test_list_projects():
    payload = {"data": {"viewer": {"username": "alice", "teams": {"edges": [
        {"node": {"name": "team-a", "projects": {"edges": [
            {"node": {"name": "proj-1", "description": "第一个项目"}},
            {"node": {"name": "proj-2", "description": None}},
        ]}}},
        {"node": {"name": "team-b", "projects": {"edges": []}}},
    ]}}}}
    client = FakeClient(FakeResponse(payload))
    use_client(client)
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is True
    assert result["total"] == 2
    assert result["rows"][0] == {
        "entity": "team-a", "project": "proj-1", "description": "第一个项目"}
    assert result["rows"][1]["description"] == "-"


def test_account_info_non_json():
    use_client(FakeClient(FakeResponse(
        None, 200, text="<html>proxy</html>", json_raises=True)))
    result = plugin.run_action("account_info", {}, DATA)
    assert result["ok"] is False
    assert "JSON" in result["error"]


def test_list_projects_500():
    use_client(FakeClient(FakeResponse({"message": "boom"}, 500)))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "500" in result["error"]


def test_list_projects_non_json():
    use_client(FakeClient(FakeResponse(
        None, 200, text="<html>proxy</html>", json_raises=True)))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "JSON" in result["error"]


def test_list_projects_401():
    use_client(FakeClient(FakeResponse({}, 401)))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "401" in result["error"]


def test_list_projects_403():
    use_client(FakeClient(FakeResponse({}, 403, text="<html>403</html>")))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "403" in result["error"]


def test_list_projects_graphql_error():
    use_client(FakeClient(FakeResponse({"errors": [{"message": "permission denied"}]})))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "permission denied" in result["error"]


def test_list_projects_malformed():
    use_client(FakeClient(FakeResponse({"data": {"viewer": {"username": "alice", "teams": {}}}})))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "edges" in result["error"]


def test_run_action_unknown_and_missing():
    assert plugin.run_action("nope", {}, DATA)["ok"] is False
    result = plugin.run_action("list_projects", {}, {})
    assert result["ok"] is False
    assert "缺少" in result["error"]


def test_run_action_exception_boundary():
    use_client(FakeClient(RuntimeError("network")))
    result = plugin.run_action("list_projects", {}, DATA)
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
