"""HuggingFace 插件单测：账号信息 + 我的模型/数据集/Spaces + 模型搜索（FakeClient）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "huggingface_plugin_test", ROOT / "plugins" / "dev" / "huggingface" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {"token": "hf_test_token_1234567890"}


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
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({"name": "alice", "type": "user"})}))
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert result.account_info == {"name": "alice", "type": "user"}


def test_verify_invalid_401():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({}, 401)}))
    result = plugin.verify(DATA)
    assert result.status == "invalid"


def test_verify_unconfirmed_500():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({"error": "boom"}, 500)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "500" in result.message


def test_verify_403_is_error_not_invalid():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "403" in result.message


def test_verify_200_non_json_is_error():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse(
        None, 200, text="<html>proxy</html>", json_raises=True)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "JSON" in result.message


def test_verify_200_without_name_is_error():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({"type": "user"})}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "name" in result.message


def test_verify_network_exception_is_error():
    use_client(FakeClient({"/api/whoami-v2": RuntimeError("network")}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "RuntimeError" in result.message


def test_actions():
    assert plugin.actions({}) == []
    actions = plugin.actions(DATA)
    assert [a["id"] for a in actions] == [
        "account_info", "my_models", "my_datasets", "my_spaces", "search_models"]
    assert all(a["kind"] in ("form", "list") for a in actions)
    assert not any(a.get("write") for a in actions)
    search = [a for a in actions if a["id"] == "search_models"][0]
    assert search["fields"][0]["required"] is True


def test_account_info():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse(
        {"name": "alice", "type": "user", "plan": "pro"})}))
    result = plugin.run_action("account_info", {}, DATA)
    assert result["ok"] is True
    assert "alice" in result["output"] and "pro" in result["output"]


def test_my_models():
    client = FakeClient({
        "/api/whoami-v2": FakeResponse({"name": "alice"}),
        "/api/models": FakeResponse([{
            "id": "alice/bert-demo", "pipeline_tag": "text-classification",
            "downloads": 12, "likes": 3, "private": False,
            "lastModified": "2026-01-01T00:00:00.000Z",
        }]),
    })
    use_client(client)
    result = plugin.run_action("my_models", {}, DATA)
    assert result["ok"] is True
    assert result["rows"][0] == {
        "id": "alice/bert-demo", "pipeline_tag": "text-classification",
        "downloads": 12, "likes": 3, "private": "公开",
        "lastModified": "2026-01-01T00:00:00.000Z",
    }
    assert client.calls[-1]["params"] == {"author": "alice", "limit": 50}
    assert client.calls[-1]["headers"]["Authorization"] == f"Bearer {DATA['token']}"


def test_my_datasets():
    client = FakeClient({
        "/api/whoami-v2": FakeResponse({"name": "alice"}),
        "/api/datasets": FakeResponse([{
            "id": "alice/data", "downloads": 7, "likes": 1,
            "private": True, "lastModified": "2026-02-01T00:00:00.000Z",
        }]),
    })
    use_client(client)
    result = plugin.run_action("my_datasets", {}, DATA)
    assert result["ok"] is True
    assert result["rows"][0]["id"] == "alice/data"
    assert result["rows"][0]["private"] == "私有"
    assert "pipeline_tag" not in result["rows"][0]


def test_my_spaces():
    client = FakeClient({
        "/api/whoami-v2": FakeResponse({"name": "alice"}),
        "/api/spaces": FakeResponse([{
            "id": "alice/demo-space", "sdk": "gradio", "likes": 5,
            "private": False, "lastModified": "2026-03-01T00:00:00.000Z",
        }]),
    })
    use_client(client)
    result = plugin.run_action("my_spaces", {}, DATA)
    assert result["ok"] is True
    assert result["rows"][0]["sdk"] == "gradio"


def test_my_models_whoami_401():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({}, 401)}))
    result = plugin.run_action("my_models", {}, DATA)
    assert result["ok"] is False
    assert "401" in result["error"]


def test_my_models_missing_username():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({"name": ""})}))
    result = plugin.run_action("my_models", {}, DATA)
    assert result["ok"] is False
    assert "用户名" in result["error"]


def test_my_models_bad_payload():
    client = FakeClient({
        "/api/whoami-v2": FakeResponse({"name": "alice"}),
        "/api/models": FakeResponse({"not": "a list"}),
    })
    use_client(client)
    result = plugin.run_action("my_models", {}, DATA)
    assert result["ok"] is False
    assert "列表" in result["error"]


def test_search_models():
    client = FakeClient({
        "/api/models": FakeResponse([{
            "id": "google/bert", "pipeline_tag": "fill-mask",
            "downloads": 100, "likes": 9, "private": False,
            "lastModified": "2026-04-01T00:00:00.000Z",
        }]),
    })
    use_client(client)
    result = plugin.run_action("search_models", {"q": "bert"}, DATA)
    assert result["ok"] is True
    assert result["rows"][0]["id"] == "google/bert"
    assert client.calls[0]["params"] == {"search": "bert", "limit": 50}


def test_search_models_requires_query():
    result = plugin.run_action("search_models", {"q": "  "}, DATA)
    assert result["ok"] is False
    assert "关键词" in result["error"]


def test_search_models_401():
    use_client(FakeClient({"/api/models": FakeResponse({}, 401)}))
    result = plugin.run_action("search_models", {"q": "bert"}, DATA)
    assert result["ok"] is False
    assert "401" in result["error"]


def test_my_models_list_500():
    client = FakeClient({
        "/api/whoami-v2": FakeResponse({"name": "alice"}),
        "/api/models": FakeResponse({"error": "boom"}, 500),
    })
    use_client(client)
    result = plugin.run_action("my_models", {}, DATA)
    assert result["ok"] is False
    assert "500" in result["error"]


def test_my_models_list_non_json():
    client = FakeClient({
        "/api/whoami-v2": FakeResponse({"name": "alice"}),
        "/api/models": FakeResponse(
            None, 200, text="<html>proxy</html>", json_raises=True),
    })
    use_client(client)
    result = plugin.run_action("my_models", {}, DATA)
    assert result["ok"] is False
    assert "JSON" in result["error"]


def test_my_models_whoami_500():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({}, 500)}))
    result = plugin.run_action("my_models", {}, DATA)
    assert result["ok"] is False
    assert "500" in result["error"]


def test_account_info_403():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({}, 403)}))
    result = plugin.run_action("account_info", {}, DATA)
    assert result["ok"] is False
    assert "403" in result["error"]


def test_account_info_200_non_json_is_error():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse(
        None, 200, text="<html>proxy</html>", json_raises=True)}))
    result = plugin.run_action("account_info", {}, DATA)
    assert result["ok"] is False
    assert "JSON" in result["error"]


def test_account_info_200_empty_object_is_error():
    use_client(FakeClient({"/api/whoami-v2": FakeResponse({})}))
    result = plugin.run_action("account_info", {}, DATA)
    assert result["ok"] is False
    assert "空对象" in result["error"]


def test_account_info_200_without_name_is_error():
    """与 verify 一致：200 但缺少 name 不算有效账号信息。"""
    for payload in (
        {"type": "user"},
        {"name": "", "type": "user", "plan": "pro"},
    ):
        use_client(FakeClient({"/api/whoami-v2": FakeResponse(payload)}))
        result = plugin.run_action("account_info", {}, DATA)
        assert result["ok"] is False, payload
        assert "name" in result["error"], payload


def test_search_models_500():
    use_client(FakeClient({"/api/models": FakeResponse({"error": "boom"}, 500)}))
    result = plugin.run_action("search_models", {"q": "bert"}, DATA)
    assert result["ok"] is False
    assert "500" in result["error"]


def test_search_models_non_json():
    use_client(FakeClient({"/api/models": FakeResponse(
        None, 200, text="<html>proxy</html>", json_raises=True)}))
    result = plugin.run_action("search_models", {"q": "bert"}, DATA)
    assert result["ok"] is False
    assert "JSON" in result["error"]


def test_run_action_unknown_and_missing():
    assert plugin.run_action("nope", {}, DATA)["ok"] is False
    result = plugin.run_action("account_info", {}, {})
    assert result["ok"] is False
    assert "缺少" in result["error"]


def test_run_action_exception_boundary():
    use_client(FakeClient({"/api/whoami-v2": RuntimeError("network")}))
    result = plugin.run_action("account_info", {}, DATA)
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
