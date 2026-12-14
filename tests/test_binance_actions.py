"""Binance 插件：现货余额与未成交订单只读操作（FakeClient，不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "exchange" / "binance" / "plugin.py"
_spec = importlib.util.spec_from_file_location("binance_plugin_actions", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

DATA = {"api_key": "api-key-123", "secret_key": "secret-key-456"}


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
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, url, headers=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}})
        for fragment, response in self.responses:
            if fragment in url:
                return response
        return FakeResponse({"code": -1, "msg": "unexpected"}, status_code=500)


def _patched(responses):
    old_client = plugin.make_client
    old_time = plugin._binance_server_time
    client = FakeClient(responses)
    plugin.make_client = lambda *a, **k: client
    plugin._binance_server_time = lambda: 1700000000000
    return client, lambda: (
        setattr(plugin, "make_client", old_client),
        setattr(plugin, "_binance_server_time", old_time),
    )


ACCOUNT = {
    "accountType": "SPOT",
    "canTrade": True,
    "canWithdraw": False,
    "canDeposit": True,
    "balances": [
        {"asset": "BTC", "free": "0.001", "locked": "0"},
        {"asset": "ETH", "free": "0", "locked": "0.00000000"},
        {"asset": "USDT", "free": "0", "locked": "12.5"},
    ],
}


def test_manifest_identity_and_version():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["name"] == "Binance"
    assert manifest["credential_type"] == "exchange_binance"
    assert manifest["version"] == "1.1.0"


def test_actions_declared_and_shaped():
    actions = plugin.actions(DATA)
    assert [a["id"] for a in actions] == [
        "account", "spot_balance", "open_orders", "server_time",
    ]
    for action in actions:
        assert action["kind"] in ("form", "list")
        assert isinstance(action["fields"], list)
        if action["kind"] == "list":
            assert [c["key"] for c in action["columns"]] == [
                "symbol", "orderId", "side", "price", "origQty", "status",
            ]
    assert plugin.actions({}) == []


def test_spot_balance_only_nonzero_assets():
    client, restore = _patched([("/api/v3/account", FakeResponse(ACCOUNT))])
    try:
        result = plugin.run_action("spot_balance", {}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert "BTC" in result["output"]
    assert "USDT" in result["output"]
    assert "ETH" not in result["output"]
    url = client.calls[0]["url"]
    assert "omitZeroBalances=true" in url
    assert "signature=" in url


def test_account_actions_200_empty_or_error_envelope_is_not_ok():
    for payload in ({}, {"errors": [{"message": "Invalid API-key"}]}, {"message": "proxy"}):
        for action in ("account", "spot_balance"):
            _client, restore = _patched([("/api/v3/account", FakeResponse(payload))])
            try:
                result = plugin.run_action(action, {}, DATA)
            finally:
                restore()
            assert result["ok"] is False, (action, payload, result)


def test_existing_account_action_still_works():
    _client, restore = _patched([("/api/v3/account", FakeResponse(ACCOUNT))])
    try:
        result = plugin.run_action("account", {}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert "accountType：SPOT" in result["output"]


def test_open_orders_rows_with_symbol():
    orders = [{
        "symbol": "BTCUSDT", "orderId": 42, "side": "BUY",
        "price": "49000.00", "origQty": "0.010", "status": "NEW",
    }]
    client, restore = _patched([("/api/v3/openOrders", FakeResponse(orders))])
    try:
        result = plugin.run_action("open_orders", {"symbol": "btcusdt"}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert result["rows"] == [{
        "symbol": "BTCUSDT", "orderId": "42", "side": "BUY",
        "price": "49000.00", "origQty": "0.010", "status": "NEW",
    }]
    url = client.calls[0]["url"]
    assert "symbol=BTCUSDT" in url
    assert url.index("symbol=") < url.index("timestamp=")


def test_open_orders_without_symbol_queries_all():
    client, restore = _patched([("/api/v3/openOrders", FakeResponse([]))])
    try:
        result = plugin.run_action("open_orders", {}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert result["rows"] == []
    assert "symbol=" not in client.calls[0]["url"]


def test_open_orders_error_branch():
    error = {"code": -1121, "msg": "Invalid symbol."}
    _client, restore = _patched([("/api/v3/openOrders", FakeResponse(error, status_code=400))])
    try:
        result = plugin.run_action("open_orders", {"symbol": "NOPE"}, DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "code -1121" in result["error"]
    assert "Invalid symbol." in result["error"]
    assert "secret-key-456" not in result["error"]


def test_unknown_action_and_missing_credentials():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    result = plugin.run_action("spot_balance", {}, {})
    assert result["ok"] is False
    assert "缺少" in result["error"]


def test_signed_query_signature_matches_exact_query_string():
    import hashlib
    import hmac

    old_time = plugin._binance_server_time
    plugin._binance_server_time = lambda: 1700000000000
    try:
        signed = plugin._signed_query("secret-key-456", {"symbol": "BTCUSDT"})
    finally:
        plugin._binance_server_time = old_time
    query, signature = signed.rsplit("&signature=", 1)
    expected = hmac.new(
        b"secret-key-456", query.encode(), hashlib.sha256,
    ).hexdigest()
    assert signature == expected
    assert query.startswith("symbol=BTCUSDT&timestamp=")


def test_verify_requires_expected_json_shape():
    """200 但 HTML / 空对象都不是有效凭据。"""
    for payload in ("<html>not json", {}):
        _client, restore = _patched([("/api/v3/account", FakeResponse(payload))])
        try:
            result = plugin.verify(DATA)
        finally:
            restore()
        assert result.status == "error", (payload, result)


def test_verify_business_codes_are_restricted():
    """-2015/-1022/-1102 可能是 IP 未白名单或权限不足，不能直接判无效。"""
    for status_code in (200, 401):
        for code in (-2015, -1022, -1102):
            payload = {"code": code, "msg": f"denied-{code}"}
            _client, restore = _patched([
                ("/api/v3/account", FakeResponse(payload, status_code=status_code))])
            try:
                result = plugin.verify(DATA)
            finally:
                restore()
            assert result.status == "restricted", (status_code, code, result)
            assert "密钥被拒绝" in result.message
            assert "IP 未白名单" in result.message
            assert f"code {code}" in result.message
            assert f"denied-{code}" in result.message


def test_verify_401_with_other_business_code_is_error():
    """401 带非 -2015/-1022/-1102 业务码时按业务码判 error，不能提前判 invalid。"""
    for code in (-1003, 500):
        payload = {"code": code, "msg": f"server-side-{code}"}
        _client, restore = _patched([
            ("/api/v3/account", FakeResponse(payload, status_code=401))])
        try:
            result = plugin.verify(DATA)
        finally:
            restore()
        assert result.status == "error", (code, result)
        assert f"code {code}" in result.message
        assert f"server-side-{code}" in result.message


def test_verify_http_401_without_code_is_invalid_but_403_is_error():
    """401 空体/非 JSON 是明确的未认证；裸 403 可能是 WAF/代理拦截，不能判无效。"""
    for payload, text in ((None, ""), ({}, ""), ("", ""),
                          (Exception("not json"), "<html>401 Unauthorized</html>")):
        _client, restore = _patched([
            ("/api/v3/account", FakeResponse(payload, status_code=401, text=text))])
        try:
            result = plugin.verify(DATA)
        finally:
            restore()
        assert result.status == "invalid", (payload, result)
        assert "HTTP 401" in result.message

    for payload, text in ((None, ""), ({}, ""),
                          (Exception("not json"), "<html>403 Forbidden</html>")):
        _client, restore = _patched([
            ("/api/v3/account", FakeResponse(payload, status_code=403, text=text))])
        try:
            result = plugin.verify(DATA)
        finally:
            restore()
        assert result.status == "error", (payload, result)
        assert "403" in result.message
        assert "无法确认" in result.message


def test_verify_200_dict_is_valid_list_or_error_body_is_not():
    _client, restore = _patched([("/api/v3/account", FakeResponse(ACCOUNT))])
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "valid"
    assert result.account_info["accountType"] == "SPOT"

    # /api/v3/account 成功响应恒为带账户字段的对象；数组/errors/message 都不是预期形状。
    for payload in (
        [{"asset": "BTC"}],
        {"errors": [{"message": "Invalid API-key"}]},
        {"message": "proxy says no"},
    ):
        _client, restore = _patched([("/api/v3/account", FakeResponse(payload))])
        try:
            result = plugin.verify(DATA)
        finally:
            restore()
        assert result.status != "valid", payload
        assert result.status == "error", (payload, result.status)


def test_verify_non_2xx_is_never_valid():
    _client, restore = _patched([("/api/v3/account", FakeResponse(ACCOUNT, status_code=500))])
    try:
        result = plugin.verify(DATA)
    finally:
        restore()
    assert result.status == "error"


def test_server_time_non_2xx_fake_body_is_not_ok():
    """403/500 + {"serverTime": ...} 不得判成功。"""
    fake = {"serverTime": 1700000000000}
    for status_code in (403, 500):
        _client, restore = _patched([
            ("/api/v3/time", FakeResponse(fake, status_code=status_code))])
        try:
            result = plugin.run_action("server_time", {}, DATA)
        finally:
            restore()
        assert result["ok"] is False, (status_code, result)
        assert f"请求失败（HTTP {status_code}）" in result["error"]


def test_server_time_200_still_ok():
    _client, restore = _patched([
        ("/api/v3/time", FakeResponse({"serverTime": 1700000000000}))])
    try:
        result = plugin.run_action("server_time", {}, DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert "serverTime" in result["output"]


def test_binance_server_time_helper_ignores_non_2xx():
    """签名用服务器时间也不得采信非 2xx 正文，否则回退本机时间。"""
    old_client = plugin.make_client
    client = FakeClient([
        ("/api/v3/time", FakeResponse({"serverTime": 1700000000000}, status_code=500))])
    plugin.make_client = lambda *a, **k: client
    try:
        assert plugin._binance_server_time() is None
    finally:
        plugin.make_client = old_client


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
