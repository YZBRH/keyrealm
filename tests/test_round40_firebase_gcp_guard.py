"""Round 40：Firebase / GCP 的 200 非 JSON 与 project_id 路径注入回归测试。

覆盖：
1. Firebase ``list_apps`` 对 200 HTML / 非 JSON → ``ok:false``，不再当成「无应用」；
2. 200 合法 JSON 空对象 → ``ok:true`` 空表；
3. 非法 project_id（``?`` / ``/`` / ``#``）在两个插件均本地拒绝，零资源请求；
4. 合法 project_id（含 GCP 域限定 ID）行为不变。

全部使用 FakeClient，不联网。
运行：.venv/bin/python tests/test_round40_firebase_gcp_guard.py
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "cloud"))

import google_sa  # noqa: E402


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


firebase = _load("firebase_plugin_r40_test", "plugins/cloud/firebase/plugin.py")
gcp = _load("gcp_plugin_r40_test", "plugins/cloud/gcp/plugin.py")

BAD_PROJECTS = ("p?x=1", "a/../../other", "p#frag")
GOOD_PROJECTS = ("demo-proj", "demo-123456", "example.com:my-project")


class FakeResponse:
    def __init__(self, payload=None, status=200, json_error=False,
                 content_type="application/json"):
        self._payload = payload if payload is not None else {}
        self.status_code = status
        self._json_error = json_error
        self.headers = {"content-type": content_type}
        self.text = "<html>portal login</html>" if json_error else json.dumps(
            self._payload, ensure_ascii=False)

    def json(self):
        if self._json_error:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


class FakeClient:
    def __init__(self, router):
        self.router = router
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, headers=None, **kwargs):
        self.calls.append(("GET", url))
        return self._respond("GET", url)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url))
        return self._respond("POST", url)

    def _respond(self, method, url):
        result = self.router(method, url)
        if isinstance(result, BaseException):
            raise result
        return result


def _fake_http(router):
    """替换 google_sa.make_client，返回收集到的客户端列表。"""
    clients = []

    def factory():
        client = FakeClient(router)
        clients.append(client)
        return client

    old = google_sa.make_client
    google_sa.make_client = factory
    return clients, lambda: setattr(google_sa, "make_client", old)


def _get_urls(clients):
    return [url for client in clients for method, url in client.calls if method == "GET"]


# ── 200 非 JSON / 空对象 ─────────────────────────────────

def test_firebase_list_apps_200_html_is_error():
    clients, restore = _fake_http(lambda method, url: FakeResponse(json_error=True))
    try:
        out = firebase._run_list_apps({"project_id": "demo-proj"}, "tok")
    finally:
        restore()

    assert out["ok"] is False
    assert "非 JSON" in out["error"] and "WAF" in out["error"]
    # 第一条路由就发现是拦截页，不应继续打完三条
    assert len(_get_urls(clients)) == 1


def test_firebase_list_apps_html_content_type_with_dict_body_is_error():
    """HTML 门户页即使被客户端吞成 {}，也不能当成「无应用」成功。"""
    clients, restore = _fake_http(
        lambda method, url: FakeResponse({}, content_type="text/html; charset=utf-8"))
    try:
        out = firebase._run_list_apps({"project_id": "demo-proj"}, "tok")
    finally:
        restore()

    assert out["ok"] is False
    assert "非 JSON" in out["error"]
    assert len(_get_urls(clients)) == 1


def test_firebase_list_apps_200_empty_json_is_empty_success():
    clients, restore = _fake_http(lambda method, url: FakeResponse({}))
    try:
        out = firebase._run_list_apps({"project_id": "demo-proj"}, "tok")
    finally:
        restore()

    assert out["ok"] is True
    assert out["rows"] == [] and out["total"] == 0
    assert len(_get_urls(clients)) == 3


def test_get_json_strict_marks_non_json():
    clients, restore = _fake_http(lambda method, url: FakeResponse(json_error=True))
    try:
        status, payload, is_json = google_sa.get_json_strict("https://x", "tok")
    finally:
        restore()
    assert (status, payload, is_json) == (200, {}, False)

    clients, restore = _fake_http(lambda method, url: FakeResponse({}))
    try:
        status, payload, is_json = google_sa.get_json_strict("https://x", "tok")
    finally:
        restore()
    assert (status, payload, is_json) == (200, {}, True)


# ── project_id 白名单 ────────────────────────────────────

def test_project_id_whitelist():
    for good in GOOD_PROJECTS:
        assert google_sa.is_valid_project_id(good), good
    for bad in BAD_PROJECTS + ("..", "../x", "a..b", ""):
        assert not google_sa.is_valid_project_id(bad), bad


def test_firebase_rejects_bad_project_without_request():
    calls = []

    def fake_strict(url, token):
        calls.append(url)
        return 200, {"apps": []}, True

    old = firebase.get_json_strict
    firebase.get_json_strict = fake_strict
    try:
        for project in BAD_PROJECTS:
            out = firebase._run_list_apps({"project_id": project}, "tok")
            assert out["ok"] is False and "格式不合法" in out["error"]
    finally:
        firebase.get_json_strict = old
    assert calls == []


def test_firebase_probe_and_capabilities_reject_bad_project_without_request():
    get_calls = []

    def fake_get(url, token):
        get_calls.append(url)
        return 200, {}

    old_get = firebase.get_json
    old_token = firebase.token_for
    old_norm = firebase.normalize_sa
    firebase.get_json = fake_get
    firebase.token_for = lambda sa: (200, {"access_token": "tok"}, "")
    firebase.normalize_sa = lambda data: dict(data)
    try:
        for project in BAD_PROJECTS:
            _extra, suffix = firebase._probe_project({"project_id": project}, "tok")
            assert "格式不合法" in suffix
            caps = firebase.capabilities({"client_email": "a@b", "private_key": "x",
                                          "project_id": project})
            assert caps["available"] == ["details"]
    finally:
        firebase.get_json = old_get
        firebase.token_for = old_token
        firebase.normalize_sa = old_norm
    assert get_calls == []


def test_gcp_rejects_bad_project_without_request():
    calls = []

    def fake_get(url, token):
        calls.append(url)
        return 200, {}

    old = gcp.get_json
    gcp.get_json = fake_get
    try:
        for project in BAD_PROJECTS:
            _info, suffix = gcp._probe_project({"project_id": project}, "tok")
            assert "格式不合法" in suffix
    finally:
        gcp.get_json = old
    assert calls == []

    # 操作参数层同样在联网前拒绝
    for project in BAD_PROJECTS:
        try:
            gcp._project_param({"project": project}, {})
        except gcp._UserError as exc:
            assert "格式不合法" in str(exc)
        else:
            raise AssertionError(f"应拒绝非法项目 ID: {project}")


# ── 合法 project_id 行为不变 ─────────────────────────────

def test_firebase_legal_project_still_requests():
    urls = []

    def fake_strict(url, token):
        urls.append(url)
        return 200, {"apps": []}, True

    old = firebase.get_json_strict
    firebase.get_json_strict = fake_strict
    try:
        out = firebase._run_list_apps({"project_id": "demo-proj"}, "tok")
    finally:
        firebase.get_json_strict = old
    assert out["ok"] is True
    assert len(urls) == 3
    assert all("/projects/demo-proj/" in url for url in urls)


def test_firebase_legal_project_probe_and_capabilities():
    calls = []

    def fake_get(url, token):
        calls.append(url)
        return 200, {"state": "ACTIVE", "resources": {}}

    old_get = firebase.get_json
    old_token = firebase.token_for
    old_norm = firebase.normalize_sa
    firebase.get_json = fake_get
    firebase.token_for = lambda sa: (200, {"access_token": "tok"}, "")
    firebase.normalize_sa = lambda data: dict(data)
    try:
        info, suffix = firebase._probe_project({"project_id": "demo-proj"}, "tok")
        caps = firebase.capabilities({"client_email": "a@b", "private_key": "x",
                                      "project_id": "demo-proj"})
    finally:
        firebase.get_json = old_get
        firebase.token_for = old_token
        firebase.normalize_sa = old_norm

    assert info["firebase_state"] == "ACTIVE"
    assert "demo-proj" in suffix
    assert caps["available"] == ["details", "list_apps"]
    expected = "https://firebase.googleapis.com/v1beta1/projects/demo-proj"
    assert calls == [expected, expected]


def test_gcp_legal_project_still_requests():
    urls = []

    def fake_get(url, token):
        urls.append(url)
        return 200, {"lifecycleState": "ACTIVE", "projectNumber": "123",
                     "name": "Demo"}

    old = gcp.get_json
    gcp.get_json = fake_get
    try:
        info, suffix = gcp._probe_project({"project_id": "example.com:my-project"}, "tok")
    finally:
        gcp.get_json = old
    assert urls == [
        "https://cloudresourcemanager.googleapis.com/v1/projects/example.com:my-project"]
    assert info["project_number"] == "123"
    assert "example.com:my-project" in suffix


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
