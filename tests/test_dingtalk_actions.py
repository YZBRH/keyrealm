"""钉钉插件操作：调用凭据 / 部门列表 / 成员列表 / 群机器人发送。"""
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "dingtalk_plugin_test", ROOT / "plugins" / "im" / "dingtalk" / "plugin.py")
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
    def __init__(self, post_payload=None):
        self.post_payload = post_payload if post_payload is not None else {
            "errcode": 0, "errmsg": "ok"}
        self.posts = []

    def post(self, url, params=None, headers=None, json=None):
        self.posts.append({"url": url, "params": params or {}, "json": json or {}})
        if self.post_payload.get("errcode") not in (None, 0, "0"):
            return FakeResponse(self.post_payload)
        path = url.split("oapi.dingtalk.com", 1)[-1]
        if path == "/topapi/v2/department/listsub":
            return FakeResponse({"errcode": 0, "errmsg": "ok", "result": [
                {"dept_id": 1, "name": "总部", "parent_id": 0},
                {"dept_id": 2, "name": "研发", "parent_id": 1},
            ]})
        if path == "/topapi/v2/user/list":
            return FakeResponse({"errcode": 0, "errmsg": "ok", "result": {
                "has_more": True, "next_cursor": 20, "list": [
                    {"userid": "u1", "name": "李四", "title": "工程师",
                     "job_number": "1001", "active": True},
                ],
            }})
        return FakeResponse(self.post_payload)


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
    app = plugin.actions({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert [a["id"] for a in app] == ["token", "departments", "users"]
    assert plugin.actions({"kind": "app", "app_key": "k"}) == []
    webhook = plugin.actions({"kind": "webhook", "webhook_key": "key"})
    assert [a["id"] for a in webhook] == ["webhook_send"]
    assert webhook[0]["write"] is True
    assert webhook[0]["confirm"]


def test_token_is_masked():
    with patch("_request_token", lambda k, s: ("tok_secret_value", 7200, None)):
        result = plugin._h_token(FakeClient(), "k", "s", {})
    assert result["ok"] is True
    token_row = next(r for r in result["rows"] if r["item"] == "调用凭据")
    assert "tok_secret_value" not in token_row["value"]


def test_departments_and_users():
    client = FakeClient()
    with patch("_request_token", lambda k, s: ("tok", 7200, None)):
        dep = plugin._h_departments(client, "k", "s", {"dept_id": "1"})
        users = plugin._h_users(client, "k", "s", {"dept_id": "2", "size": "10"})
    assert [r["dept_id"] for r in dep["rows"]] == [1, 2]
    assert users["rows"][0]["active"] == "已激活"
    assert users["has_more"] is True
    assert users["rows"][0]["next_cursor"] == "20"
    # token 只经 params 传递，不出现在 URL 里
    assert client.posts[0]["params"]["access_token"] == "tok"
    assert "tok" not in client.posts[0]["url"]


def test_department_error_branch():
    client = FakeClient(post_payload={"errcode": 60003, "errmsg": "部门不存在"})
    with patch("_request_token", lambda k, s: ("tok", 7200, None)):
        result = plugin._h_departments(client, "k", "s", {"dept_id": "999"})
    assert result["ok"] is False
    assert "部门不存在" in result["error"]


def test_permission_subcode_is_concise():
    client = FakeClient(post_payload={
        "errcode": 88,
        "errmsg": "ding talk error[subcode=60011,submsg=应用尚未开通所需的权限]",
    })
    with patch("_request_token", lambda k, s: ("tok", 7200, None)):
        result = plugin._h_departments(client, "k", "s", {})
    assert result["ok"] is False
    assert "60011" in result["error"]
    assert "submsg" not in result["error"]


def test_verify_reuses_token_flow():
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse({"accessToken": "tok", "expireIn": 7200})

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "valid"


def test_users_requires_dept_id_is_optional_defaults():
    # dept_id 有默认值 1，因此空参数不会报错；非法游标才报参数错误
    with patch("_request_token", lambda k, s: ("tok", 7200, None)):
        result = plugin._h_users(FakeClient(), "k", "s", {"cursor": "abc"})
    assert result["ok"] is False
    assert "cursor" in result["error"]


def test_webhook_send_ok_and_error():
    client = FakeClient()
    result = plugin._h_webhook_send(client, "key", {"content": "测试消息"})
    assert result == {"ok": True, "output": "文本消息已发送"}
    assert client.posts[0]["params"]["access_token"] == "key"
    assert "key" not in client.posts[0]["url"]
    assert plugin._h_webhook_send(client, "key", {}) == {"ok": False, "error": "消息内容不能为空"}

    bad = FakeClient(post_payload={"errcode": 300001, "errmsg": "token is not exist"})
    result = plugin._h_webhook_send(bad, "key", {"content": "x"})
    assert result["ok"] is False
    assert "Webhook 凭据无效" in result["error"]


def test_run_action_unknown():
    assert plugin.run_action("nope", {}, {"kind": "app"}) == {"ok": False, "error": "未知操作"}


class _StatusClient:
    """固定返回指定 HTTP 状态与响应体（用于验证「HTTP 状态优先」）。"""

    def __init__(self, payload, status):
        self.payload = payload
        self.status = status
        self.posts = []

    def post(self, url, params=None, headers=None, json=None):
        self.posts.append({"url": url, "params": params or {}, "json": json or {}})
        return FakeResponse(self.payload, self.status)


def test_topapi_non_2xx_with_errcode_zero_is_error():
    """非 2xx 即使 errcode==0 也必须 ok=False。"""
    client = _StatusClient({"errcode": 0, "errmsg": "ok", "result": []}, 500)
    with patch("_request_token", lambda k, s: ("tok", 7200, None)):
        result = plugin._h_departments(client, "k", "s", {})
    assert result["ok"] is False
    assert "500" in result["error"]


def test_webhook_send_non_2xx_with_errcode_zero_is_error():
    """群机器人发送同理：非 2xx 即使 errcode==0 也不能报成功。"""
    client = _StatusClient({"errcode": 0, "errmsg": "ok"}, 502)
    result = plugin._h_webhook_send(client, "key", {"content": "x"})
    assert result["ok"] is False
    assert "502" in result["error"]


def test_webhook_verify_non_2xx_with_errcode_zero_is_error():
    """群机器人 verify 也必须 HTTP 状态优先。"""
    client = _StatusClient({"errcode": 0, "errmsg": "ok"}, 502)
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin._verify_webhook("key")
    assert result.status == "error"
    assert "502" in result.message


def test_webhook_verify_bare_401_403_is_error_not_invalid():
    """钉钉契约是 200 + errcode；裸 401/403 更可能来自 WAF/代理，不能判红。"""
    for status in (401, 403):
        client = _StatusClient({"message": "Forbidden: blocked by WAF"}, status)
        with patch("make_client", lambda c=client: FakeCM(c)):
            result = plugin._verify_webhook("key")
        assert result.status == "error", (status, result)
        assert str(status) in result.message


def test_webhook_verify_200_invalid_errcode_stays_invalid():
    """保留 200 + errcode 的 invalid 语义。"""
    client = FakeClient(post_payload={"errcode": 300001, "errmsg": "token is not exist"})
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin._verify_webhook("key")
    assert result.status == "invalid"
    assert "300001" in result.message


def test_verify_403_waf_is_error_not_invalid():
    """应用态换 token 的裸 403（WAF/代理）不能判 invalid。"""
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse({"message": "Forbidden: blocked by WAF"}, 403)

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "error"
    assert "无法确认" in result.message


def test_verify_401_generic_is_error_not_invalid():
    """应用态 401 但没有明确 appkey/appsecret 无效 → error。"""
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse({"message": "Unauthorized"}, 401)

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "error"
    assert "无法确认" in result.message


def test_verify_403_explicit_invalid_credentials_is_invalid():
    """401/403 只有在响应体明确 appkey/appsecret 无效时才判 invalid。"""
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse(
                {"code": "InvalidAuthentication", "message": "Invalid appKey or appSecret"},
                403)

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "invalid"
    assert "appKey" in result.message


def test_run_action_webhook_uses_client():
    client = FakeClient()
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin.run_action(
            "webhook_send", {"content": "hi"},
            {"kind": "webhook", "webhook_key": "key"})
    assert result["ok"] is True


def test_verify_5xx_with_message_is_error_not_invalid():
    """换 token 的 5xx 即使 JSON 带 message 也只能是 error。"""
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse({"code": "ServerError", "message": "system busy"}, 503)

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "error"
    assert "503" in result.message and "system busy" in result.message


def test_verify_400_invalid_appkey_is_invalid():
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse(
                {"code": "InvalidAuthentication", "message": "Invalid appKey or appSecret"},
                400)

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "invalid"
    assert "appKey" in result.message


def test_verify_400_unrelated_message_is_error():
    """400 但不是 appkey/appsecret 问题（参数 / 网关）→ error。"""
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse(
                {"code": "InvalidParameter", "message": "request parameter invalid"}, 400)

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "error"
    assert "无法确认" in result.message


def test_old_token_endpoint_5xx_is_error():
    """新版端点 404 回退旧版；旧版 5xx 即使 JSON 带 errmsg 也是 error。"""
    class OldClient:
        def post(self, url, **kwargs):
            return FakeResponse({}, 404)

        def get(self, url, **kwargs):
            return FakeResponse({"errcode": 88, "errmsg": "system busy"}, 503)

    with patch("make_client", lambda: FakeCM(OldClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "error"
    assert "503" in result.message


def test_old_token_endpoint_invalid_credentials_is_invalid():
    class OldClient:
        def post(self, url, **kwargs):
            return FakeResponse({}, 404)

        def get(self, url, **kwargs):
            return FakeResponse(
                {"errcode": 40089, "errmsg": "不合法的corpid或corpsecret"}, 200)

    with patch("make_client", lambda: FakeCM(OldClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "invalid"


def test_token_action_shares_error_verdict():
    failure = plugin.VerifyResult(
        status="error", message="无法确认凭证状态 (HTTP 503): system busy")
    with patch("_request_token", lambda k, s: (None, None, failure)):
        result = plugin._h_token(FakeClient(), "k", "s", {})
    assert result["ok"] is False
    assert "无法确认" in result["error"] and "无效" not in result["error"]


def test_webhook_send_actionable_hints():
    """310000 统一表示安全设置拒绝，具体原因由 errmsg 区分。"""
    cases = (
        ("keywords not in content", "关键词"),
        ("sign not match", "加签"),
        ("ip not in whitelist", "IP 白名单"),
        ("rejected by security setting", "安全设置拒绝"),
    )
    for errmsg, needle in cases:
        bad = FakeClient(post_payload={"errcode": 310000, "errmsg": errmsg})
        result = plugin._h_webhook_send(bad, "key", {"content": "x"})
        assert result["ok"] is False and needle in result["error"], (errmsg, result)
    bad = FakeClient(post_payload={"errcode": 310000, "errmsg": "sign not match"})
    result = plugin._h_webhook_send(bad, "key", {"content": "x"})
    assert "不支持加签" in result["error"]
    # 臆造的 310001 / 310002 不再有专门映射
    assert 310001 not in plugin._ACTION_HINTS
    assert 310002 not in plugin._ACTION_HINTS


def test_webhook_action_confirm_mentions_signature_limit():
    action = plugin.actions({"kind": "webhook", "webhook_key": "key"})[0]
    assert "加签" in action["confirm"]
    assert "不支持加签" in action["description"]


def test_webhook_verify_310000_mentions_security_reason():
    """310000 对 token 仍是有效，但提示要按 errmsg 指明具体安全设置。"""
    cases = (
        ("sign not match", "不支持加签"),
        ("keywords not in content", "关键词"),
        ("ip not in whitelist", "IP 白名单"),
        ("rejected by security setting", "安全设置拒绝"),
    )
    for errmsg, needle in cases:
        client = FakeClient(post_payload={"errcode": 310000, "errmsg": errmsg})
        with patch("make_client", lambda: FakeCM(client)):
            result = plugin._verify_webhook("key")
        assert result.status == "valid"
        assert needle in result.message, (errmsg, result.message)


def test_webhook_security_hint_avoids_substring_false_positives():
    """description / design / assign 里的 sign、ip 子串不能误判成加签或 IP 白名单。"""
    for errmsg in (
        "invalid description for this request",
        "design and assignment rejected",
        "signature field missing",
        "invalid parameter ip_addresss",
    ):
        hint = plugin._webhook_security_hint(errmsg)
        assert hint == "消息被机器人安全设置拒绝", (errmsg, hint)


def test_webhook_security_hint_positive_matches():
    cases = (
        ("keywords not in content", "关键词"),
        ("keyword not in content", "关键词"),
        ("消息包含关键词校验失败", "关键词"),
        ("sign not match", "加签"),
        ("签名校验失败", "加签"),
        ("ip not in whitelist", "IP 白名单"),
        ("not in whitelist", "IP 白名单"),
        ("IP 白名单未通过", "IP 白名单"),
    )
    for errmsg, needle in cases:
        hint = plugin._webhook_security_hint(errmsg)
        assert needle in hint, (errmsg, hint)


def test_boolean_errcode_is_not_valid():
    """Python 里 False == 0：布尔 errcode 不能被当成成功。"""
    assert plugin._errcode({"errcode": False}) is None
    assert plugin._errcode({"errcode": True}) is None

    # 群机器人 verify：布尔 errcode 走「无法确认」
    client = FakeClient(post_payload={"errcode": False, "errmsg": "ok"})
    with patch("make_client", lambda: FakeCM(client)):
        result = plugin._verify_webhook("key")
    assert result.status != "valid"
    assert result.status == "error"

    # 群机器人发送：布尔 errcode 不得报发送成功
    assert plugin._h_webhook_send(client, "key", {"content": "x"})["ok"] is False

    # 应用态旧版端点：布尔 errcode + access_token 也不能判有效
    class OldClient:
        def post(self, url, **kwargs):
            return FakeResponse({}, 404)

        def get(self, url, **kwargs):
            return FakeResponse({"errcode": False, "access_token": "tok"})

    with patch("make_client", lambda: FakeCM(OldClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status != "valid"


def test_new_endpoint_errcode_with_token_is_not_valid():
    """新版端点 200 + accessToken，但 errcode 非 0（布尔/字符串/浮点）不得判有效。"""
    class TokenClient:
        def __init__(self, body):
            self.body = body

        def post(self, url, **kwargs):
            return FakeResponse(self.body)

    for body in (
        {"accessToken": "SECRET", "errcode": False},
        {"accessToken": "SECRET", "errcode": True},
        {"accessToken": "SECRET", "errcode": "abc"},
        {"accessToken": "SECRET", "errcode": 1.5},
    ):
        with patch("make_client", lambda b=body: FakeCM(TokenClient(b))):
            result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
        assert result.status != "valid", (body, result)
        assert result.status == "error", (body, result)
        assert "SECRET" not in result.message, (body, result.message)


def test_new_endpoint_errcode_zero_with_token_is_valid():
    """200 + errcode:0 + accessToken → 仍按成功处理。"""
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse({"accessToken": "ok", "errcode": 0})

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "valid"


def test_new_endpoint_no_errcode_with_token_is_valid():
    """正常新版成功形状（无 errcode 键）→ valid。"""
    class TokenClient:
        def post(self, url, **kwargs):
            return FakeResponse({"accessToken": "ok", "expireIn": 7200})

    with patch("make_client", lambda: FakeCM(TokenClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "valid"


def test_redact_tokens_covers_json_casing_spacing_and_truncation():
    """响应正文里的 access_token / accessToken 值统一替换为 ***。"""
    cases = (
        '{"access_token": "SECRET"}',
        '{"access_token":"SECRET"}',
        '{"accessToken" : "SECRET"}',
        '{"ACCESSTOKEN": "SECRET"}',
        '{"access_Token": "SECRET"}',
        "access_token=SECRET&x=1",
        "{'access_token': 'SECRET'}",
        '"access_token": "SECRET',  # body_snippet 截断、无闭合引号
    )
    for text in cases:
        redacted = plugin._redact_tokens(text)
        assert "SECRET" not in redacted, (text, redacted)
        assert "***" in redacted, (text, redacted)
    # 不含该字段的正文不误伤
    plain = '{"errcode": 0, "errmsg": "ok"}'
    assert plugin._redact_tokens(plain) == plain


def test_token_failure_detail_redacts_access_token():
    """_token_failure 的 detail/snippet 也不得回显 token。"""
    result = plugin._token_failure(
        400, {"errmsg": 'bad access_token: "SECRET"'},
        '"access_token":"SECRET"')
    assert result.status == "error"
    assert "SECRET" not in result.message, result.message


def test_old_endpoint_boolean_errcode_redacts_returned_token():
    """旧版 GET /gettoken 200 + 布尔 errcode：error，且不得回显 access_token。"""
    for errcode in (False, True):
        class OldClient:
            def post(self, url, **kwargs):
                return FakeResponse({}, 404)

            def get(self, url, **kwargs):
                return FakeResponse(
                    {"errcode": errcode, "access_token": "old-SECRET-token"})

        with patch("make_client", lambda c=OldClient(): FakeCM(c)):
            result = plugin.verify(
                {"kind": "app", "app_key": "k", "app_secret": "s"})
        assert result.status == "error", (errcode, result)
        assert "old-SECRET-token" not in result.message, (errcode, result.message)
        assert "***" in result.message, (errcode, result.message)


def test_old_endpoint_boolean_errcode_token_action_hides_secret():
    """操作入口（调用凭据）同样不得回显旧版端点返回的 access_token。"""
    class OldClient:
        def post(self, url, **kwargs):
            return FakeResponse({}, 404)

        def get(self, url, **kwargs):
            return FakeResponse(
                {"errcode": False, "access_token": "old-SECRET-token"})

    with patch("make_client", lambda: FakeCM(OldClient())):
        result = plugin.run_action(
            "token", {},
            {"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result["ok"] is False
    assert "old-SECRET-token" not in result["error"], result["error"]


def test_old_endpoint_errcode_zero_with_token_is_valid():
    """旧版端点正常成功形状 errcode:0 + access_token → valid。"""
    class OldClient:
        def post(self, url, **kwargs):
            return FakeResponse({}, 404)

        def get(self, url, **kwargs):
            return FakeResponse(
                {"errcode": 0, "access_token": "ok", "expires_in": 7200})

    with patch("make_client", lambda: FakeCM(OldClient())):
        result = plugin.verify(
            {"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status == "valid"


def test_old_endpoint_non_2xx_with_errcode_zero_and_token_is_not_valid():
    """旧版 403/500 即使 errcode:0 + access_token 也不得判有效。"""
    for status in (403, 500):
        class OldClient:
            def post(self, url, **kwargs):
                return FakeResponse({}, 404)

            def get(self, url, **kwargs):
                return FakeResponse(
                    {"errcode": 0, "access_token": "old-SECRET-token",
                     "expires_in": 7200}, status)

        with patch("make_client", lambda c=OldClient(): FakeCM(c)):
            result = plugin.verify(
                {"kind": "app", "app_key": "k", "app_secret": "s"})
        assert result.status != "valid", (status, result)
        assert result.status == "error", (status, result)
        assert "old-SECRET-token" not in result.message, (status, result.message)


def test_new_endpoint_code_field_with_token_is_not_valid():
    """新版端点 200 + accessToken，但 code 非整数 0（排除 bool）不得判有效。"""
    class TokenClient:
        def __init__(self, body):
            self.body = body

        def post(self, url, **kwargs):
            return FakeResponse(self.body)

    for body in (
        {"accessToken": "tok", "code": "InvalidAuthentication"},
        {"accessToken": "tok", "code": False},
        {"accessToken": "tok", "code": 1},
        {"accessToken": "tok", "code": 1.5},
    ):
        with patch("make_client", lambda b=body: FakeCM(TokenClient(b))):
            result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
        assert result.status != "valid", (body, result)
        assert result.status == "error", (body, result)
        assert "tok" not in result.message, (body, result.message)


def test_new_endpoint_blank_access_token_is_not_valid():
    """新版端点 accessToken strip 后为空不得判有效。"""
    class TokenClient:
        def __init__(self, body):
            self.body = body

        def post(self, url, **kwargs):
            return FakeResponse(self.body)

    for body in (
        {"accessToken": "   "},
        {"accessToken": ""},
        {"accessToken": "  ", "errcode": 0},
    ):
        with patch("make_client", lambda b=body: FakeCM(TokenClient(b))):
            result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
        assert result.status != "valid", (body, result)


def test_old_endpoint_blank_access_token_is_not_valid():
    """旧版端点 access_token strip 后为空不得判有效。"""
    class OldClient:
        def post(self, url, **kwargs):
            return FakeResponse({}, 404)

        def get(self, url, **kwargs):
            return FakeResponse({"errcode": 0, "access_token": "   "})

    with patch("make_client", lambda: FakeCM(OldClient())):
        result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
    assert result.status != "valid"


def test_new_endpoint_code_zero_with_token_is_valid():
    """code 为整数 0（或缺失）时保持 valid 语义。"""
    class TokenClient:
        def __init__(self, body):
            self.body = body

        def post(self, url, **kwargs):
            return FakeResponse(self.body)

    for body in (
        {"accessToken": "tok", "code": 0},
        {"accessToken": "tok", "expireIn": 7200},
    ):
        with patch("make_client", lambda b=body: FakeCM(TokenClient(b))):
            result = plugin.verify({"kind": "app", "app_key": "k", "app_secret": "s"})
        assert result.status == "valid", (body, result)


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
