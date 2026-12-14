"""Telegram Bot 插件操作单测：机器人信息 / Webhook 信息（只读）与发送消息（写操作）。

全部走 FakeClient，不联网、不发真实消息。
"""
import contextlib
import importlib.util
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "telegram_actions_test", ROOT / "plugins" / "im" / "telegram" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

TOKEN = "123456:ABC-DEF_SECRET"


class FakeResponse:
    def __init__(self, payload=None, status=200, text=None):
        self._payload = payload
        self.status_code = status
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload, ensure_ascii=False)
        else:
            self.text = ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class FakeClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.handler("GET", url, kwargs)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.handler("POST", url, kwargs)


@contextlib.contextmanager
def _client(fake):
    original = plugin.make_client
    plugin.make_client = lambda *a, **k: fake
    try:
        yield fake
    finally:
        plugin.make_client = original


def test_verify_200_ok_without_result_is_not_valid():
    with _client(FakeClient(lambda *a: FakeResponse({"ok": True}))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status != "valid"


def test_verify_200_ok_empty_result_is_not_valid():
    with _client(FakeClient(lambda *a: FakeResponse({"ok": True, "result": {}}))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status != "valid"


def test_verify_200_ok_with_id_is_valid():
    payload = {"ok": True, "result": {"id": 123, "is_bot": True, "username": "demo_bot"}}
    with _client(FakeClient(lambda *a: FakeResponse(payload))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status == "valid"
    assert result.account_info.get("username") == "demo_bot"


def test_verify_429_json_is_error_not_invalid():
    """429 的响应体同样是 {"ok": false}，不能走业务错误判 invalid，更不能判 valid。"""
    payload = {"ok": False, "error_code": 429,
               "description": "Too Many Requests: retry after 30"}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 429))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status == "error"
    assert "限流" in result.message


def test_verify_502_json_is_error():
    """5xx 即使带 {"ok": false, "error_code": 502} 也只可能是 error。"""
    payload = {"ok": False, "error_code": 502, "description": "Bad Gateway"}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 502))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status == "error"
    assert "502" in result.message


def test_verify_5xx_body_echoing_bot_url_redacts_token():
    """上游错误正文回显完整 Bot URL 时，token 路径段不得进入消息。"""
    body = f"upstream error https://api.telegram.org/bot{TOKEN}/getMe failed"
    with _client(FakeClient(lambda *a: FakeResponse(None, 500, text=body))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status == "error"
    assert TOKEN not in result.message, result.message
    assert "api.telegram.org/bot***" in result.message, result.message


def test_verify_401_json_is_invalid():
    payload = {"ok": False, "error_code": 401, "description": "Unauthorized"}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 401))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status == "invalid"


def test_verify_http_404_is_invalid():
    payload = {"ok": False, "error_code": 404, "description": "Not Found"}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 404))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status == "invalid"
    assert "Not Found" in result.message


def test_verify_200_error_code_404_is_invalid():
    payload = {"ok": False, "error_code": 404, "description": "Not Found"}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 200))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status == "invalid"
    assert "Not Found" in result.message


def test_verify_200_ok_false_business_error_is_error():
    """200 + ok=false 的普通业务错误（非鉴权）无法确认 token 状态。"""
    payload = {"ok": False, "error_code": 400, "description": "Bad Request: message is too long"}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 200))):
        result = plugin.verify({"bot_token": TOKEN})
    assert result.status == "error"
    assert "message is too long" in result.message


def test_actions_ids_and_write_flag():
    assert plugin.actions({}) == []
    actions = plugin.actions({"bot_token": TOKEN})
    assert [a["id"] for a in actions] == ["bot_info", "webhook_info", "send_message"]
    send = next(a for a in actions if a["id"] == "send_message")
    assert send["write"] is True
    for action in actions:
        assert action["kind"] == "form"
        assert isinstance(action["fields"], list)
    assert next(a for a in actions if a["id"] == "webhook_info")["fields"] == []


def test_webhook_info_success():
    payload = {"ok": True, "result": {
        "url": "https://example.com/hook/secret-path",
        "pending_update_count": 3,
        "last_error_message": "Wrong response from the webhook: 500 Internal Server Error",
    }}
    fake = FakeClient(lambda method, url, kwargs: FakeResponse(payload, 200))
    with _client(fake):
        result = plugin.run_action("webhook_info", {}, {"bot_token": TOKEN})
    assert result["ok"] is True
    assert "https://example.com/hook/secret-path" in result["output"]
    assert "待处理更新数：3" in result["output"]
    assert "500 Internal Server Error" in result["output"]
    assert fake.calls[0][1].endswith("/getWebhookInfo")
    assert TOKEN not in result["output"]


def test_webhook_info_unset_and_no_error():
    payload = {"ok": True, "result": {"url": "", "pending_update_count": 0}}
    fake = FakeClient(lambda method, url, kwargs: FakeResponse(payload, 200))
    with _client(fake):
        result = plugin.run_action("webhook_info", {}, {"bot_token": TOKEN})
    assert "Webhook 地址：未设置" in result["output"]
    assert "待处理更新数：0" in result["output"]
    assert "最近错误：无" in result["output"]


