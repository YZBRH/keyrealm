"""百度网盘插件：HTTP 状态闸门（FakeClient，不联网）。

审计回归：上游业务错误用 HTTP 200 + errno 表达，但非 2xx 即使正文伪造
``{"errno": 0, ...}`` 也必须按请求失败处理；verify 不得因 errno 0 判 valid。
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "netdisk" / "baidu" / "plugin.py"
_spec = importlib.util.spec_from_file_location("baidu_netdisk_plugin_status_gate", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

DATA = {"access_token": "121.fake-token"}

UINFO_OK = {
    "errno": 0,
    "baidu_name": "bob",
    "netdisk_name": "BobDisk",
    "uk": 12345,
    "vip_type": 0,
    "avatar_url": "",
}
QUOTA_OK = {"errno": 0, "total": 100, "used": 10, "free": 90}


class FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeClient:
    """按 URL 片段路由到预置响应。"""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, url, params=None, **kwargs):
        self.calls.append({"url": url, "params": params or {}})
        for fragment, response in self.routes:
            if fragment in url:
                return response(params or {}) if callable(response) else response
        return FakeResponse({"errno": -1}, status_code=599)


def _patched(routes):
    old_client = plugin.make_client
    client = FakeClient(routes)
    plugin.make_client = lambda *a, **k: client
    return client, lambda: setattr(plugin, "make_client", old_client)


def test_uinfo_non_2xx_errno0_is_not_ok():
    for status_code in (403, 500):
        _client, restore = _patched([
            ("/rest/2.0/xpan/nas", FakeResponse(UINFO_OK, status_code=status_code)),
            ("/api/quota", FakeResponse(QUOTA_OK)),
        ])
        try:
            result = plugin.run_action("uinfo", {}, DATA)
        finally:
            restore()
        assert result["ok"] is False, (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result["error"]


def test_list_files_non_2xx_errno0_is_not_ok():
    fake = {"errno": 0, "list": [{"server_filename": "a.txt", "isdir": 0}]}
    for status_code in (403, 500):
        _client, restore = _patched([
            ("/rest/2.0/xpan/file", FakeResponse(fake, status_code=status_code)),
        ])
        try:
            result = plugin.run_action("list_files", {"dir": "/"}, DATA)
        finally:
            restore()
        assert result["ok"] is False, (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result["error"]


def test_search_non_2xx_errno0_is_not_ok():
    fake = {"errno": 0, "list": [{"server_filename": "hit.txt", "isdir": 0}]}
    for status_code in (403, 500):
        _client, restore = _patched([
            ("/rest/2.0/xpan/file", FakeResponse(fake, status_code=status_code)),
        ])
        try:
            result = plugin.run_action("search", {"key": "hit"}, DATA)
        finally:
            restore()
        assert result["ok"] is False, (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result["error"]


def test_file_meta_non_2xx_errno0_is_not_ok():
    fake = {"errno": 0, "list": [{"filename": "a.txt", "fs_id": 1, "isdir": 0}]}
    for status_code in (403, 500):
        _client, restore = _patched([
            ("/rest/2.0/xpan/multimedia", FakeResponse(fake, status_code=status_code)),
        ])
        try:
            result = plugin.run_action("file_meta", {"fsids": "1"}, DATA)
        finally:
            restore()
        assert result["ok"] is False, (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result["error"]


def test_verify_non_2xx_errno0_is_error_not_valid():
    for status_code in (403, 500):
        _client, restore = _patched([
            ("/rest/2.0/xpan/nas", FakeResponse(UINFO_OK, status_code=status_code)),
        ])
        try:
            result = plugin.verify(DATA)
        finally:
            restore()
        assert result.status == "error", (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result.message


def test_uinfo_200_errno0_still_ok():
    _client, restore = _patched([
        ("/rest/2.0/xpan/nas", FakeResponse(UINFO_OK)),
        ("/api/quota", FakeResponse(QUOTA_OK)),
    ])
    try:
        result = plugin.run_action("uinfo", {}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    values = {row["item"]: row["value"] for row in result["rows"]}
    assert values["百度账号"] == "bob"


def test_verify_200_errno0_still_valid():
    _client, restore = _patched([
        ("/rest/2.0/xpan/nas", FakeResponse(UINFO_OK)),
    ])
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "valid"
    assert result.account_info["账号"] == "bob"


def test_verify_200_known_auth_errno_is_invalid():
    bad = {"errno": 110, "errmsg": "access token invalid"}
    _client, restore = _patched([
        ("/rest/2.0/xpan/nas", FakeResponse(bad)),
    ])
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "invalid"
    assert "access token invalid" in result.message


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
