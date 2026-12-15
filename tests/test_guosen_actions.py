"""国信证券插件：Skill 网关只读行情操作（不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "exchange" / "guosen" / "plugin.py"
_spec = importlib.util.spec_from_file_location("guosen_plugin_actions", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

SKILL_DATA = {"kind": "skill_gateway", "api_key": "V2V-test-key", "soft_name": "tx_skills"}


class FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload


def _patched(payload, status_code=200):
    calls = []
    old = plugin._skill_get

    def fake(data, path, extra):
        calls.append({"data": data, "path": path, "extra": extra})
        return FakeResponse(payload, status_code=status_code)

    plugin._skill_get = fake
    return calls, lambda: setattr(plugin, "_skill_get", old)


def test_manifest_version_bumped():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["version"] == "1.1.1"


def test_actions_only_for_skill_gateway():
    actions = plugin.actions(SKILL_DATA)
    assert [a["id"] for a in actions] == ["quote", "market_rank"]
    assert plugin.actions({"kind": "openapi_aksk", "access_key": "ak", "secret_key": "sk"}) == []
    assert plugin.actions({"kind": "skill_gateway"}) == []
    market_rank = actions[1]
    assert market_rank["kind"] == "list"
    assert [c["key"] for c in market_rank["columns"]] == [
        "code", "name", "now", "priceChangePct", "amount",
    ]


def test_quote_success_uses_legacy_gateway_fields():
    payload = {
        "result": {"code": 0, "msg": "请求成功"},
        "object": {
            "name": "贵州茅台", "code": "600519", "now": "1542.00",
            "priceChange": "19.00", "priceChangePct": "1.25",
            "close": "1523.00", "max": "1550.00", "min": "1510.60",
            "vol": "496.85万", "amount": "76.31亿", "hsl": "0.39",
            "lb": "0.98", "date": "20261211", "time": "153002",
        },
    }
    calls, restore = _patched(payload)
    try:
        result = plugin.run_action("quote", {"code": "600519", "set_code": "1"}, SKILL_DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert "贵州茅台（600519）" in result["output"]
    assert "最新价：1542.00" in result["output"]
    assert "1.25%" in result["output"]
    assert calls[0]["path"] == plugin.QUOTE_PATH
    assert calls[0]["extra"] == {"code": "600519", "setCode": "1", "target": "0"}
    assert "V2V-test-key" not in result["output"]


def test_quote_hk_target():
    calls, restore = _patched({"result": {"code": "0"}, "object": {"code": "00700"}})
    try:
        result = plugin.run_action("quote", {"code": "00700", "set_code": "-1"}, SKILL_DATA)
    finally:
        restore()
    assert result["ok"] is True
    assert calls[0]["extra"]["target"] == "3"


def test_quote_rejects_invalid_code_without_request():
    calls, restore = _patched({"result": {"code": 0}})
    try:
        result = plugin.run_action("quote", {"code": "../../etc/passwd"}, SKILL_DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "不合法" in result["error"]
    assert calls == []


def test_market_rank_rows():
    payload = {
        "result": {"code": 0, "msg": "请求成功"},
        "data": [{
            "code": "600519", "name": "贵州茅台", "now": "1542.00",
            "priceChangePct": "1.25", "amount": "76.31亿",
        }],
    }
    calls, restore = _patched(payload)
    try:
        result = plugin.run_action(
            "market_rank", {"set_domain": "6", "sort_type": "2", "want_num": 999},
            SKILL_DATA,
        )
    finally:
        restore()
    assert result["ok"] is True
    assert result["rows"] == [{
        "code": "600519", "name": "贵州茅台", "now": "1542.00",
        "priceChangePct": "1.25", "amount": "76.31亿",
    }]
    assert calls[0]["extra"] == {
        "setDomain": "6", "wantNum": "80", "sortType": "2", "target": "0",
    }


def test_bad_key_error_branch():
    payload = {"result": {"code": 197001, "msg": "APIKEY error"}}
    _calls, restore = _patched(payload)
    try:
        result = plugin.run_action("quote", {"code": "600519"}, SKILL_DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "无效" in result["error"]
    assert "V2V-test-key" not in result["error"]


def test_unknown_action_and_openapi_rejected():
    assert plugin.run_action("nope", {}, SKILL_DATA) == {"ok": False, "error": "未知操作"}
    result = plugin.run_action(
        "quote", {"code": "600519"},
        {"kind": "openapi_aksk", "access_key": "ak", "secret_key": "sk"},
    )
    assert result["ok"] is False
    assert "Skill 网关" in result["error"]


def test_quote_bad_param_error_branch():
    """65556：softName 未注册应给出明确提示，且不回显 Key。"""
    payload = {"result": {"code": 65556, "msg": "softName not registered"}}
    _calls, restore = _patched(payload)
    try:
        result = plugin.run_action("quote", {"code": "600519"}, SKILL_DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "softName" in result["error"]
    assert "V2V-test-key" not in result["error"]


def test_quote_no_route_error_branch():
    """197009：网关无对应路由。"""
    payload = {"result": {"code": "197009", "msg": "route not found"}}
    _calls, restore = _patched(payload)
    try:
        result = plugin.run_action("quote", {"code": "600519"}, SKILL_DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "路由" in result["error"]


def test_market_rank_http_401_error_branch():
    """HTTP 401 + 非 0 业务码：按 Key 被拒绝处理。"""
    _calls, restore = _patched({"result": {"code": 1, "msg": ""}}, status_code=401)
    try:
        result = plugin.run_action("market_rank", {}, SKILL_DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "被拒绝" in result["error"]
    assert "HTTP 401" in result["error"]


def test_http_401_with_business_code_zero_is_rejected():
    """HTTP 401 但正文 result.code==0：仍须按 Key 被拒绝处理，不能当成功。"""
    payload = {"result": {"code": 0, "msg": "请求成功"}, "object": {"code": "600519"}}
    _calls, restore = _patched(payload, status_code=401)
    try:
        result = plugin.run_action("quote", {"code": "600519"}, SKILL_DATA)
    finally:
        restore()
    assert result["ok"] is False
    assert "被拒绝" in result["error"]
    assert "HTTP 401" in result["error"]


def _assert_non_2xx_with_code_zero(status_code, hint):
    """非 2xx + 正文 code==0：两个操作都不得 ok=True，且错误文案带状态码提示。"""
    payload = {
        "result": {"code": 0, "msg": "请求成功"},
        "object": {"code": "600519", "name": "贵州茅台"},
        "data": [{"code": "600519"}],
    }
    for action_id, params in (
        ("quote", {"code": "600519"}),
        ("market_rank", {}),
    ):
        _calls, restore = _patched(payload, status_code=status_code)
        try:
            result = plugin.run_action(action_id, params, SKILL_DATA)
        finally:
            restore()
        assert result["ok"] is False, (action_id, status_code)
        assert str(status_code) in result["error"], (action_id, status_code)
        assert hint in result["error"], (action_id, status_code)


def test_http_404_with_business_code_zero_is_error():
    _assert_non_2xx_with_code_zero(404, "不存在")


def test_http_429_with_business_code_zero_is_error():
    _assert_non_2xx_with_code_zero(429, "限流")


def test_http_500_with_business_code_zero_is_error():
    _assert_non_2xx_with_code_zero(500, "服务端错误")


def test_market_rank_empty_data_error_branch():
    """成功码但 data 不是数组：应报「未返回排名数据」而不是崩掉。"""
    _calls, restore = _patched({"result": {"code": 0}, "data": None})
    try:
        result = plugin.run_action("market_rank", {}, SKILL_DATA)
    finally:
        restore()
    assert result == {"ok": False, "error": "接口未返回排名数据"}


def test_market_rank_network_error_is_wrapped():
    """网络异常不能穿透 run_action，且不得把异常详情/密钥带进错误文案。"""
    old = plugin._skill_get

    def boom(data, path, extra):
        raise plugin.httpx.ConnectError("connection refused: secret")

    plugin._skill_get = boom
    try:
        result = plugin.run_action("market_rank", {}, SKILL_DATA)
    finally:
        plugin._skill_get = old
    assert result == {"ok": False, "error": "执行异常：ConnectError"}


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
