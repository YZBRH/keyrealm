"""OKX 插件：清单与新增只读操作（持仓 / 未成交订单 / 账户配置），不联网。"""
import base64
import hashlib
import hmac
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "exchange" / "okx" / "plugin.py"
_spec = importlib.util.spec_from_file_location("okx_plugin_actions", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

DATA = {"api_key": "key-123456", "secret_key": "secret-abcdef", "passphrase": "pass-xyz"}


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
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, url, headers=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}})
        return self.response


def _patched_client(response):
    old = plugin.make_client
    client = FakeClient(response)
    plugin.make_client = lambda *a, **k: client
    return client, lambda: setattr(plugin, "make_client", old)


def test_manifest_identity_and_version():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["name"] == "OKX"
    assert manifest["credential_type"] == "exchange_okx"
    assert manifest["version"] == "1.1.0"


def test_actions_declared_and_shaped():
    actions = plugin.actions(DATA)
    assert [a["id"] for a in actions] == [
        "balance", "positions", "pending_orders", "account_config",
    ]
    for action in actions:
        assert action["kind"] in ("form", "list")
        assert isinstance(action["fields"], list)
        if action["kind"] == "list":
            assert action["columns"]
            for column in action["columns"]:
                assert column["key"] and column["label"]
    assert plugin.actions({}) == []


def test_auth_headers_sign_path():
    headers = plugin._auth_headers(
        "key", "secret", "pass", "GET", "/api/v5/account/positions",
    )
    assert headers["OK-ACCESS-KEY"] == "key"
    assert headers["OK-ACCESS-PASSPHRASE"] == "pass"
    prehash = headers["OK-ACCESS-TIMESTAMP"] + "GET" + "/api/v5/account/positions"
    expected = base64.b64encode(
        hmac.new(b"secret", prehash.encode(), hashlib.sha256).digest()
    ).decode()
    assert headers["OK-ACCESS-SIGN"] == expected


def test_positions_rows():
    payload = {"code": "0", "data": [{
        "instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "2",
        "avgPx": "50000", "upl": "12.5",
    }]}
    client, restore = _patched_client(FakeResponse(payload))
    try:
        result = plugin.run_action("positions", {}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert result["rows"] == [{
        "instId": "BTC-USDT-SWAP", "posSide": "long", "pos": "2",
        "avgPx": "50000", "upl": "12.5",
    }]
    assert client.calls[0]["url"].endswith("/api/v5/account/positions")


def test_pending_orders_rows():
    payload = {"code": "0", "data": [{
        "ordId": "123", "instId": "BTC-USDT", "side": "buy",
        "px": "49000", "sz": "0.1", "state": "live",
    }]}
    _client, restore = _patched_client(FakeResponse(payload))
    try:
        result = plugin.run_action("pending_orders", {}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert result["rows"][0] == {
        "ordId": "123", "instId": "BTC-USDT", "side": "buy",
        "px": "49000", "sz": "0.1", "state": "live",
    }


def test_account_config_text():
    payload = {"code": "0", "data": [{
        "acctLv": "2", "posMode": "long_short_mode", "uid": "44705892343619584",
    }]}
    _client, restore = _patched_client(FakeResponse(payload))
    try:
        result = plugin.run_action("account_config", {}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert "acctLv：2" in result["output"]
    assert "posMode：long_short_mode" in result["output"]
    assert "44705892343619584" in result["output"]


def test_upstream_error_is_reported_without_secret():
    payload = {"code": "50111", "msg": "Invalid Sign"}
    _client, restore = _patched_client(FakeResponse(payload, status_code=401))
    try:
        result = plugin.run_action("positions", {}, DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "50111" in result["error"]
    assert "Invalid Sign" in result["error"]
    assert "secret-abcdef" not in result["error"]
    assert "www.okx.com" not in result["error"]


def test_unknown_action_and_missing_credentials():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    result = plugin.run_action("positions", {}, {})
    assert result["ok"] is False
    assert "缺少" in result["error"]


def test_non_json_response():
    _client, restore = _patched_client(FakeResponse(ValueError("bad"), status_code=502))
    try:
        result = plugin.run_action("positions", {}, DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "非 JSON" in result["error"]


def test_verify_non_2xx_with_code_zero_is_never_valid():
    """非 2xx 绝不判 valid，即使响应体里 code 恰好是 "0"。"""
    for status in (401, 403, 404, 429, 500):
        payload = {"code": "0", "data": [{"totalEq": "100"}]}
        _client, restore = _patched_client(FakeResponse(payload, status_code=status))
        try:
            result = plugin.verify(DATA)
        finally:
            restore()
        assert result.status != "valid", status
        assert result.status in ("error", "invalid"), (status, result.status)


def test_verify_2xx_code_zero_is_valid():
    payload = {"code": "0", "data": [{"totalEq": "100", "uTime": "1700000000000"}]}
    _client, restore = _patched_client(FakeResponse(payload, status_code=200))
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "valid"
    assert result.account_info["totalEq"] == "100"


def test_verify_401_ip_whitelist_is_error_not_invalid():
    """IP 白名单 50110 文案含 api key，但这是权限问题，不能判 invalid（假红）。"""
    payload = {"code": "50110",
               "msg": "Your IP 203.0.113.9 is not included in your API key's IP whitelist."}
    _client, restore = _patched_client(FakeResponse(payload, status_code=401))
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "error", result


def test_verify_403_permission_is_error_not_invalid():
    payload = {"code": "50107",
               "msg": "This API key does not have permission to access this endpoint"}
    _client, restore = _patched_client(FakeResponse(payload, status_code=403))
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "error", result


def test_verify_401_invalid_api_key_is_invalid():
    payload = {"code": "50111", "msg": "Invalid API Key"}
    _client, restore = _patched_client(FakeResponse(payload, status_code=401))
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "invalid", result


def test_action_non_2xx_with_code_zero_is_error():
    """操作同样必须 HTTP 2xx；非 2xx + code 0 不得返回 ok=True。"""
    _client, restore = _patched_client(FakeResponse(
        {"code": "0", "data": [{"instId": "BTC-USDT"}]}, status_code=500))
    try:
        result = plugin.run_action("positions", {}, DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "500" in result["error"]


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
