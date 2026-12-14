"""Langfuse 插件单测：验证分支 + 三个只读操作（全部用 FakeClient，不联网）。"""
import base64
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "langfuse_plugin_test", ROOT / "plugins" / "api" / "langfuse" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {
    "host": "https://cloud.langfuse.com",
    "public_key": "pk-lf-test-public",
    "secret_key": "sk-lf-test-secret",
}


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self._payload = payload
        self.status_code = status
        self.text = text if text is not None else json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, responses=None):
        # 按 URL 子串匹配；值是 FakeResponse 或异常实例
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
        return FakeResponse({"message": "not found"}, 404)


def use_client(monkeypatch, client):
    plugin.make_client = lambda *a, **k: client


def test_validate():
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"public_key": "", "secret_key": ""}) == [
        "Public Key 不能为空", "Secret Key 不能为空"]
    assert plugin.validate({**DATA, "host": "cloud.langfuse.com"}) == [
        "实例地址需以 http:// 或 https:// 开头"]
    assert plugin.validate(DATA) == []


def test_verify_valid_with_project():
    client = FakeClient({"/api/public/projects": FakeResponse({"data": [
        {"id": "p1", "name": "customer-service-test",
         "organization": {"id": "o1", "name": "xs tech"}, "metadata": {}},
    ]})})
    use_client(None, client)
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert "customer-service-test" in result.message
    assert result.account_info is None
    expected = base64.b64encode(
        b"pk-lf-test-public:sk-lf-test-secret").decode()
    assert client.calls[0]["headers"]["Authorization"] == f"Basic {expected}"
    assert client.calls[0]["url"] == "https://cloud.langfuse.com/api/public/projects"


def test_verify_valid_with_empty_data_list():
    client = FakeClient({"/api/public/projects": FakeResponse({"data": []})})
    use_client(None, client)
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert result.message == "凭证有效"


def test_verify_200_without_api_shape_is_error():
    # 200 但不是 Langfuse Public API 形状（如 SPA catch-all 返回 HTML / 顶层数组 /
    # 没有 data 列表）一律判 error，避免假绿。
    for payload in (
        [],
        "<html>langfuse spa</html>",
        {"object": "list"},
        {"data": {"id": "not-a-list"}},
    ):
        use_client(None, FakeClient({"/api/public/projects": FakeResponse(payload)}))
        result = plugin.verify(DATA)
        assert result.status == "error", (payload, result.status)
        assert "无法确认" in result.message


def test_verify_invalid_on_401():
    use_client(None, FakeClient({"/api/public/projects": FakeResponse({}, 401)}))
    result = plugin.verify(DATA)
    assert result.status == "invalid"
    assert "401" in result.message


