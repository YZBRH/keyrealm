"""飞书插件：布尔业务码 / 验证成功形状 / 错误消息不泄露凭据。"""
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "feishu_plugin_test", ROOT / "plugins" / "im" / "feishu" / "plugin.py")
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
    """按调用方式返回固定响应；记录请求，便于断言凭据去向。"""

    def __init__(self, post_payload=None, post_status=200, get_payload=None,
                 post_exc=None, get_status=200):
        if post_payload is None:
            post_payload = {"code": 0, "msg": "ok"}
        self.post_payload = post_payload
        self.post_status = post_status
        self.get_payload = get_payload
        self.get_status = get_status
        self.post_exc = post_exc
        self.posts = []
        self.gets = []

    def post(self, url, headers=None, json=None, **kwargs):
        self.posts.append({"url": url, "headers": headers or {},
                           "json": json or {}})
        if self.post_exc is not None:
            raise self.post_exc
        return FakeResponse(self.post_payload, self.post_status)

    def get(self, url, headers=None, params=None, **kwargs):
        self.gets.append({"url": url, "headers": headers or {},
                          "params": params or {}})
        payload = self.get_payload if self.get_payload is not None else {}
        return FakeResponse(payload, self.get_status)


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


def fresh_cache():
    """token 按 app_id 模块级缓存，测试之间必须清掉。"""
    plugin._TOKEN_CACHE.clear()


def test_code_ok_rejects_booleans():
    # Python 里 False == 0，布尔业务码不能当成功
    assert plugin._code_ok({"code": False}) is False
    assert plugin._code_ok({"code": True}) is False
    # 真实成功码：整数 0 / 字符串 "0"
    assert plugin._code_ok({"code": 0}) is True
    assert plugin._code_ok({"code": "0"}) is True
    # 其它形状不算成功
    assert plugin._code_ok({"code": "false"}) is False
    assert plugin._code_ok({"code": 0.0}) is False
    assert plugin._code_ok({}) is False
    assert plugin._code_ok(None) is False


def test_verify_bool_code_is_not_valid():
    """HTTP 200 + {"code": false/true} 即使带 tenant_access_token 也不能判 valid，
    且错误消息不得回显响应里的 token。"""
    for code in (False, True):
        fresh_cache()
        client = FakeClient(
            post_payload={"code": code, "tenant_access_token": "SECRET"})
        with patch("make_client", lambda c=client: FakeCM(c)):
            result = plugin.verify({"app_id": "cli_bool", "app_secret": "s"})
        assert result.status == "error", (code, result)
        assert result.message == "HTTP 200 但业务码类型无法识别，无法确认凭证状态", (
            code, result.message)
        assert "SECRET" not in result.message, (code, result.message)


def test_verify_unrecognized_code_types_do_not_echo_token():
    """浮点 / None / 非对象正文同样走「无法确认」，都不回显 token。"""
    for payload in (
        {"code": 0.0, "tenant_access_token": "SECRET"},
        {"tenant_access_token": "SECRET"},
        ["SECRET"],
    ):
        fresh_cache()
        client = FakeClient(post_payload=payload)
        with patch("make_client", lambda c=client: FakeCM(c)):
            result = plugin.verify({"app_id": "cli_odd", "app_secret": "s"})
        assert result.status == "error", (payload, result)
        assert "SECRET" not in result.message, (payload, result.message)


def test_unconfirmed_non_200_redacts_token_in_body():
    """非 200 且无业务码时保留正文诊断，但 token 字段要打码。"""
    fresh_cache()
    client = FakeClient(
        post_payload={"tenant_access_token": "SECRET", "msg": "system busy"},
        post_status=503,
    )
    with patch("make_client", lambda c=client: FakeCM(c)):
        result = plugin.verify({"app_id": "cli_503", "app_secret": "s"})
    assert result.status == "error", result
    assert "503" in result.message, result.message
    assert "SECRET" not in result.message, result.message


def test_tenant_token_bool_code_not_accepted():
    """布尔码换 token：拿不到 token，且错误里不回显响应里的 token。"""
    fresh_cache()
    client = FakeClient(
        post_payload={"code": False, "tenant_access_token": "tok-from-body"})
    with patch("make_client", lambda: FakeCM(client)):
        token, error = plugin._tenant_token(
            {"app_id": "cli_t", "app_secret": "s"})
    assert token is None
    assert error
    assert "tok-from-body" not in error
    assert "cli_t" not in plugin._TOKEN_CACHE


