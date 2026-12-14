"""企业微信插件操作：部门 / 成员 / 客户联系 / 群机器人发送。"""
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "wecom_plugin_test", ROOT / "plugins" / "im" / "wecom" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, token_payload=None, token_status=200):
        self.token_payload = token_payload or {
            "errcode": 0, "access_token": "tok_secret_value", "expires_in": 7200,
        }
        self.token_status = token_status

    def get(self, url, params=None):
        path = url.split("qyapi.weixin.qq.com", 1)[-1]
        if path == "/cgi-bin/gettoken":
            return FakeResponse(self.token_payload, self.token_status)
        if path == "/cgi-bin/department/list":
            return FakeResponse({"errcode": 0, "department": [
                {"id": 1, "name": "总部", "parentid": 0, "leader": "张三"},
                {"id": 80, "name": "门店", "parentid": 1, "leader": ""},
            ]})
        if path == "/cgi-bin/user/list":
            return FakeResponse({"errcode": 0, "userlist": [
                {"userid": "u1", "name": "李四", "department": [80],
                 "position": "店长", "status": 1},
            ]})
        if path == "/cgi-bin/externalcontact/get_follow_user_list":
            return FakeResponse({"errcode": 0, "follow_user": ["u1"]})
        if path == "/cgi-bin/externalcontact/list":
            return FakeResponse({"errcode": 84061, "errmsg": "not external contact"})
        return FakeResponse({"errcode": 40001, "errmsg": "bad"})

    def post(self, url, **kwargs):
        return FakeResponse({"errcode": 0, "errmsg": "ok"})


class FakeCM:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        return self.client

    def __exit__(self, *exc):
        return False


@contextmanager
def patch(attr, value):
    old = getattr(plugin, attr)
    setattr(plugin, attr, value)
    try:
        yield
    finally:
        setattr(plugin, attr, old)


def test_actions_for_app_and_webhook():
    app = plugin.actions({"kind": "app", "corpid": "ww1", "corpsecret": "secret"})
    assert [a["id"] for a in app] == [
        "token", "departments", "users", "follow_users", "external_contacts"]
    webhook = plugin.actions({"kind": "webhook", "webhook_key": "key"})
    assert [a["id"] for a in webhook] == ["webhook_send"]
    assert webhook[0]["write"] is True


def test_token_is_masked():
    result = plugin._h_token(FakeClient(), "ww1", "secret", {})
    assert result["ok"] is True
    token_row = next(r for r in result["rows"] if r["item"] == "调用凭据")
    assert "tok_secret_value" not in token_row["value"]


def test_departments_and_users():
    client = FakeClient()
    dep = plugin._h_departments(client, "ww1", "secret", {})
    assert [r["id"] for r in dep["rows"]] == [1, 80]
    users = plugin._h_users(client, "ww1", "secret", {"department_id": "80"})
    assert users["rows"][0]["status"] == "已激活"
    assert users["rows"][0]["department"] == "80"


def test_follow_users_and_external_contacts_empty():
    client = FakeClient()
    follow = plugin._h_follow_users(client, "ww1", "secret", {})
    assert follow["rows"] == [{"userid": "u1"}]
    contacts = plugin._h_external_contacts(client, "ww1", "secret", {"userid": "u1"})
    assert contacts["ok"] is True
    assert contacts["rows"] == []
    assert "暂无外部联系人" in contacts["empty_text"]


def test_webhook_send():
    result = plugin._webhook_send(FakeClient(), "key", "测试消息")
    assert result == {"ok": True, "output": "文本消息已发送"}


def test_boolean_errcode_is_not_success():
    """Python 里 False == 0：布尔 errcode 不能被当成成功。"""
    assert plugin._errcode({"errcode": False}) is None
    assert plugin._errcode({"errcode": True}) is None

    # 取 token：布尔 errcode + access_token 也不能判成功
    client = FakeClient(token_payload={"errcode": False, "access_token": "tok"})
    result = plugin._h_token(client, "ww1", "secret", {})
    assert result["ok"] is False

    # 群机器人发送：布尔 errcode 不得报发送成功
    class BoolClient:
        def post(self, url, **kwargs):
            return FakeResponse({"errcode": False, "errmsg": "ok"})

    assert plugin._webhook_send(BoolClient(), "key", "x")["ok"] is False