def test_verify_restricted_on_403():
    use_client(None, FakeClient({"/api/public/projects": FakeResponse(
        {"message": "Forbidden"}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "restricted"
    assert "403" in result.message


def test_verify_403_without_json_error_body_is_error():
    # 403 的正文必须是可解析的非空 JSON 错误体；HTML / 空体 / 非 JSON 更像
    # WAF 或门户拦截，不能据此判 restricted。
    cases = (
        FakeResponse("<html>waf</html>", 403),
        FakeResponse(None, 403),
        FakeResponse({}, 403, text=""),
        FakeResponse([], 403),
    )
    for response in cases:
        use_client(None, FakeClient({"/api/public/projects": response}))
        result = plugin.verify(DATA)
        assert result.status == "error", (response.text, result.status)
        assert "403" in result.message


def test_verify_404_and_500_are_error():
    use_client(None, FakeClient({"/api/public/projects": FakeResponse({}, 404)}))
    assert plugin.verify(DATA).status == "error"
    use_client(None, FakeClient({"/api/public/projects": FakeResponse({"msg": "boom"}, 500)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "500" in result.message and "boom" in result.message


def test_verify_missing_keys():
    result = plugin.verify({"host": "https://cloud.langfuse.com"})
    assert result.status == "invalid"
    assert "为空" in result.message


def test_host_normalization():
    assert plugin._base(None) == "https://cloud.langfuse.com"
    assert plugin._base("https://lf.example.com/") == "https://lf.example.com"
    assert plugin._base("https://lf.example.com/api/public/") == "https://lf.example.com"


def test_actions():
    assert plugin.actions({}) == []
    ids = [a["id"] for a in plugin.actions(DATA)]
    assert ids == ["list_projects", "list_observations", "list_scores"]
    assert all(a["kind"] == "list" for a in plugin.actions(DATA))
    assert not any(a.get("write") for a in plugin.actions(DATA))


def test_run_action_unknown_and_missing():
    assert plugin.run_action("nope", {}, DATA)["ok"] is False
    result = plugin.run_action("list_projects", {}, {"host": DATA["host"]})
    assert result["ok"] is False
    assert "缺少" in result["error"]


def test_list_projects():
    client = FakeClient({"/api/public/projects": FakeResponse({"data": [
        {"id": "p1", "name": "客户服务"},
        {"id": "p2", "name": "内部"},
    ]})})
    use_client(None, client)
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is True
    assert result["total"] == 2
    assert result["rows"][0] == {"name": "客户服务", "id": "p1"}


def test_list_projects_error():
    use_client(None, FakeClient({"/api/public/projects": FakeResponse({}, 401)}))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "401" in result["error"]


def test_action_403_without_json_error_body_is_error():
    """操作层与 verify 同口径：空体 / HTML / 非 JSON 不能判权限受限。"""
    for response in (
        FakeResponse("<html>waf</html>", 403),
        FakeResponse(None, 403, text=""),
        FakeResponse({}, 403, text=""),
        FakeResponse([], 403),
    ):
        use_client(None, FakeClient({"/api/public/projects": response}))
        result = plugin.run_action("list_projects", {}, DATA)
        assert result["ok"] is False, (response.text, result)
        assert "无法确认" in result["error"]
        assert "WAF" in result["error"]


def test_action_403_with_json_error_body_is_restricted():
    use_client(None, FakeClient({"/api/public/projects": FakeResponse(
        {"message": "Forbidden"}, 403)}))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "403" in result["error"]
    assert "无权访问" in result["error"]


def test_list_actions_reject_malformed_200_response():
    """HTTP 200 但正文不是 Langfuse 数据（门户页 / 代理拦截）必须报错，而非 ok+空列表。"""
    endpoints = {
        "list_projects": "/api/public/projects",
        "list_observations": "/api/public/v2/observations",
        "list_scores": "/api/public/v3/scores",
    }
    malformed = (
        [],
        "<html>portal</html>",
        {"object": "list"},
        {"data": {"id": "not-a-list"}},
        None,
    )
    for action_id, path in endpoints.items():
        for payload in malformed:
            use_client(None, FakeClient({path: FakeResponse(payload)}))
            result = plugin.run_action(action_id, {}, DATA)
            assert result == {
                "ok": False,
                "error": "响应不是 Langfuse 数据（可能是门户页/代理拦截）",
            }, (action_id, payload, result)


def test_list_observations():
    client = FakeClient({"/api/public/v2/observations": FakeResponse({"data": [
        {"id": "o1", "name": "chat", "type": "GENERATION",
         "startTime": "2026-12-12T00:00:00Z", "latency": 1.25},
    ], "meta": {"page": 1}})})
    use_client(None, client)
    result = plugin.run_action("list_observations", {"limit": "5"}, DATA)
    assert result["ok"] is True
    call = client.calls[0]
    assert call["url"] == "https://cloud.langfuse.com/api/public/v2/observations"
    # v2 默认只回 core,basic，latency 在 metrics 组，必须显式请求
    assert call["params"] == {"limit": 5, "fields": "core,basic,metrics"}
    assert result["rows"][0] == {
        "id": "o1", "name": "chat", "type": "GENERATION",
        "startTime": "2026-12-12T00:00:00Z", "latency": 1.25,
    }


def test_list_observations_limit_fallback():
    client = FakeClient({"/api/public/v2/observations": FakeResponse({"data": []})})
    use_client(None, client)
    result = plugin.run_action("list_observations", {"limit": "abc"}, DATA)
    assert result["ok"] is True
    assert client.calls[0]["params"] == {"limit": 20, "fields": "core,basic,metrics"}


def test_list_observations_404_hints_v1_endpoint():
    use_client(None, FakeClient({"/api/public/v2/observations": FakeResponse(
        {"message": "not found"}, 404)}))
    result = plugin.run_action("list_observations", {}, DATA)
    assert result["ok"] is False
    assert "404" in result["error"]
    assert "v2/observations" in result["error"]
    assert "/api/public/observations" in result["error"]
    assert "请升级" not in result["error"]


def test_list_scores():
    client = FakeClient({"/api/public/v3/scores": FakeResponse({"data": [
        {"id": "s1", "name": "quality", "value": 0.9, "timestamp": "2026-12-12T00:00:00Z"},
    ]})})
    use_client(None, client)
    result = plugin.run_action("list_scores", {}, DATA)
    assert result["ok"] is True
    assert result["rows"][0]["value"] == 0.9
    call = client.calls[0]
    assert call["url"] == "https://cloud.langfuse.com/api/public/v3/scores"
    assert call["params"] == {"limit": 20}


def test_list_scores_404_hints_v1_endpoint():
    use_client(None, FakeClient({"/api/public/v3/scores": FakeResponse(
        {"message": "not found"}, 404)}))
    result = plugin.run_action("list_scores", {}, DATA)
    assert result["ok"] is False
    assert "v3/scores" in result["error"]
    assert "/api/public/scores" in result["error"]
    assert "请升级" not in result["error"]


def test_list_projects_404_is_not_misleading_about_upgrade():
    use_client(None, FakeClient({"/api/public/projects": FakeResponse(
        {"message": "not found"}, 404)}))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "404" in result["error"]
    assert "Public API" in result["error"]
    assert "请升级" not in result["error"]


def test_run_action_exception_boundary():
    use_client(None, FakeClient({"/api/public/projects": RuntimeError("network")}))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    assert "RuntimeError" in result["error"]


# ── 输出净化：Basic 令牌 / Public Key / Secret Key 不得回显 ──

def _basic_token():
    return base64.b64encode(
        f"{DATA['public_key']}:{DATA['secret_key']}".encode()).decode()


def test_verify_error_body_redacts_basic_token_and_keys():
    token = _basic_token()
    body = ('{"message":"bad auth Basic ' + token
            + " for " + DATA["public_key"] + ":" + DATA["secret_key"] + '"}')
    use_client(None, FakeClient({"/api/public/projects": FakeResponse(
        None, 500, text=body)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    for secret in (DATA["public_key"], DATA["secret_key"], token, f"Basic {token}"):
        assert secret not in result.message, (secret, result.message)
    assert "***" in result.message, result.message


def test_run_action_error_body_redacts_basic_token_and_keys():
    token = _basic_token()
    body = ('{"message":"upstream echoed Basic ' + token
            + " and " + DATA["public_key"] + ":" + DATA["secret_key"] + '"}')
    use_client(None, FakeClient({"/api/public/projects": FakeResponse(
        None, 500, text=body)}))
    result = plugin.run_action("list_projects", {}, DATA)
    assert result["ok"] is False
    for secret in (DATA["public_key"], DATA["secret_key"], token, f"Basic {token}"):
        assert secret not in result["error"], (secret, result["error"])
    assert "***" in result["error"], result["error"]


def test_normal_response_is_not_over_redacted():
    client = FakeClient({"/api/public/projects": FakeResponse({"data": [
        {"id": "p1", "name": "customer-service-test"}]})})
    use_client(None, client)
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert "***" not in result.message, result.message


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
