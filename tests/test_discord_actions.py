"""Discord Webhook 插件操作单测：查看信息（只读）与发送消息（写操作）。

发送消息只测 FakeClient，不联网、不发真实消息。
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
    "discord_actions_test", ROOT / "plugins" / "im" / "discord" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

WEBHOOK = "https://discord.com/api/webhooks/123456789/abcdefSECRETtoken"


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


def test_verify_200_empty_object_is_not_valid():
    """200 空对象/门户页不能判有效；真实 Webhook 至少带 id/name/channel_id。"""
    with _client(FakeClient(lambda *a: FakeResponse({}))):
        result = plugin.verify({"webhook_url": WEBHOOK})
    assert result.status != "valid"


def test_verify_429_is_error_not_valid():
    """429 只证明被限流，不能作为 token 有效的证据。"""
    payload = {"message": "You are being rate limited.", "retry_after": 1.0}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 429))):
        result = plugin.verify({"webhook_url": WEBHOOK})
    assert result.status == "error"
    assert "限流" in result.message


def test_verify_5xx_is_error():
    payload = {"message": "Bad Gateway"}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 502))):
        result = plugin.verify({"webhook_url": WEBHOOK})
    assert result.status == "error"
    assert "502" in result.message


def test_verify_5xx_body_echoing_webhook_url_redacts_token():
    """上游错误正文回显完整 Webhook URL 时，token 路径段不得进入消息。"""
    body = f"upstream error at {WEBHOOK} (path /api/webhooks/123456789/abcdefSECRETtoken)"
    with _client(FakeClient(lambda *a: FakeResponse(None, 500, text=body))):
        result = plugin.verify({"webhook_url": WEBHOOK})
    assert result.status == "error"
    assert "abcdefSECRETtoken" not in result.message, result.message
    assert "/webhooks/123456789/***" in result.message, result.message


def test_verify_401_and_404_are_invalid():
    """Discord 对无效 Webhook 的契约是 401/404。"""
    cases = (
        (401, {"message": "Unauthorized", "code": 50027}, "Token 无效"),
        (404, {"message": "Unknown Webhook", "code": 10015}, "不存在"),
    )
    for status, payload, expected in cases:
        with _client(FakeClient(lambda *a, s=status, p=payload: FakeResponse(p, s))):
            result = plugin.verify({"webhook_url": WEBHOOK})
        assert result.status == "invalid", (status, result)
        assert expected in result.message


def test_verify_403_is_error_not_invalid():
    """403 更可能来自 WAF / 网关，有效 Webhook 也可能被拦截，不能判 invalid。"""
    payload = {"message": "Forbidden", "code": 0}
    with _client(FakeClient(lambda *a: FakeResponse(payload, 403))):
        result = plugin.verify({"webhook_url": WEBHOOK})
    assert result.status == "error"
    assert "HTTP 403" in result.message
    assert "WAF" in result.message


def test_actions_declare_send_message():
    assert plugin.actions({}) == []
    assert plugin.actions({"webhook_url": ""}) == []
    actions = plugin.actions({"webhook_url": WEBHOOK})
    assert [a["id"] for a in actions] == ["webhook_info", "send_message"]
    send = next(a for a in actions if a["id"] == "send_message")
    assert send["kind"] == "form"
    assert send["write"] is True
    assert "Discord" in send["confirm"] and "无法撤回" in send["confirm"]
    fields = {f["key"]: f for f in send["fields"]}
    assert fields["content"]["required"] is True
    assert fields["content"]["type"] == "textarea"
    assert fields["username"]["required"] is False


def test_send_message_success():
    fake = FakeClient(lambda method, url, kwargs: FakeResponse(None, 204))
    with _client(fake):
        result = plugin.run_action(
            "send_message", {"content": "hello", "username": "机器人"}, {"webhook_url": WEBHOOK})
    assert result == {"ok": True, "output": "消息已发送"}
    method, url, kwargs = fake.calls[0]
    assert method == "POST"
    assert url == WEBHOOK
    assert kwargs["json"] == {"content": "hello", "username": "机器人"}

    # username 留空时不带上该键
    fake2 = FakeClient(lambda method, url, kwargs: FakeResponse(None, 204))
    with _client(fake2):
        plugin.run_action("send_message", {"content": "hi"}, {"webhook_url": WEBHOOK})
    assert fake2.calls[0][2]["json"] == {"content": "hi"}


def test_send_message_validation():
    called = []

    def handler(method, url, kwargs):
        called.append(method)
        return FakeResponse(None, 204)

    with _client(FakeClient(handler)):
        empty = plugin.run_action("send_message", {"content": "  "}, {"webhook_url": WEBHOOK})
        too_long = plugin.run_action(
            "send_message", {"content": "x" * (plugin.CONTENT_LIMIT + 1)}, {"webhook_url": WEBHOOK})
    assert empty == {"ok": False, "error": "消息内容不能为空"}
    assert "上限 2000" in too_long["error"]
    assert called == []  # 校验失败不应发出请求


def test_send_message_200_empty_or_non_message_is_failure():
    """默认 204 才是成功；200 必须是 Discord 消息对象（带 id/channel_id）。"""
    for payload in ({}, {"message": "proxy page"}):
        fake = FakeClient(lambda method, url, kwargs, body=payload: FakeResponse(body, 200))
        with _client(fake):
            result = plugin.run_action("send_message", {"content": "hi"}, {"webhook_url": WEBHOOK})
        assert result["ok"] is False, (payload, result)
    fake = FakeClient(lambda method, url, kwargs: FakeResponse({"id": "1", "channel_id": "2"}, 200))
    with _client(fake):
        result = plugin.run_action("send_message", {"content": "hi"}, {"webhook_url": WEBHOOK})
    assert result["ok"] is True


def test_send_message_error_branches():
    cases = [
        (FakeResponse({"message": "Unknown Webhook", "code": 10015}, 404), "不存在"),
        (FakeResponse({"message": "Unauthorized", "code": 50027}, 401), "Token 无效"),
        (FakeResponse({"message": "You are being rate limited.", "code": 0}, 429), "速率限制"),
        (FakeResponse({"message": "Invalid Form Body", "code": 50035}, 400), "Invalid Form Body"),
    ]
    for response, expected in cases:
        fake = FakeClient(lambda method, url, kwargs, resp=response: resp)
        with _client(fake):
            result = plugin.run_action("send_message", {"content": "hi"}, {"webhook_url": WEBHOOK})
        assert result["ok"] is False
        assert expected in result["error"]
        assert "abcdefSECRETtoken" not in result["error"]


def test_send_message_network_error_is_sanitized():
    def handler(method, url, kwargs):
        raise httpx.ConnectError("failed to connect to " + url)

    with _client(FakeClient(handler)):
        result = plugin.run_action("send_message", {"content": "hi"}, {"webhook_url": WEBHOOK})
    assert result == {"ok": False, "error": "网络请求失败：ConnectError"}


def test_webhook_info_still_works_and_hides_token():
    payload = {
        "name": "通知",
        "channel_id": "111",
        "guild_id": "222",
        "token": "abcdefSECRETtoken",
    }
    fake = FakeClient(lambda method, url, kwargs: FakeResponse(payload, 200))
    with _client(fake):
        result = plugin.run_action("webhook_info", {}, {"webhook_url": WEBHOOK})
    assert result["ok"] is True
    assert "通知" in result["output"]
    assert "111" in result["output"] and "222" in result["output"]
    assert "abcdefSECRETtoken" not in result["output"]
    assert fake.calls[0][0] == "GET"
    assert fake.calls[0][1] == WEBHOOK


def test_webhook_info_200_empty_object_is_error():
    fake = FakeClient(lambda method, url, kwargs: FakeResponse({}, 200))
    with _client(fake):
        result = plugin.run_action("webhook_info", {}, {"webhook_url": WEBHOOK})
    assert result["ok"] is False


def test_webhook_info_failure_and_unknown_action():
    fake = FakeClient(lambda method, url, kwargs: FakeResponse(None, 404))
    with _client(fake):
        result = plugin.run_action("webhook_info", {}, {"webhook_url": WEBHOOK})
    assert result == {"ok": False, "error": "查询失败 (HTTP 404)"}
    unknown = plugin.run_action("nope", {}, {"webhook_url": WEBHOOK})
    assert unknown == {"ok": False, "error": "未知操作"}
    missing = plugin.run_action("send_message", {"content": "hi"}, {})
    assert missing == {"ok": False, "error": "缺少 Webhook URL"}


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
