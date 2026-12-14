"""DuckDNS 插件：HTTP 状态闸门（FakeClient，不联网）。

审计回归：非 2xx 即使正文是 ``OK`` / 伪 DNS JSON 也不得判成功；verify 不得把 5xx
当作凭证有效。
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "dns" / "duckdns" / "plugin.py"
_spec = importlib.util.spec_from_file_location("duckdns_plugin_status_gate", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

DATA = {"token": "token-123", "domain": "myhome"}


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
    """按 URL 路由：duckdns update 与 Cloudflare DoH。"""

    def __init__(self, update=None, doh=None):
        self.update = update if update is not None else FakeResponse(text="OK\n")
        self.doh = doh if doh is not None else _doh_ok
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, url, params=None, headers=None, **kwargs):
        self.calls.append({"url": url, "params": params or {}})
        if "duckdns.org/update" in url:
            return self.update
        if "dns-query" in url:
            return self.doh(params or {}) if callable(self.doh) else self.doh
        return FakeResponse({"unexpected": True}, status_code=599)


def _doh_ok(params):
    if params.get("type") == "A":
        return FakeResponse({"Status": 0, "Answer": [{"type": 1, "data": "9.9.9.9"}]})
    return FakeResponse({"Status": 0, "Answer": [{"type": 16, "data": '"hello"'}]})


def _patched(client):
    old_client = plugin.make_client
    plugin.make_client = lambda *a, **k: client
    return lambda: setattr(plugin, "make_client", old_client)


def test_update_record_403_with_ok_body_is_not_ok():
    for status_code in (403, 500, 502):
        client = FakeClient(update=FakeResponse(status_code=status_code, text="OK\n"))
        restore = _patched(client)
        try:
            result = plugin.run_action(
                "update_record", {"domain": "myhome", "ip": "1.2.3.4"}, DATA)
        finally:
            restore()
        assert result["ok"] is False, (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result["error"]


def test_update_record_200_ok_still_succeeds():
    client = FakeClient(update=FakeResponse(status_code=200, text="OK\n"))
    restore = _patched(client)
    try:
        result = plugin.run_action(
            "update_record", {"domain": "myhome", "ip": "1.2.3.4"}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert "已更新" in result["output"]


def test_update_record_200_ko_is_rejected():
    client = FakeClient(update=FakeResponse(status_code=200, text="KO\n"))
    restore = _patched(client)
    try:
        result = plugin.run_action("update_record", {"domain": "myhome"}, DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "KO" in result["error"]


def test_clear_txt_non_2xx_with_ok_body_is_not_ok():
    for status_code in (403, 500):
        client = FakeClient(update=FakeResponse(status_code=status_code, text="OK\n"))
        restore = _patched(client)
        try:
            result = plugin.run_action("clear_txt", {"domain": "myhome"}, DATA)
        finally:
            restore()
        assert result["ok"] is False, (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result["error"]


def test_clear_txt_200_ok_still_succeeds():
    client = FakeClient(update=FakeResponse(status_code=200, text="OK\n"))
    restore = _patched(client)
    try:
        result = plugin.run_action("clear_txt", {"domain": "myhome"}, DATA)
    finally:
        restore()
    assert result["ok"] is True


def test_view_records_non_2xx_with_fake_dns_json_is_not_ok():
    fake_dns = {
        "Status": 0,
        "Answer": [
            {"type": 1, "data": "6.6.6.6"},
            {"type": 16, "data": '"fake"'},
        ],
    }
    for status_code in (403, 500):
        client = FakeClient(doh=FakeResponse(fake_dns, status_code=status_code))
        restore = _patched(client)
        try:
            result = plugin.run_action("view_records", {"domain": "myhome"}, DATA)
        finally:
            restore()
        assert result["ok"] is False, (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result["error"]


def test_view_records_200_resolves_rows():
    client = FakeClient(doh=_doh_ok)
    restore = _patched(client)
    try:
        result = plugin.run_action("view_records", {"domain": "myhome"}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    values = {row["type"]: row["value"] for row in result["rows"]}
    assert values["A"] == "9.9.9.9"
    assert values["TXT"] == "hello"


def test_verify_non_2xx_ok_body_is_error_not_valid():
    for status_code in (403, 500):
        client = FakeClient(
            update=FakeResponse(status_code=status_code, text="OK\n"), doh=_doh_ok)
        restore = _patched(client)
        try:
            result = plugin.verify(DATA)
        finally:
            restore()
        assert result.status == "error", (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result.message


def test_verify_200_ko_is_invalid():
    client = FakeClient(update=FakeResponse(status_code=200, text="KO\n"), doh=_doh_ok)
    restore = _patched(client)
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "invalid"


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
