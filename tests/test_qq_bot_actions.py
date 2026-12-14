"""QQ 频道机器人插件操作：频道列表 / 子频道列表 / 发送频道消息。"""
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "qq_bot_plugin_test", ROOT / "plugins" / "im" / "qq_bot" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

CREDS = {"app_id": "123456", "client_secret": "secret_value"}


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, get_results=None, post_results=None):
        self.get_results = {k: list(v) for k, v in (get_results or {}).items()}
        self.post_results = {k: list(v) for k, v in (post_results or {}).items()}
        self.calls = []
        self.urls = []

    def _take(self, table, key):
        seq = table.get(key) or []
        if seq:
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return FakeResponse({"code": 404, "message": "not found"}, 404)

    @staticmethod
    def _path(url):
        for base in plugin.API_HOSTS:
            if url.startswith(base):
                return url[len(base):]
        return url

    def get(self, url, headers=None, params=None):
        path = self._path(url)
        self.calls.append(("GET", path, dict(headers or {}), params))
        self.urls.append(url)
        return self._take(self.get_results, path)

    def post(self, url, headers=None, json=None):
        path = self._path(url)
        self.calls.append(("POST", path, dict(headers or {}), json))
        self.urls.append(url)
        return self._take(self.post_results, path)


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


def run_with(client, action_id, params=None):
    with patch("_request_token", lambda a, s: ("tok", 7200, None)), \
            patch("make_client", lambda: FakeCM(client)):
        return plugin.run_action(action_id, params or {}, CREDS)


def test_actions_shape():
    acts = plugin.actions(CREDS)
    assert [a["id"] for a in acts] == ["guilds", "channels", "send_message"]
    send = next(a for a in acts if a["id"] == "send_message")
    assert send["write"] is True and send["confirm"]
    channels = next(a for a in acts if a["id"] == "channels")
    assert channels["row_actions"][0]["id"] == "send_message"
    assert plugin.actions({"app_id": "1"}) == []


def test_guilds_normal_and_header():
    client = FakeClient({"/users/@me/guilds": [FakeResponse([
        {"id": "g1", "name": "读书会", "owner": True,
         "member_count": 6, "joined_at": "2025-01-09T15:17:23+08:00"},
    ])]})
    result = run_with(client, "guilds")
    assert result["ok"] is True
    assert result["rows"][0]["name"] == "读书会"
    assert result["rows"][0]["owner"] == "是"
    assert client.calls[0][2]["Authorization"] == "QQBot tok"
    assert client.urls[0].startswith("https://api.bot.qq.com/")


def test_guilds_legacy_fallback_on_401():
    client = FakeClient({"/users/@me/guilds": [
        FakeResponse({"code": 401, "message": "unauthorized"}, 401),
        FakeResponse([{"id": "g1", "name": "频道", "member_count": 1}], 200),
    ]})
    result = run_with(client, "guilds")
    assert result["ok"] is True
    assert result["rows"][0]["id"] == "g1"
    assert client.calls[1][2]["Authorization"] == "Bot 123456.tok"


def test_channels_normal():
    client = FakeClient({"/guilds/g1/channels": [FakeResponse([
        {"id": "c1", "name": "聊天", "type": 0, "position": 1, "private_type": 0},
        {"id": "c2", "name": "语音", "type": 2, "position": 2, "private_type": 1},
    ])]})
    result = run_with(client, "channels", {"guild_id": "g1"})
    assert result["ok"] is True
    assert [r["type"] for r in result["rows"]] == ["文字", "语音"]
    assert result["rows"][1]["private_type"] == "管理员可见"


def test_channels_requires_guild_id():
    result = run_with(FakeClient(), "channels", {})
    assert result["ok"] is False
    assert "频道 ID" in result["error"]