def test_verify_app_success_requires_200_and_token():
    """正常成功响应（200 + errcode 0 + token）仍 valid，只回 expires_in。"""
    client = FakeClient()
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin._verify_app("ww1", "secret")
    assert result.status == "valid", result
    assert result.account_info == {"expires_in": 7200}


def test_verify_app_5xx_with_invalid_code_is_error():
    """5xx 必须先于业务码：500/502/503 + 40001/40013 都是 error，不是 invalid，
    且消息不回显 access_token。"""
    for status, code in ((500, 40001), (502, 40013), (503, 40001)):
        client = FakeClient(
            token_payload={
                "errcode": code,
                "errmsg": f"bad access_token=SECRET-{status}",
            },
            token_status=status,
        )
        with patch("make_client", lambda c=client: FakeCM(c)):
            result = plugin._verify_app("ww1", "secret")
        assert result.status == "error", (status, result)
        assert str(status) in result.message, result.message
        assert f"SECRET-{status}" not in result.message, result.message


def test_verify_app_boolean_errcode_with_token_is_error():
    """200 + 布尔 errcode + access_token：error，且消息不回显 token。"""
    client = FakeClient(
        token_payload={"errcode": False, "access_token": "SECRET-BOOL"})
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin._verify_app("ww1", "secret")
    assert result.status == "error", result
    assert "SECRET-BOOL" not in result.message, result.message


def test_verify_app_http_error_with_errcode_zero_is_error():
    """HTTP 500 + {"errcode":0} 不能判 valid，且错误消息不泄露 token。"""
    client = FakeClient(
        token_payload={"errcode": 0, "access_token": "tok-500", "expires_in": 7200},
        token_status=500,
    )
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin._verify_app("ww1", "secret")
    assert result.status == "error", result
    assert "500" in result.message, result.message
    assert "tok-500" not in result.message, result.message


def test_verify_app_missing_token_is_error():
    """HTTP 200 + errcode 0 但缺 access_token：不能判 valid。"""
    client = FakeClient(token_payload={"errcode": 0, "expires_in": 7200})
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin._verify_app("ww1", "secret")
    assert result.status == "error", result
    assert "access_token" in result.message, result.message


def test_fetch_access_token_requires_2xx_and_nonempty_token():
    """换 token：500 + errcode 0、200 + errcode 0 无 token 都返回错误；
    _h_token 不得返回空 token 的 ok:true。"""
    client = FakeClient(
        token_payload={"errcode": 0, "access_token": "tok-500"}, token_status=500)
    token, expires, error = plugin._fetch_access_token(client, "ww1", "secret")
    assert token is None and expires is None and error
    assert "tok-500" not in error
    assert plugin._h_token(client, "ww1", "secret", {})["ok"] is False

    client2 = FakeClient(token_payload={"errcode": 0})
    token, expires, error = plugin._fetch_access_token(client2, "ww1", "secret")
    assert token is None and error
    assert plugin._h_token(client2, "ww1", "secret", {})["ok"] is False


def _verify_webhook_with(response):
    class WebhookClient:
        def post(self, url, **kwargs):
            return response

    with patch("make_client", lambda: FakeCM(WebhookClient())):
        return plugin._verify_webhook("key")


def test_verify_webhook_403_html_is_error_not_invalid():
    """webhook 契约是 HTTP 200 + errcode；裸 403 / HTML 不得判 invalid。"""
    for status in (401, 403):
        result = _verify_webhook_with(FakeResponse("<html>waf</html>", status))
        assert result.status == "error", (status, result)
        assert str(status) in result.message, result.message


def test_verify_webhook_200_non_json_is_error():
    result = _verify_webhook_with(FakeResponse("<html>ok</html>", 200))
    assert result.status == "error", result
    assert "JSON" in result.message, result.message