def test_verify_success_shape_is_valid():
    """按插件实际成功形状：code=0 + tenant_access_token + expire。"""
    fresh_cache()
    client = FakeClient(post_payload={
        "code": 0,
        "msg": "ok",
        "tenant_access_token": "t-abc",
        "expire": 7200,
    })
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin.verify({"app_id": "cli_ok", "app_secret": "secret-ok"})
    assert result.status == "valid", result
    assert "凭证有效" in result.message
    # 成功后 token 入缓存，后续操作无需再换；键是 (app_id, sha256(secret))
    key = plugin._cache_key("cli_ok", "secret-ok")
    assert plugin._TOKEN_CACHE.get(key) is not None
    cached_token, cached_expire = plugin._TOKEN_CACHE[key]
    assert cached_token == "t-abc"
    assert cached_expire > 0


def test_verify_string_zero_is_valid():
    """插件同时接受字符串 "0" 作为成功码。"""
    fresh_cache()
    client = FakeClient(post_payload={
        "code": "0", "tenant_access_token": "t-str", "expire": 7200})
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin.verify({"app_id": "cli_str", "app_secret": "s"})
    assert result.status == "valid", result


def test_verify_invalid_business_code_is_invalid():
    fresh_cache()
    client = FakeClient(
        post_payload={"code": 10003, "msg": "app_id not found"})
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin.verify({"app_id": "cli_bad", "app_secret": "s"})
    assert result.status == "invalid", result
    assert "app_id not found" in result.message


def test_verify_http_503_with_business_error_is_error():
    """非 2xx 优先于业务码：503 + code 10003 仍判 error，不能据此判 invalid。"""
    fresh_cache()
    client = FakeClient(
        post_payload={"code": 10003, "message": "bad tenant_access_token: SECRET-503"},
        post_status=503,
    )
    with patch("make_client", lambda c=client: FakeCM(c)):
        result = plugin.verify({"app_id": "cli_503_biz", "app_secret": "s"})
    assert result.status == "error", result
    assert "503" in result.message, result.message
    assert "SECRET-503" not in result.message, result.message


def test_verify_invalid_detail_redacts_token():
    """2xx + 业务错误码时 detail 里的 token 必须打码后才进消息。"""
    fresh_cache()
    client = FakeClient(
        post_payload={
            "code": 10003,
            "message": 'bad tenant_access_token: "SECRET-DETAIL"',
        },
    )
    with patch("make_client", lambda c=client: FakeCM(c)):
        result = plugin.verify({"app_id": "cli_detail", "app_secret": "s"})
    assert result.status == "invalid", result
    assert "SECRET-DETAIL" not in result.message, result.message
    assert "***" in result.message, result.message


def test_verify_error_messages_do_not_echo_secret():
    """本地生成的错误消息不能带出提交的 app_secret。"""
    secret = "SUPER-SECRET-VALUE-123"
    fresh_cache()

    # 业务错误码（invalid）
    client = FakeClient(
        post_payload={"code": 10003, "msg": "app_id not found"})
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin.verify({"app_id": "cli_x", "app_secret": secret})
    assert result.status == "invalid"
    assert secret not in result.message

    # 无法确认（HTTP 5xx + 无业务码）
    fresh_cache()
    client2 = FakeClient(post_payload={"msg": "system busy"}, post_status=503)
    with patch("make_client", lambda: FakeCM(client2)):
        result2 = plugin.verify({"app_id": "cli_x", "app_secret": secret})
    assert result2.status == "error"
    assert secret not in result2.message
    assert "503" in result2.message

    # 换 token 失败（业务错误 / 网络异常）
    fresh_cache()
    client3 = FakeClient(
        post_payload={"code": 10003, "msg": "app_id not found"})
    with patch("make_client", lambda: FakeCM(client3)):
        token, error = plugin._tenant_token(
            {"app_id": "cli_x", "app_secret": secret})
    assert token is None and error
    assert secret not in error

    fresh_cache()
    client4 = FakeClient(post_exc=RuntimeError("boom"))
    with patch("make_client", lambda: FakeCM(client4)):
        token, error = plugin._tenant_token(
            {"app_id": "cli_x", "app_secret": secret})
    assert token is None and error
    assert secret not in error

    # app_secret 只放在 JSON body，不进 URL
    assert secret not in client.posts[0]["url"]
    assert client.posts[0]["json"]["app_secret"] == secret