def test_send_message_ok_and_empty():
    client = FakeClient(post_results={"/channels/c1/messages": [FakeResponse({"id": "m1"}, 200)]})
    result = run_with(client, "send_message", {"channel_id": "c1", "content": "hello"})
    assert result["ok"] is True
    assert "m1" in result["output"]
    assert client.calls[0][3] == {"content": "hello"}

    empty = run_with(FakeClient(), "send_message", {"channel_id": "c1", "content": " "})
    assert empty == {"ok": False, "error": "消息内容不能为空"}


def test_permission_error_and_unknown_action():
    # 11241 是 ErrorWrongToken（token 缺失/无效），不是权限码
    client = FakeClient({"/users/@me/guilds": [
        FakeResponse({"err_code": 11241, "message": "invalid token"}, 403),
    ]})
    result = run_with(client, "guilds")
    assert result["ok"] is False
    assert "11241" in result["error"] and "token" in result["error"]
    assert plugin.run_action("nope", {}, CREDS) == {"ok": False, "error": "未知操作"}


def test_api_error_official_codes():
    class Resp:
        status_code = 403

    assert "token" in plugin._api_error(Resp(), {"err_code": 11241})
    # 兼容旧字段 code
    assert "token" in plugin._api_error(Resp(), {"code": 11241})
    for code in (11253, 11254, 11282):
        message = plugin._api_error(Resp(), {"err_code": code})
        assert str(code) in message and "权限" in message


def test_permission_error_hints_are_distinct():
    """11253 / 11254 / 11282 含义不同，提示不能笼统合并。"""
    class Resp:
        status_code = 403

    m53 = plugin._api_error(Resp(), {"err_code": 11253})
    m54 = plugin._api_error(Resp(), {"err_code": 11254})
    m82 = plugin._api_error(Resp(), {"err_code": 11282})
    assert "申请权限" in m53
    assert "被封禁" in m54 and "QQ 平台" in m54
    assert "管理员" in m82 and "后台授权" in m82
    assert len({m53, m54, m82}) == 3


def test_token_failure():
    from backend.plugin_sdk import VerifyResult
    with patch("_request_token", lambda a, s: (None, None,
              VerifyResult(status="invalid", message="凭证无效: bad secret"))), \
            patch("make_client", lambda: FakeCM(FakeClient())):
        result = plugin.run_action("guilds", {}, CREDS)
    assert result["ok"] is False
    assert "凭证无效" in result["error"]


def test_request_token_and_verify():
    class TokenClient:
        def __init__(self, payload):
            self.payload = payload
            self.urls = []

        def post(self, url, **kwargs):
            self.urls.append(url)
            return FakeResponse(self.payload)

    client = TokenClient({"access_token": "tok", "expires_in": "7200"})
    with patch("make_client", lambda: FakeCM(client)):
        token, expires, failure = plugin._request_token("a", "b")
        result = plugin.verify(CREDS)
    assert token == "tok" and expires == "7200" and failure is None
    assert result.status == "valid"
    # 官方主机优先，成功时不回退旧域名（_request_token 与 verify 各换一次）
    assert client.urls == [
        "https://api.bot.qq.com/app/getAppAccessToken",
        "https://api.bot.qq.com/app/getAppAccessToken",
    ]

    with patch("make_client", lambda: FakeCM(TokenClient(
            {"code": 100016, "message": "appid or clientSecret is invalid"}))):
        token, _expires, failure = plugin._request_token("a", "b")
    assert token is None and failure.status == "invalid"


def test_token_business_codes():
    """官方：HTTP 200 也可能带业务错误码；只有明确凭据错误判 invalid。"""
    class TokenClient:
        def __init__(self, payload, status=200):
            self.payload = payload
            self.status = status

        def post(self, url, **kwargs):
            return FakeResponse(self.payload, self.status)

    with patch("make_client", lambda: FakeCM(TokenClient(
            {"code": 100001, "message": "too many requests"}))):
        _token, _expires, failure = plugin._request_token("a", "b")
    assert failure.status == "error"
    assert "100001" in failure.message

    with patch("make_client", lambda: FakeCM(TokenClient(
            {"message": "internal error"}, 500))):
        _token, _expires, failure = plugin._request_token("a", "b")
    assert failure.status == "error"
    assert "500" in failure.message

    with patch("make_client", lambda: FakeCM(TokenClient(
            {"message": "unauthorized"}, 401))):
        _token, _expires, failure = plugin._request_token("a", "b")
    assert failure.status == "invalid"