def test_verify_webhook_200_json_without_errcode_is_error_with_distinct_message():
    """合法 JSON 但缺 errcode：文案必须区分「不是 JSON」，并附脱敏截断的原始正文。"""
    for payload in ({"errmsg": "ok"}, {"foo": 1}):
        result = _verify_webhook_with(FakeResponse(payload, 200))
        assert result.status == "error", (payload, result)
        assert "不是可解析的 JSON" not in result.message, (payload, result.message)
        assert "缺少 errcode" in result.message, (payload, result.message)
        assert json.dumps(payload, ensure_ascii=False) in result.message, (
            payload, result.message)


def test_verify_webhook_200_unacceptable_errcode_types_is_error():
    for payload in ({"errcode": False}, {"errcode": True}, {"errcode": None},
                    {"errcode": 1.5}, {"errcode": "abc"}):
        result = _verify_webhook_with(FakeResponse(payload, 200))
        assert result.status == "error", (payload, result)
        assert "业务码类型无法确认" in result.message, (payload, result.message)


def test_verify_webhook_200_numeric_errcode_zero_is_valid():
    assert _verify_webhook_with(FakeResponse({"errcode": 0}, 200)).status == "valid"
    # 数字字符串 "0" 仍按成功码处理
    assert _verify_webhook_with(FakeResponse({"errcode": "0"}, 200)).status == "valid"


def test_verify_webhook_200_invalid_code_still_invalid():
    result = _verify_webhook_with(
        FakeResponse({"errcode": 93000, "errmsg": "invalid webhook url"}, 200))
    assert result.status == "invalid", result


def test_verify_webhook_200_claimed_and_success_semantics():
    assert _verify_webhook_with(FakeResponse({"errcode": 40008}, 200)).status == "valid"
    assert _verify_webhook_with(FakeResponse({"errcode": 0}, 200)).status == "valid"


def test_verify_webhook_5xx_with_invalid_code_is_error():
    """5xx 优先于业务码：500 + 93000 仍是 error。"""
    result = _verify_webhook_with(FakeResponse({"errcode": 93000}, 500))
    assert result.status == "error", result


def test_get_rejects_non_2xx_success_shape():
    """_get：HTTP 500 + errcode 0 + 成功数据，不能当成功。"""
    class ListClient:
        def get(self, url, params=None):
            return FakeResponse(
                {"errcode": 0, "department": [{"id": 1, "name": "总部"}]}, 500)

    payload, error = plugin._get(ListClient(), "/cgi-bin/department/list", "tok")
    assert payload is None
    assert error and "HTTP 500" in error


def test_webhook_send_rejects_non_2xx_success_shape():
    """写操作：HTTP 500 + errcode 0 绝不能报「已发送」。"""
    class SendClient:
        def post(self, url, **kwargs):
            return FakeResponse({"errcode": 0, "errmsg": "ok"}, 500)

    result = plugin._webhook_send(SendClient(), "key", "测试")
    assert result["ok"] is False
    assert "HTTP 500" in result["error"]


def test_departments_handler_rejects_non_2xx_success_shape():
    """端到端 handler：取 token 成功，但列表接口 500 + 成功形状仍须 ok:false。"""
    class Client:
        def get(self, url, params=None):
            path = url.split("qyapi.weixin.qq.com", 1)[-1]
            if path == "/cgi-bin/gettoken":
                return FakeResponse(
                    {"errcode": 0, "access_token": "tok", "expires_in": 7200})
            return FakeResponse(
                {"errcode": 0, "department": [{"id": 1, "name": "总部"}]}, 500)

    result = plugin._h_departments(Client(), "ww1", "secret", {})
    assert result["ok"] is False
    assert "HTTP 500" in result["error"]


def test_fetch_access_token_rejects_non_2xx_success_shape():
    client = FakeClient(
        token_payload={"errcode": 0, "access_token": "tok-500"}, token_status=500)
    token, expires, error = plugin._fetch_access_token(client, "ww1", "secret")
    assert token is None and expires is None
    assert error and "HTTP 500" in error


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
