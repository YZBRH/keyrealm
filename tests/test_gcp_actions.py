"""GCP 服务账号插件：只读操作 / capabilities 单测（FakeClient，不联网）。

运行：.venv/bin/python tests/test_gcp_actions.py
"""
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "cloud"))

import google_sa  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "gcp_plugin_test", ROOT / "plugins" / "cloud" / "gcp" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)


def _make_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")


PEM = _make_pem()
DATA = {
    "client_email": "svc@demo-proj.iam.gserviceaccount.com",
    "private_key": PEM,
    "project_id": "demo-proj",
}
DATA_NO_PROJECT = {
    "client_email": "svc@demo-proj.iam.gserviceaccount.com",
    "private_key": PEM,
}


class FakeResponse:
    def __init__(self, payload=None, status=200, text=None):
        self._payload = payload if payload is not None else {}
        self.status_code = status
        self.text = text if text is not None else json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    """只实现插件会用到的 post/get；router 返回 FakeResponse 或异常实例。"""

    def __init__(self, router):
        self.router = router
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self._respond("POST", url)

    def get(self, url, headers=None, **kwargs):
        self.calls.append(("GET", url, headers))
        return self._respond("GET", url)

    def _respond(self, method, url):
        result = self.router(method, url)
        if isinstance(result, BaseException):
            raise result
        return result


@contextmanager
def fake_http(router):
    clients = []

    def factory():
        client = FakeClient(router)
        clients.append(client)
        return client

    with patch.object(google_sa, "make_client", factory):
        yield clients


def _router(get_handler, token_status=200, token_payload=None):
    def router(method, url):
        if method == "POST":
            payload = token_payload if token_payload is not None else {
                "access_token": "ya29.fake", "expires_in": 3600, "token_type": "Bearer"}
            return FakeResponse(payload, status=token_status)
        return get_handler(url)

    return router


def _get_urls(clients):
    return [call[1] for client in clients for call in client.calls if call[0] == "GET"]


# ── actions / manifest ──────────────────────────────────

def test_actions_require_credentials():
    assert plugin.actions({}) == []
    assert plugin.actions({"client_email": "a@b", "private_key": ""}) == []


def test_actions_declares_four_lists():
    acts = plugin.actions(DATA)
    assert [a["id"] for a in acts] == [
        "list_projects", "list_buckets", "list_instances", "list_service_accounts"]
    assert {a["kind"] for a in acts} == {"list"}
    for act in acts:
        assert act["name"] and act["columns"]
        assert all("key" in col and "label" in col for col in act["columns"])
    # 非项目列表都带 project 输入项，且默认值来自凭据
    for act in acts[1:]:
        field = next(f for f in act["fields"] if f["key"] == "project")
        assert field["default"] == "demo-proj"