def test_token_read_timeout_is_not_retried_across_hosts():
    """换 token 的 POST 在读超时下不跨主机重发。"""
    class TimeoutClient:
        def __init__(self):
            self.urls = []

        def post(self, url, **kwargs):
            self.urls.append(url)
            raise httpx.ReadTimeout("slow")

    client = TimeoutClient()
    with patch("make_client", lambda: FakeCM(client)):
        token, _expires, failure = plugin._request_token("a", "b")
    assert token is None and failure.status == "error"
    assert "ReadTimeout" in failure.message
    assert client.urls == ["https://api.bot.qq.com/app/getAppAccessToken"]


def test_token_write_timeout_is_not_retried_across_hosts():
    """换 token 的 POST 在写超时下同样不跨主机重发。"""
    class TimeoutClient:
        def __init__(self):
            self.urls = []

        def post(self, url, **kwargs):
            self.urls.append(url)
            raise httpx.WriteTimeout("slow")

    client = TimeoutClient()
    with patch("make_client", lambda: FakeCM(client)):
        token, _expires, failure = plugin._request_token("a", "b")
    assert token is None and failure.status == "error"
    assert "WriteTimeout" in failure.message
    assert client.urls == ["https://api.bot.qq.com/app/getAppAccessToken"]


def test_token_preserves_first_connect_error():
    """两个主机都在连接阶段失败时，保留首个真实异常原因。"""
    errors = [httpx.ConnectError("first host down"),
              httpx.ConnectTimeout("second host timed out")]

    class ConnClient:
        def post(self, url, **kwargs):
            raise errors.pop(0)

    with patch("make_client", lambda: FakeCM(ConnClient())):
        token, _expires, failure = plugin._request_token("a", "b")
    assert token is None and failure.status == "error"
    assert "ConnectError" in failure.message
    assert "ConnectTimeout" not in failure.message


def test_token_host_fallback_on_404():
    class TokenClient:
        def __init__(self):
            self.urls = []

        def post(self, url, **kwargs):
            self.urls.append(url)
            if len(self.urls) == 1:
                return FakeResponse({}, 404)
            return FakeResponse({"access_token": "tok", "expires_in": "7200"})

    client = TokenClient()
    with patch("make_client", lambda: FakeCM(client)):
        token, _expires, failure = plugin._request_token("a", "b")
    assert token == "tok" and failure is None
    assert client.urls == [
        "https://api.bot.qq.com/app/getAppAccessToken",
        "https://bots.qq.com/app/getAppAccessToken",
    ]


def test_api_host_fallback_on_404():
    """官方 API 主机 404 时回退旧域名 api.sgroup.qq.com。"""
    client = FakeClient({"/users/@me/guilds": [
        FakeResponse({}, 404),
        FakeResponse([{"id": "g1", "name": "频道", "member_count": 1}], 200),
    ]})
    result = run_with(client, "guilds")
    assert result["ok"] is True
    assert client.urls[0].startswith("https://api.bot.qq.com/")
    assert client.urls[1].startswith("https://api.sgroup.qq.com/")


class BadJsonResponse:
    status_code = 200
    text = "<html>proxy</html>"

    def json(self):
        raise ValueError("not json")


def test_guilds_200_non_json_is_error():
    client = FakeClient({"/users/@me/guilds": [BadJsonResponse()]})
    result = run_with(client, "guilds")
    assert result["ok"] is False
    assert "JSON" in result["error"]


def test_guilds_200_business_error_is_error():
    client = FakeClient({"/users/@me/guilds": [
        FakeResponse({"err_code": 11241, "message": "invalid token"}, 200),
    ]})
    result = run_with(client, "guilds")
    assert result["ok"] is False
    assert "11241" in result["error"]