def test_action_error_does_not_echo_access_token():
    """操作失败消息不能回显 bearer token；token 只走 Authorization 头。"""
    fresh_cache()
    access_token = "ACCESS-TOKEN-SECRET"
    client = FakeClient(
        post_payload={"code": 0, "tenant_access_token": access_token,
                      "expire": 7200},
        get_payload={"code": 99991663, "msg": "tenant access token invalid"},
    )
    app_secret = "SECRET-FOR-ACTION"
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin.run_action(
            "list_chats", {},
            {"app_id": "cli_action", "app_secret": app_secret})
    assert result["ok"] is False, result
    assert access_token not in result["error"]
    assert app_secret not in result["error"]
    assert client.gets[0]["headers"]["Authorization"] == f"Bearer {access_token}"
    assert access_token not in client.gets[0]["url"]


def test_verify_http_error_with_code_zero_is_error():
    """HTTP 503 + {"code":0} 不能判 valid：成功需 2xx + code 0 + token。"""
    fresh_cache()
    client = FakeClient(
        post_payload={"code": 0, "msg": "ok", "tenant_access_token": "tok-503"},
        post_status=503,
    )
    with patch("make_client", lambda c=client: FakeCM(c)):
        result = plugin.verify({"app_id": "cli_503ok", "app_secret": "s"})
    assert result.status == "error", result
    assert "503" in result.message, result.message
    assert "tok-503" not in result.message, result.message
    assert "cli_503ok" not in plugin._TOKEN_CACHE


def test_verify_code_zero_without_token_is_error():
    """HTTP 200 + code 0 但缺 tenant_access_token：不能判 valid。"""
    fresh_cache()
    client = FakeClient(post_payload={"code": 0, "msg": "ok"})
    with patch("make_client", lambda c=client: FakeCM(c)):
        result = plugin.verify({"app_id": "cli_notoken", "app_secret": "s"})
    assert result.status == "error", result
    assert "tenant_access_token" in result.message, result.message
    assert "cli_notoken" not in plugin._TOKEN_CACHE


def test_tenant_token_requires_2xx_and_nonempty_token():
    """换 token：503 + code 0、200 + code 0 无 token 都返回错误，不返回空 token。"""
    fresh_cache()
    client = FakeClient(
        post_payload={"code": 0, "tenant_access_token": "tok-503"},
        post_status=503,
    )
    with patch("make_client", lambda: FakeCM(client)):
        token, error = plugin._tenant_token(
            {"app_id": "cli_t503", "app_secret": "s"})
    assert token is None and error
    assert "tok-503" not in error
    assert "cli_t503" not in plugin._TOKEN_CACHE

    fresh_cache()
    client2 = FakeClient(post_payload={"code": 0})
    with patch("make_client", lambda: FakeCM(client2)):
        token, error = plugin._tenant_token(
            {"app_id": "cli_tnone", "app_secret": "s"})
    assert token is None and error
    assert "cli_tnone" not in plugin._TOKEN_CACHE


def test_redact_secrets_covers_dingtalk_variants():
    """脱敏覆盖大小写、双/单引号、查询串、以及被截断的无闭合引号值。"""
    samples = (
        ('{"Tenant_Access_Token": "SEC-UPPER"}', "SEC-UPPER"),
        ("{'access_token': 'SEC-SINGLE'}", "SEC-SINGLE"),
        ("tenant_access_token=SEC-QUERY&app_id=x", "SEC-QUERY"),
        ("https://x/?ACCESS_TOKEN=SEC-Q2&foo=1", "SEC-Q2"),
        ('{"tenant_access_token": "SEC-TRUNC', "SEC-TRUNC"),
        ("{'tenant_access_token': 'SEC-TRUNC-SINGLE", "SEC-TRUNC-SINGLE"),
        # app_access_token（/app_access_token/internal 的成功响应字段）
        ('{"app_access_token": "SEC-APP"}', "SEC-APP"),
        ("{'app_access_token': 'SEC-APP-SINGLE'}", "SEC-APP-SINGLE"),
        ("app_access_token=SEC-APP-QUERY&app_id=x", "SEC-APP-QUERY"),
        ('{"app_access_token": "SEC-APP-TRUNC', "SEC-APP-TRUNC"),
        ("{'app_access_token': 'SEC-APP-TRUNC-SINGLE", "SEC-APP-TRUNC-SINGLE"),
        # 其它常见 access_token 变体
        ('{"user_access_token": "SEC-USER"}', "SEC-USER"),
        ("USER_ACCESS_TOKEN='SEC-USER-QUERY'&x=1", "SEC-USER-QUERY"),
    )
    for raw, secret in samples:
        redacted = plugin._redact_secrets(raw)
        assert secret not in redacted, (raw, redacted)
        assert "***" in redacted, (raw, redacted)