def test_manifest_version_and_description():
    manifest = json.loads(
        (ROOT / "plugins" / "cloud" / "gcp" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.2.0"
    assert "只读查询" in manifest["description"]


# ── 列表操作 ────────────────────────────────────────────

def test_list_projects_paginates():
    def get_handler(url):
        assert "cloudresourcemanager.googleapis.com/v1/projects" in url
        if "pageToken=page2" in url:
            return FakeResponse({"projects": [
                {"projectId": "p2", "name": "Two", "projectNumber": "22",
                 "lifecycleState": "ACTIVE"},
            ]})
        return FakeResponse({
            "projects": [
                {"projectId": "p1", "name": "One", "projectNumber": "11",
                 "lifecycleState": "ACTIVE"},
            ],
            "nextPageToken": "page2",
        })

    with fake_http(_router(get_handler)) as clients:
        out = plugin.run_action("list_projects", {}, DATA)

    assert out["ok"] is True
    assert [r["projectId"] for r in out["rows"]] == ["p1", "p2"]
    assert out["rows"][0]["projectNumber"] == "11"
    assert out["has_more"] is False
    urls = _get_urls(clients)
    assert "pageSize=100" in urls[0]
    assert "pageToken=page2" in urls[1]


def test_list_projects_truncates_at_max_pages_with_has_more():
    def get_handler(url):
        return FakeResponse({
            "projects": [{"projectId": "p", "name": "P", "projectNumber": "1",
                          "lifecycleState": "ACTIVE"}],
            "nextPageToken": "more",
        })

    with fake_http(_router(get_handler)) as clients:
        out = plugin.run_action("list_projects", {}, DATA)

    assert out["ok"] is True
    assert out["has_more"] is True
    assert len(out["rows"]) == plugin._MAX_PAGES
    assert len(_get_urls(clients)) == plugin._MAX_PAGES


def test_list_buckets_uses_form_or_credential_project():
    seen = []

    def get_handler(url):
        assert "storage.googleapis.com/storage/v1/b" in url
        assert "maxResults=100" in url
        seen.append(url)
        return FakeResponse({"items": [
            {"name": "bucket-a", "location": "US", "storageClass": "STANDARD",
             "timeCreated": "2024-01-01T00:00:00Z"},
        ]})

    with fake_http(_router(get_handler)):
        out = plugin.run_action("list_buckets", {}, DATA)
    assert out["ok"] is True
    assert out["rows"] == [{
        "name": "bucket-a", "location": "US", "storageClass": "STANDARD",
        "timeCreated": "2024-01-01T00:00:00Z"}]
    assert "project=demo-proj" in seen[0]

    with fake_http(_router(get_handler)):
        out = plugin.run_action("list_buckets", {"project": "other-proj"}, DATA)
    assert out["ok"] is True
    assert seen[1].count("project=other-proj") == 1


def test_list_instances_expands_zone_map():
    def get_handler(url):
        assert "/compute/v1/projects/demo-proj/aggregated/instances" in url
        assert "maxResults=100" in url
        return FakeResponse({"items": {
            "zones/us-central1-a": {"instances": [
                {"name": "vm-1", "status": "RUNNING",
                 "zone": "https://www.googleapis.com/compute/v1/projects/demo-proj/zones/us-central1-a",
                 "machineType": "https://www.googleapis.com/compute/v1/projects/demo-proj/zones/us-central1-a/machineTypes/e2-medium"},
            ]},
            "zones/europe-west1-b": {"instances": [
                {"name": "vm-2", "status": "TERMINATED",
                 "zone": "zones/europe-west1-b", "machineType": "machineTypes/n1-standard-1"},
            ], "warning": {"code": "NO_RESULTS_ON_PAGE"}},
        }})

    with fake_http(_router(get_handler)):
        out = plugin.run_action("list_instances", {}, DATA)

    assert out["ok"] is True
    assert [r["name"] for r in out["rows"]] == ["vm-1", "vm-2"]
    assert out["rows"][0]["zone"] == "us-central1-a"
    assert out["rows"][0]["machineType"] == "e2-medium"
    assert out["rows"][0]["status"] == "RUNNING"
    assert out["rows"][1]["zone"] == "europe-west1-b"


def test_list_service_accounts():
    def get_handler(url):
        assert "iam.googleapis.com/v1/projects/demo-proj/serviceAccounts" in url
        assert "pageSize=100" in url
        return FakeResponse({"accounts": [
            {"email": "svc@demo-proj.iam.gserviceaccount.com", "displayName": "svc",
             "uniqueId": "1234567890", "disabled": False},
            {"email": "old@demo-proj.iam.gserviceaccount.com", "displayName": "",
             "uniqueId": "9876543210", "disabled": True},
        ]})

    with fake_http(_router(get_handler)):
        out = plugin.run_action("list_service_accounts", {}, DATA)

    assert out["ok"] is True
    assert [r["email"] for r in out["rows"]] == [
        "svc@demo-proj.iam.gserviceaccount.com", "old@demo-proj.iam.gserviceaccount.com"]
    assert out["rows"][0]["disabled"] == "否"
    assert out["rows"][1]["disabled"] == "是"


def test_missing_or_bad_project_gives_clear_error():
    with fake_http(_router(lambda url: FakeResponse({}))) as clients:
        out = plugin.run_action("list_buckets", {}, DATA_NO_PROJECT)
    assert out["ok"] is False
    assert "项目 ID" in out["error"]
    # 项目参数在本地就能判死，不应再发查询请求（只有换 token 的 POST）
    assert _get_urls(clients) == []

    with fake_http(_router(lambda url: FakeResponse({}))):
        out = plugin.run_action("list_instances", {"project": "../escape"}, DATA)
    assert out["ok"] is False and "格式不合法" in out["error"]


# ── 错误分层 ────────────────────────────────────────────

def test_run_action_token_refresh_failure_does_not_query():
    failed_token = {"error": "invalid_grant",
                    "error_description": "Invalid grant: account not found"}

    with fake_http(_router(lambda url: FakeResponse({}), token_status=400,
                           token_payload=failed_token)) as clients:
        out = plugin.run_action("list_projects", {}, DATA)

    assert out["ok"] is False
    assert "换取 access_token 失败" in out["error"]
    assert "已失效" in out["error"]
    assert _get_urls(clients) == []


def test_403_is_permission_or_api_disabled_not_invalid():
    def get_handler(url):
        return FakeResponse({"error": {
            "code": 403,
            "status": "PERMISSION_DENIED",
            "message": "Cloud Resource Manager API has not been used in project 123 before or it is disabled.",
        }}, status=403)

    with fake_http(_router(get_handler)):
        out = plugin.run_action("list_projects", {}, DATA)

    assert out["ok"] is False
    assert "权限不足或 API 未启用" in out["error"]
    assert "403" in out["error"]
    assert "has not been used" in out["error"]
    assert "凭据无效" not in out["error"]
    assert "服务账号已失效" not in out["error"]


def test_401_is_auth_failure_not_invalid():
    def get_handler(url):
        return FakeResponse({"error": {
            "code": 401, "status": "UNAUTHENTICATED", "message": "Request had invalid authentication credentials.",
        }}, status=401)

    with fake_http(_router(get_handler)):
        out = plugin.run_action("list_buckets", {}, DATA)

    assert out["ok"] is False
    assert "认证失败 (HTTP 401)" in out["error"]
    assert "过期" in out["error"] or "无效" in out["error"]
    # 「API 未启用」是 403 的语义，401 不应再提
    assert "API 未启用" not in out["error"]
    assert "不代表凭据失效" in out["error"]


def test_network_error_is_distinguished():
    def get_handler(url):
        return httpx.ConnectError("boom")

    with fake_http(_router(get_handler)):
        out = plugin.run_action("list_projects", {}, DATA)

    assert out["ok"] is False
    assert "网络请求失败（ConnectError）" in out["error"]

    def post_fail(method, url):
        if method == "POST":
            return httpx.ConnectTimeout("timeout")
        return FakeResponse({})

    with fake_http(post_fail):
        out = plugin.run_action("list_projects", {}, DATA)
    assert out["ok"] is False
    assert "网络请求失败（ConnectTimeout）" in out["error"]


def test_unknown_action_does_not_touch_network():
    def factory():
        raise AssertionError("未知操作不应联网")

    with patch.object(google_sa, "make_client", factory):
        out = plugin.run_action("delete_everything", {}, DATA)
    assert out == {"ok": False, "error": "未知操作"}


def test_200_non_json_is_error_for_lists():
    """上游 200 返回 HTML（非 JSON）时必须 ok=False，不能当成空列表。"""
    with fake_http(_router(lambda url: FakeResponse("<html>not json"))):
        out = plugin.run_action("list_projects", {}, DATA)
    assert out["ok"] is False
    assert "JSON" in out["error"] or "200" in out["error"]


def test_200_json_array_is_error_for_lists():
    with fake_http(_router(lambda url: FakeResponse([1, 2, 3]))):
        out = plugin.run_action("list_buckets", {}, DATA)
    assert out["ok"] is False


# ── capabilities ────────────────────────────────────────

def test_capabilities_all_available_when_projects_ok():
    def get_handler(url):
        assert "cloudresourcemanager.googleapis.com/v1/projects" in url
        assert "pageSize=1" in url
        return FakeResponse({"projects": [{"projectId": "demo-proj"}]})

    with fake_http(_router(get_handler)):
        out = plugin.capabilities(DATA)
    assert out["available"] == [
        "list_projects", "list_buckets", "list_instances", "list_service_accounts"]
    assert out["note"]


def test_capabilities_probe_failure_is_fail_open():
    def get_handler(url):
        return FakeResponse({"error": {"code": 403, "status": "PERMISSION_DENIED",
                                       "message": "forbidden"}}, status=403)

    with fake_http(_router(get_handler)):
        try:
            plugin.capabilities(DATA)
        except RuntimeError as exc:
            assert "403" in str(exc)
        else:
            raise AssertionError("探测失败应抛异常交给框架 fail-open")

    def network_fail(url):
        return httpx.ConnectError("boom")

    with fake_http(_router(network_fail)):
        try:
            plugin.capabilities(DATA)
        except RuntimeError as exc:
            assert "网络失败" in str(exc)
        else:
            raise AssertionError("网络失败应抛异常交给框架 fail-open")


def test_capabilities_invalid_token_hides_all():
    failed_token = {"error": "invalid_grant",
                    "error_description": "Invalid grant: account not found"}

    with fake_http(_router(lambda url: FakeResponse({}), token_status=400,
                           token_payload=failed_token)):
        out = plugin.capabilities(DATA)
    assert out["available"] == []
    assert "已失效" in out["note"]


def test_capabilities_bad_fields_hides_all():
    out = plugin.capabilities({"client_email": "", "private_key": ""})
    assert out["available"] == []


# ── 验证不受影响 ────────────────────────────────────────

def test_verify_still_works():
    def get_handler(url):
        if url.endswith("/v1/projects/demo-proj"):
            return FakeResponse({"lifecycleState": "ACTIVE", "projectNumber": "123",
                                 "name": "Demo Project"})
        return FakeResponse({})

    with fake_http(_router(get_handler)):
        result = plugin.verify(DATA)
    assert result.status == "valid"
    assert "服务账号有效" in result.message
    assert result.account_info["project_name"] == "Demo Project"
    assert "private_key" not in result.account_info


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