def test_guilds_200_missing_list_is_error():
    client = FakeClient({"/users/@me/guilds": [FakeResponse({"foo": []}, 200)]})
    result = run_with(client, "guilds")
    assert result["ok"] is False
    assert "guilds" in result["error"]


def test_channels_200_missing_list_is_error():
    client = FakeClient({"/guilds/g1/channels": [FakeResponse([], 200)]})
    result = run_with(client, "channels", {"guild_id": "g1"})
    # 顶层空数组是合法的「没有子频道」，但缺少列表字段的包装对象不是
    assert result["ok"] is True and result["rows"] == []

    client = FakeClient({"/guilds/g1/channels": [FakeResponse({"foo": []}, 200)]})
    result = run_with(client, "channels", {"guild_id": "g1"})
    assert result["ok"] is False
    assert "channels" in result["error"]


def test_read_timeout_is_not_retried():
    client = FakeClient({"/users/@me/guilds": [httpx.ReadTimeout("slow")]})
    result = run_with(client, "guilds")
    assert result["ok"] is False
    assert "ReadTimeout" in result["error"]
    assert len(client.urls) == 1


def test_write_timeout_is_not_retried():
    client = FakeClient(post_results={
        "/channels/c1/messages": [httpx.WriteTimeout("slow")]})
    result = run_with(client, "send_message", {"channel_id": "c1", "content": "hi"})
    assert result["ok"] is False
    assert "WriteTimeout" in result["error"]
    assert len(client.urls) == 1


def test_write_falls_back_on_connect_error():
    """连接阶段失败 = 请求确定未送达，POST 可安全换主机重试。"""
    client = FakeClient(post_results={"/channels/c1/messages": [
        httpx.ConnectError("refused"),
        FakeResponse({"id": "m1"}, 200),
    ]})
    result = run_with(client, "send_message", {"channel_id": "c1", "content": "hi"})
    assert result["ok"] is True
    assert len(client.urls) == 2
    assert client.urls[0].startswith("https://api.bot.qq.com/")
    assert client.urls[1].startswith("https://api.sgroup.qq.com/")


def test_write_does_not_switch_host_on_401():
    """写操作 401 只保留同主机换鉴权头的一次兼容重试，不换主机重发。"""
    client = FakeClient(post_results={"/channels/c1/messages": [
        FakeResponse({"code": 401, "message": "unauthorized"}, 401),
        FakeResponse({"code": 401, "message": "unauthorized"}, 401),
        FakeResponse({"id": "m1"}, 200),
    ]})
    result = run_with(client, "send_message", {"channel_id": "c1", "content": "hi"})
    assert result["ok"] is False
    assert len(client.urls) == 2
    assert all(url.startswith("https://api.bot.qq.com/") for url in client.urls)


def test_boolean_code_is_not_success():
    """Python 里 False == 0：布尔业务码不能被当成无错误 / 成功空列表。"""
    assert plugin._error_code({"code": False}) is None
    assert plugin._error_code({"err_code": False}) is None
    assert plugin._error_code({"code": 0}) == 0
    assert plugin._error_code({"code": "0"}) == 0

    client = FakeClient({"/users/@me/guilds": [
        FakeResponse({"code": False, "guilds": []}, 200),
    ]})
    result = run_with(client, "guilds")
    assert result["ok"] is False

    # 正常 code 0 仍成功：空列表是合法结果
    client = FakeClient({"/users/@me/guilds": [
        FakeResponse({"code": 0, "guilds": []}, 200),
    ]})
    result = run_with(client, "guilds")
    assert result["ok"] is True and result["rows"] == []

    # 换 token 时带布尔 code 也不能判 valid
    class BoolTokenClient:
        def post(self, url, **kwargs):
            return FakeResponse({"code": False, "access_token": "tok"})

    with patch("make_client", lambda: FakeCM(BoolTokenClient())):
        token, _expires, failure = plugin._request_token("a", "b")
    assert token is None and failure.status == "error"


