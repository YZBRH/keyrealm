"""微信小程序插件操作：HTTP 状态闸门 + 成功形状回归。

全部走 FakeClient，不联网、不取真实 token。
"""
import contextlib
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "wechat_miniprogram_actions_test",
    ROOT / "plugins" / "im" / "wechat_miniprogram" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {"appid": "wx123", "secret": "appsecret-value"}


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    """按端点返回固定响应：stable_token / getaccountbasicinfo / quota/get。"""

    def __init__(self, token_payload=None, token_status=200,
                 action_payload=None, action_status=200):
        self.token_payload = token_payload if token_payload is not None else {
            "access_token": "tok", "expires_in": 7200}
        self.token_status = token_status
        self.action_payload = action_payload if action_payload is not None else {}
        self.action_status = action_status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, params=None, **kwargs):
        if url.endswith("/cgi-bin/stable_token"):
            return FakeResponse(self.token_payload, self.token_status)
        return FakeResponse(self.action_payload, self.action_status)

    def get(self, url, params=None, **kwargs):
        return FakeResponse(self.action_payload, self.action_status)


@contextlib.contextmanager
def client(fake):
    original = plugin.make_client
    plugin.make_client = lambda *a, **k: fake
    try:
        yield fake
    finally:
        plugin.make_client = original


def test_token_action_success():
    fake = FakeClient()
    with client(fake):
        result = plugin.run_action("token", {}, DATA)
    assert result["ok"] is True, result
    token_row = next(r for r in result["rows"] if r["item"] == "调用凭据")
    assert "tok" not in token_row["value"]  # 掩码展示


def test_basicinfo_500_success_shape_is_not_ok():
    """HTTP 500 + 基础信息成功形状不能 ok:true。"""
    fake = FakeClient(action_payload={
        "nickname": "迷你程序", "headimgurl": "https://x/a.png"}, action_status=500)
    with client(fake):
        result = plugin.run_action("basicinfo", {}, DATA)
    assert result["ok"] is False, result
    assert "HTTP 500" in result["error"], result


def test_quota_500_success_shape_is_not_ok():
    """HTTP 500 + quota 成功形状不能 ok:true。"""
    fake = FakeClient(action_payload={
        "quota": {"daily_limit": 10, "used": 1, "remain": 9}}, action_status=500)
    with client(fake):
        result = plugin.run_action("quota", {"cgi_path": "/cgi-bin/x"}, DATA)
    assert result["ok"] is False, result
    assert "HTTP 500" in result["error"], result


def test_quota_empty_object_2xx_is_not_ok():
    """HTTP 200 + 空 JSON（WAF/门户拦截的典型形态）不能 ok:true。"""
    fake = FakeClient(action_payload={})
    with client(fake):
        result = plugin.run_action("quota", {"cgi_path": "/cgi-bin/x"}, DATA)
    assert result["ok"] is False, result
    assert "预期的配额数据" in result["error"], result


def test_quota_success_shape_is_ok():
    """HTTP 200 + 正常 quota 结构按真实契约成功。"""
    fake = FakeClient(action_payload={
        "errcode": 0, "errmsg": "ok",
        "quota": {"daily_limit": 10, "used": 3, "remain": 7}})
    with client(fake):
        result = plugin.run_action("quota", {"cgi_path": "/cgi-bin/x"}, DATA)
    assert result["ok"] is True, result
    values = {r["item"]: r["value"] for r in result["rows"]}
    assert values["日调用上限"] == "10", values
    assert values["今日已用"] == "3", values
    assert values["今日剩余"] == "7", values


def test_token_500_success_shape_is_not_ok():
    """取 token 步骤 HTTP 500 + access_token 也不能当成功。"""
    fake = FakeClient(
        token_payload={"access_token": "tok-500", "expires_in": 7200},
        token_status=500)
    with client(fake):
        result = plugin.run_action("token", {}, DATA)
    assert result["ok"] is False, result
    assert "500" in result["error"], result


def test_quota_malformed_2xx_shapes_are_not_ok():
    """HTTP 200 但 quota 为 null / 字符串 / 空对象 / 非数值时不能 ok:true。"""
    for payload in (
        {"quota": None},
        {"quota": "x"},
        {"quota": {}},
        {"quota": {"daily_limit": "10"}},
        {"quota": {"daily_limit": True}},
    ):
        fake = FakeClient(action_payload=payload)
        with client(fake):
            result = plugin.run_action("quota", {"cgi_path": "/cgi-bin/x"}, DATA)
        assert result["ok"] is False, (payload, result)
        assert "预期的配额数据" in result["error"], (payload, result)


def test_quota_direct_numeric_fields_2xx_is_ok():
    """配额字段直接放在正文顶层且为数值时按真实契约成功。"""
    fake = FakeClient(action_payload={"daily_limit": 10, "used": 2, "remain": 8})
    with client(fake):
        result = plugin.run_action("quota", {"cgi_path": "/cgi-bin/x"}, DATA)
    assert result["ok"] is True, result
    values = {r["item"]: r["value"] for r in result["rows"]}
    assert values["日调用上限"] == "10", values
    assert values["今日已用"] == "2", values
    assert values["今日剩余"] == "8", values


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