def test_action_handlers_reject_non_2xx_success_shape():
    """每个操作 handler 在 HTTP 500 + 成功形状正文时都必须 ok:false。"""
    cases = [
        ("app_info", {}, {"code": 0, "data": {"app": {"app_name": "x", "app_id": "cli"}}}),
        ("bot_info", {}, {"code": 0, "bot": {"app_name": "bot", "open_id": "ou_x"}}),
        ("user_detail", {"open_id": "ou_x"},
         {"code": 0, "data": {"user": {"name": "u", "open_id": "ou_x"}}}),
        ("list_chats", {}, {"code": 0, "data": {"items": [{"name": "g", "chat_id": "c"}]}}),
        ("list_wikis", {}, {"code": 0, "data": {"items": [{"name": "w", "space_id": "s"}]}}),
        ("list_docs", {}, {"code": 0, "data": {"files": [{"name": "d", "token": "t"}]}}),
    ]
    for action_id, params, payload in cases:
        fresh_cache()
        client = FakeClient(
            post_payload={"code": 0, "tenant_access_token": "tok-ok", "expire": 7200},
            get_payload=payload,
            get_status=500,
        )
        with patch("make_client", lambda c=client: FakeCM(c)):
            result = plugin.run_action(
                action_id, params, {"app_id": "cli_500", "app_secret": "s"})
        assert result["ok"] is False, (action_id, result)
        assert "HTTP 500" in result["error"], (action_id, result)
        assert "tok-ok" not in result["error"], (action_id, result)


def test_fail_checks_http_status_before_success_body():
    """_fail 自身也必须先看 HTTP 状态，500 + code 0 不得被当成业务错误放行。"""
    class Resp:
        status_code = 500

        def json(self):
            return {"code": 0, "msg": "ok"}

    result = plugin._fail({"code": 0, "msg": "ok"}, Resp())
    assert result["ok"] is False
    assert "HTTP 500" in result["error"]


def test_token_cache_key_includes_secret_hash():
    """缓存键含 secret 摘要：同 app_id 换错 secret 不得命中旧 token。"""
    fresh_cache()
    good_data = {"app_id": "cli_same", "app_secret": "good-secret"}
    good_client = FakeClient(
        post_payload={"code": 0, "tenant_access_token": "tok-good", "expire": 7200})
    with patch("make_client", lambda c=good_client: FakeCM(c)):
        token, error = plugin._tenant_token(good_data)
    assert token == "tok-good" and not error
    key = plugin._cache_key("cli_same", "good-secret")
    assert key in plugin._TOKEN_CACHE
    # 明文 secret 不落缓存
    assert "good-secret" not in repr(plugin._TOKEN_CACHE)

    bad_client = FakeClient(
        post_payload={"code": 10003, "msg": "app_id/secret mismatch"})
    with patch("make_client", lambda c=bad_client: FakeCM(c)):
        token2, error2 = plugin._tenant_token(
            {"app_id": "cli_same", "app_secret": "wrong-secret"})
    assert token2 is None and error2
    # 没有命中旧 token，必须重新请求一次
    assert len(bad_client.posts) == 1
    assert plugin._cache_key("cli_same", "wrong-secret") not in plugin._TOKEN_CACHE


def test_verify_wrong_secret_after_good_cache_is_not_valid():
    """good secret 缓存后，同一 app_id 的 wrong secret 不得判 valid。"""
    fresh_cache()
    good_client = FakeClient(
        post_payload={"code": 0, "tenant_access_token": "tok-good", "expire": 7200})
    with patch("make_client", lambda c=good_client: FakeCM(c)):
        good = plugin.verify({"app_id": "cli_verify", "app_secret": "good-secret"})
    assert good.status == "valid", good

    bad_client = FakeClient(
        post_payload={"code": 10003, "message": "app_id/secret mismatch"})
    with patch("make_client", lambda c=bad_client: FakeCM(c)):
        bad = plugin.verify({"app_id": "cli_verify", "app_secret": "wrong-secret"})
    assert bad.status != "valid", bad
    assert len(bad_client.posts) == 1
    assert plugin._cache_key("cli_verify", "wrong-secret") not in plugin._TOKEN_CACHE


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