def test_webhook_info_errors():
    unauthorized = {"ok": False, "error_code": 401, "description": "Unauthorized"}
    fake = FakeClient(lambda method, url, kwargs: FakeResponse(unauthorized, 200))
    with _client(fake):
        result = plugin.run_action("webhook_info", {}, {"bot_token": TOKEN})
    assert result["ok"] is False
    assert "Unauthorized" in result["error"]
    assert TOKEN not in result["error"]

    bad = FakeClient(lambda method, url, kwargs: FakeResponse(None, 500, text="oops"))
    with _client(bad):
        result = plugin.run_action("webhook_info", {}, {"bot_token": TOKEN})
    assert result == {"ok": False, "error": "请求失败（HTTP 500）"}


def test_bot_info_still_works():
    payload = {"ok": True, "result": {"id": 42, "username": "demo_bot", "first_name": "Demo"}}
    fake = FakeClient(lambda method, url, kwargs: FakeResponse(payload, 200))
    with _client(fake):
        result = plugin.run_action("bot_info", {}, {"bot_token": TOKEN})
    assert result["ok"] is True
    assert "42" in result["output"] and "demo_bot" in result["output"]


def test_send_message_still_works_and_validates():
    fake = FakeClient(lambda method, url, kwargs: FakeResponse({"ok": True}, 200))
    with _client(fake):
        result = plugin.run_action(
            "send_message", {"chat_id": "@chan", "text": "hi"}, {"bot_token": TOKEN})
    assert result == {"ok": True, "output": "已发送"}
    assert fake.calls[0][1].endswith("/sendMessage")
    assert fake.calls[0][2]["json"] == {"chat_id": "@chan", "text": "hi"}

    with _client(FakeClient(lambda method, url, kwargs: FakeResponse({"ok": True}, 200))):
        empty_chat = plugin.run_action("send_message", {"text": "hi"}, {"bot_token": TOKEN})
        empty_text = plugin.run_action("send_message", {"chat_id": "@chan"}, {"bot_token": TOKEN})
    assert empty_chat == {"ok": False, "error": "请填写会话 ID"}
    assert empty_text == {"ok": False, "error": "消息内容不能为空"}


def test_send_message_error_and_network_sanitized():
    error_payload = {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}
    with _client(FakeClient(lambda method, url, kwargs: FakeResponse(error_payload, 400))):
        result = plugin.run_action(
            "send_message", {"chat_id": "@x", "text": "hi"}, {"bot_token": TOKEN})
    assert result["ok"] is False
    # 非 2xx 一律走 HTTP 状态闸门，不解析正文判业务结果
    assert result["error"] == "请求失败（HTTP 400）"
    assert TOKEN not in result["error"]

    def handler(method, url, kwargs):
        raise httpx.ConnectError("failed to connect to " + url)

    with _client(FakeClient(handler)):
        result = plugin.run_action(
            "send_message", {"chat_id": "@x", "text": "hi"}, {"bot_token": TOKEN})
    assert result == {"ok": False, "error": "网络请求失败：ConnectError"}


def test_unknown_action_and_missing_token():
    assert plugin.run_action("nope", {}, {"bot_token": TOKEN}) == {"ok": False, "error": "未知操作"}
    assert plugin.run_action("webhook_info", {}, {}) == {"ok": False, "error": "缺少 Bot Token"}


def test_non_2xx_success_shape_is_not_ok():
    """HTTP 500 + 成功形状正文：三个操作都必须 ok:false。"""
    cases = [
        ("bot_info", {"ok": True, "result": {"id": 1, "is_bot": True}}),
        ("webhook_info", {"ok": True, "result": {"url": "https://x", "pending_update_count": 0}}),
        ("send_message", {"ok": True, "result": {"message_id": 1}}),
    ]
    for action_id, payload in cases:
        fake = FakeClient(lambda method, url, kwargs, p=payload: FakeResponse(p, 500))
        with _client(fake):
            result = plugin.run_action(
                action_id, {"chat_id": "@c", "text": "hi"}, {"bot_token": TOKEN})
        assert result["ok"] is False, (action_id, result)
        assert "HTTP 500" in result["error"], (action_id, result)
        assert TOKEN not in result["error"], (action_id, result)


def test_send_message_500_with_ok_true_is_not_sent():
    """写操作的关键回归：HTTP 500 + {"ok":true} 绝不能说已发送。"""
    fake = FakeClient(
        lambda *a: FakeResponse({"ok": True, "result": {"message_id": 9}}, 500))
    with _client(fake):
        result = plugin.run_action(
            "send_message", {"chat_id": "@chan", "text": "hi"}, {"bot_token": TOKEN})
    assert result["ok"] is False
    assert "已发送" not in str(result)
    assert "HTTP 500" in result["error"]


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