def test_token_nonzero_business_code_with_token_is_not_valid():
    """200 + access_token 但业务码非 0（10004 / 11241）不得判 valid。"""
    class TokenClient:
        def __init__(self, payload):
            self.payload = payload

        def post(self, url, **kwargs):
            return FakeResponse(self.payload)

    for body in (
        {"access_token": "tok", "code": 10004, "message": "invalid appid"},
        {"access_token": "tok", "code": 11241, "message": "invalid token"},
        {"access_token": "tok", "err_code": 10004},
    ):
        with patch("make_client", lambda b=body: FakeCM(TokenClient(b))):
            token, _expires, failure = plugin._request_token("a", "b")
            result = plugin.verify(CREDS)
        assert token is None, body
        assert failure is not None and failure.status != "valid", (body, failure)
        assert result.status != "valid", (body, result)
    # 10004 明确属于凭据无效；11241 只是无法确认，但都不能判 valid
    with patch("make_client", lambda: FakeCM(TokenClient(
            {"access_token": "tok", "code": 10004}))):
        _token, _expires, failure = plugin._request_token("a", "b")
    assert failure.status == "invalid"


def test_token_blank_is_not_valid():
    """200 + 空白 access_token 不得判 valid（含 strip 后为空）。"""
    class TokenClient:
        def __init__(self, payload):
            self.payload = payload

        def post(self, url, **kwargs):
            return FakeResponse(self.payload)

    for body in (
        {"access_token": "   "},
        {"access_token": ""},
        {"access_token": " ", "code": 0},
    ):
        with patch("make_client", lambda b=body: FakeCM(TokenClient(b))):
            token, _expires, failure = plugin._request_token("a", "b")
            result = plugin.verify(CREDS)
        assert token is None, body
        assert failure is not None and failure.status != "valid", (body, failure)
        assert result.status != "valid", (body, result)


def test_token_success_shapes_still_valid():
    """业务码缺失或整数 0 + 非空白 token 仍判 valid。"""
    class TokenClient:
        def __init__(self, payload):
            self.payload = payload

        def post(self, url, **kwargs):
            return FakeResponse(self.payload)

    for body in (
        {"access_token": "tok", "expires_in": "7200"},
        {"access_token": "tok", "code": 0},
        {"access_token": "tok", "err_code": 0},
    ):
        with patch("make_client", lambda b=body: FakeCM(TokenClient(b))):
            result = plugin.verify(CREDS)
        assert result.status == "valid", (body, result)


def test_token_500_body_redacts_access_token():
    """HTTP 500 正文里的 access_token 不得进入错误消息。"""
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse({"access_token": "SECRET-QQ"}, 500)

    with patch("make_client", lambda: FakeCM(TokenClient())):
        token, _expires, failure = plugin._request_token("a", "b")
    assert token is None and failure.status == "error"
    assert "SECRET" not in failure.message
    assert "***" in failure.message

    # 业务错误 detail 同样脱敏
    class Resp:
        status_code = 500

    message = plugin._api_error(
        Resp(), {"message": 'bad access_token: "SECRET-QQ"'})
    assert "SECRET" not in message and "***" in message


def test_redact_tokens_covers_json_casing_spacing_and_truncation():
    cases = (
        '{"access_token": "SECRET"}',
        '{"access_token":"SECRET"}',
        '{"accessToken" : "SECRET"}',
        '{"ACCESSTOKEN": "SECRET"}',
        '{"access_Token": "SECRET"}',
        "access_token=SECRET&x=1",
        "{'access_token': 'SECRET'}",
        '"access_token": "SECRET',
    )
    for text in cases:
        redacted = plugin._redact_tokens(text)
        assert "SECRET" not in redacted, (text, redacted)
        assert "***" in redacted, (text, redacted)
    plain = '{"code": 0, "message": "ok"}'
    assert plugin._redact_tokens(plain) == plain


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
