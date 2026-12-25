"""TikHub 插件单测：verify 的 valid / invalid / restricted / error 分支与只读操作。"""
import importlib.util
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "api" / "tikhub" / "plugin.py"
spec = importlib.util.spec_from_file_location(
    "tikhub_plugin_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

_NOT_JSON = object()


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self._payload = payload
        self.status_code = status
        if text is not None:
            self.text = text
        elif payload is _NOT_JSON:
            self.text = "upstream returned non-JSON body"
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is _NOT_JSON:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None, params=None):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        for key, resp in self.responses.items():
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return FakeResponse({"detail": "not found"}, status=404)


def with_client(client, fn):
    original = plugin.make_client
    plugin.make_client = lambda: client
    try:
        return fn()
    finally:
        plugin.make_client = original


def _verify(payload=None, status=200, text=None, data=None, exc=None):
    response = exc if exc is not None else FakeResponse(payload, status=status, text=text)
    client = FakeClient({"get_user_info": response})
    result = with_client(client, lambda: plugin.verify(data or {"api_key": "k-secret"}))
    return result, client


# 官方真实 401 响应形状：detail 内同时给英文 message 与中文 message_zh。
REAL_401 = {
    "detail": {
        "message": "Invalid API token. Please check your API token and try again.",
        "message_zh": "无效的API令牌",
    }
}


# ── verify ──────────────────────────────────────────────

def test_verify_valid_with_balance_and_email():
    result, client = _verify({
        "code": 200,
        "api_key_data": {"api_key_name": "dev", "api_key_status": 1},
        "user_data": {"balance": 12.5, "email": "a@b.com",
                      "email_verified": True, "account_disabled": False, "is_active": True},
    })
    assert result.status == "valid", result
    assert result.account_info == {"balance": 12.5, "currency": "USD", "email": "a@b.com"}
    call = client.calls[0]
    assert call["url"].endswith("/api/v1/tikhub/user/get_user_info")
    assert call["headers"]["Authorization"] == "Bearer k-secret"


def test_verify_valid_custom_base_url():
    result, client = _verify(
        {"code": 200, "user_data": {"balance": 0}},
        data={"api_key": "k-secret", "base_url": "https://api.tikhub.dev/"},
    )
    assert result.status == "valid"
    assert client.calls[0]["url"] == "https://api.tikhub.dev/api/v1/tikhub/user/get_user_info"


def test_verify_http_401_invalid_real_response_shape():
    result, _ = _verify(REAL_401, status=401)
    assert result.status == "invalid", result
    assert "401" in result.message
    assert "k-secret" not in result.message


def test_verify_http_401_invalid_chinese_and_expired_phrases():
    for payload in (
        {"detail": {"message_zh": "无效的API令牌"}},
        {"detail": {"message": "API token has expired"}},
        {"detail": {"message": "Invalid API Token"}},
    ):
        result, _ = _verify(payload, status=401)
        assert result.status == "invalid", (payload, result.status)


def test_verify_http_403_permission_restricted():
    result, _ = _verify({"detail": "Forbidden: missing scope"}, status=403)
    assert result.status == "restricted", result


def test_verify_http_403_invalid_key_is_invalid():
    result, _ = _verify({"detail": "Invalid API key"}, status=403)
    assert result.status == "invalid", result


def test_verify_http_403_permission_semantics_wins_over_invalid_phrase():
    """同时含 invalid 短语与权限/作用域语义时权限优先判 restricted，避免假红。"""
    for payload in (
        {"msg": "token is invalid or insufficient scope"},
        {"detail": {"message": "Invalid token: missing required scope"}},
    ):
        result, _ = _verify(payload, status=403)
        assert result.status == "restricted", (payload, result.status)


def test_action_user_info_403_permission_semantics_wins_over_invalid_phrase():
    """操作层与 verify 同口径：权限语义优先于 invalid 短语。"""
    client = FakeClient({"get_user_info": FakeResponse(
        {"msg": "token is invalid or insufficient scope"}, status=403)})
    result = with_client(
        client, lambda: plugin.run_action("user_info", {}, {"api_key": "k-secret"}))
    assert result["ok"] is False
    assert "权限不足" in result["error"]

    # 无权限语义时，精确 invalid 短语仍判「API Key 无效」。
    client = FakeClient({"get_user_info": FakeResponse(
        {"detail": "Invalid API key"}, status=403)})
    result = with_client(
        client, lambda: plugin.run_action("user_info", {}, {"api_key": "k-secret"}))
    assert result["ok"] is False
    assert "无效" in result["error"]


def test_http_403_json_without_evidence_is_error():
    """403 有 JSON 错误体但未给出权限或密钥失效证据时，不得兜底 restricted。"""
    result, _ = _verify(
        {"code": 9999, "message": "unexpected upstream failure"}, status=403)
    assert result.status == "error", result
    assert "403" in result.message
    assert "证据" in result.message


def test_action_user_info_403_json_without_evidence_is_error():
    client = FakeClient({"get_user_info": FakeResponse(
        {"code": 9999, "message": "unexpected upstream failure"}, status=403)})
    result = with_client(
        client, lambda: plugin.run_action("user_info", {}, {"api_key": "k-secret"}))
    assert result["ok"] is False, result
    assert "403" in result["error"]
    assert "证据" in result["error"]


def test_verify_http_403_non_json_or_empty_body_is_error():
    # 403 只有在带 JSON 错误字段时才可能是「已认证但权限不足」；
    # HTML / 空体 / 非 JSON 可能是 WAF / 门户拦截，判 error。
    for payload in (_NOT_JSON, {}, []):
        result, _ = _verify(payload, status=403)
        assert result.status == "error", (payload, result.status)
        assert "403" in result.message


def test_verify_http_401_without_clear_evidence_is_error():
    result, _ = _verify({"detail": "something odd"}, status=401)
    assert result.status == "error", result


def test_verify_http_401_html_or_empty_body_is_error():
    # 401 与 403 同口径：HTML / 空体 / 非 JSON 即使正文出现 forbidden/access denied，
    # 也可能是 WAF / 门户拦截，判 error 而不是 restricted。
    cases = (
        (_NOT_JSON, "<html><body>401 Forbidden: Access Denied</body></html>"),
        (_NOT_JSON, ""),
        (_NOT_JSON, None),
        ({}, None),
    )
    for payload, text in cases:
        result, _ = _verify(payload, status=401, text=text)
        assert result.status == "error", (payload, text, result.status)
        assert "401" in result.message


def test_verify_http_401_json_key_names_are_not_evidence():
    # 键名不是响应内容：{"permission": false} 不能因为键叫 permission 就判 restricted。
    for payload in (
        {"permission": False},
        {"permission": False, "scope": "user"},
    ):
        result, _ = _verify(payload, status=401)
        assert result.status == "error", (payload, result.status)


def test_action_user_info_401_html_or_empty_body_is_error():
    # 操作层 401 同样要求 JSON 错误证据；空体 / HTML 只能报无法确认。
    for text in ("<html>401 Forbidden</html>", ""):
        client = FakeClient({"get_user_info": FakeResponse(
            _NOT_JSON, status=401, text=text)})
        result = with_client(
            client, lambda: plugin.run_action("user_info", {}, {"api_key": "k-secret"}))
        assert result["ok"] is False, (text, result)
        assert "401" in result["error"]
        assert "JSON" in result["error"]


def test_verify_http_401_permission_semantics_is_restricted():
    # 401 的响应体若在讲权限/作用域，而不是「Key 无效/过期」，判 restricted，
    # 不得误判 invalid。
    for payload in (
        {"detail": {"message": "Permission denied: this token lacks the required scope"}},
        {"detail": {"message_zh": "当前令牌无权访问该接口"}},
        {"detail": {"message": "Invalid token scope"}},
    ):
        result, _ = _verify(payload, status=401)
        assert result.status == "restricted", (payload, result.status)


def test_verify_http_402_insufficient_balance_is_valid():
    result, _ = _verify(
        {"detail": {"message": "Insufficient balance, please recharge."}}, status=402)
    assert result.status == "valid", result
    assert "欠费" in result.message or "余额不足" in result.message


def test_verify_business_code_402_insufficient_balance_is_valid():
    result, _ = _verify({"code": 402, "message_zh": "余额不足"}, status=200)
    assert result.status == "valid", result
    assert "余额不足" in result.message


def test_verify_http_429_is_error():
    result, _ = _verify({"detail": "Too Many Requests"}, status=429)
    assert result.status == "error", result
    assert "429" in result.message


def test_verify_network_exception_is_error():
    for exc in (httpx.ConnectError("boom"), httpx.ReadTimeout("slow")):
        result, _ = _verify(exc=exc)
        assert result.status == "error", (exc, result.status)
        assert "k-secret" not in result.message


def test_verify_business_code_401_invalid():
    result, _ = _verify({"code": 401, "message": "Invalid token"}, status=200)
    assert result.status == "invalid", result


def test_verify_business_code_403_restricted():
    result, _ = _verify({"code": 403, "message": "not allowed"}, status=200)
    assert result.status == "restricted", result


def test_verify_business_code_error():
    result, _ = _verify({"code": 500, "message": "internal error"}, status=200)
    assert result.status == "error", result


def test_verify_missing_business_code_is_error():
    result, _ = _verify({"data": "x"}, status=200)
    assert result.status == "error", result


def test_verify_non_json_body_is_error():
    result, _ = _verify(_NOT_JSON, status=200)
    assert result.status == "error", result


def test_verify_server_error():
    result, _ = _verify({"detail": "bad gateway"}, status=502, text="Bad Gateway")
    assert result.status == "error", result


def test_verify_empty_key_does_not_network():
    def explode():
        raise AssertionError("不应发起请求")

    original = plugin.make_client
    plugin.make_client = explode
    try:
        result = plugin.verify({"api_key": "   "})
    finally:
        plugin.make_client = original
    assert result.status == "invalid"


def test_verify_account_disabled_message():
    result, _ = _verify({
        "code": 200,
        "user_data": {"balance": 1, "account_disabled": True, "is_active": False},
    })
    assert result.status == "valid"
    assert "停用" in result.message


def test_validate():
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"api_key": ""})
    assert plugin.validate({"api_key": "k", "base_url": "ftp://x"})
    assert plugin.validate({"api_key": "k", "base_url": "https://api.tikhub.io"}) == []


def test_manifest_drops_official_unrecommended_dev_preset():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    base = next(f for f in manifest["fields"] if f["key"] == "base_url")
    presets = [p["value"] for p in base["presets"]]
    assert "https://api.tikhub.io" in presets
    assert "https://api.tikhub.dev" not in presets


# ── actions ─────────────────────────────────────────────

def test_actions_requires_key_and_declares_billing():
    assert plugin.actions({}) == []
    acts = plugin.actions({"api_key": "k"})
    assert [a["id"] for a in acts] == ["user_info", "video_detail"]
    assert all("费" in a["description"] for a in acts)
    assert "计费" in acts[1]["description"]


def test_action_user_info_outputs_balance_without_secret():
    client = FakeClient({"get_user_info": FakeResponse({
        "code": 200,
        "api_key_data": {
            "api_key_name": "dev", "api_key_status": 1,
            "api_key_scopes": ["/api/v1/tikhub/user/"],
            "created_at": "2024-05-22T06:07:12", "expires_at": None,
        },
        "user_data": {"email": "a@b.com", "email_verified": True,
                      "balance": 12.5, "free_credit": 1, "is_active": True,
                      "account_disabled": False},
    })})
    result = with_client(
        client, lambda: plugin.run_action("user_info", {}, {"api_key": "k-secret"}))
    assert result["ok"] is True, result
    assert "余额：12.50 USD" in result["output"]
    assert "过期时间：永不过期" in result["output"]
    assert "账户状态：正常" in result["output"] and "（已验证）" in result["output"]
    assert "作用域：/api/v1/tikhub/user/" in result["output"]
    assert "k-secret" not in result["output"]


def test_user_info_only_reports_explicit_states():
    for fields in ({}, {"is_active": 1, "account_disabled": 0, "email_verified": "false"}):
        output = plugin._format_user_info({
            "api_key_data": {"api_key_name": "dev"},
            "user_data": {"email": "a@b.com", **fields},
        })
        assert "过期时间" not in output and "账户状态" not in output
        assert "邮箱：a@b.com" in output and "验证" not in output
    for fields in ({"is_active": False}, {"account_disabled": True, "is_active": True}):
        output = plugin._format_user_info({"user_data": {
            "email": "a@b.com", "email_verified": False, **fields}})
        assert "账户状态：已停用" in output and "（未验证）" in output


def test_verify_free_credit_separate_from_balance():
    for value, expected in ((0, "0.00 USD"), ("3.50", "3.50 USD")):
        result, _ = _verify({"code": 200, "user_data": {"balance": "12.5", "free_credit": value}})
        assert result.account_info == {"balance": 12.5, "currency": "USD", "免费额度": expected}
    for value in (None, True, False, "NaN", "Infinity", float("-inf"), 10**400, "bad"):
        result, _ = _verify({"code": 200, "user_data": {"balance": 12.5, "free_credit": value}})
        assert result.account_info == {"balance": 12.5, "currency": "USD"}


def test_action_user_info_auth_error():
    client = FakeClient({"get_user_info": FakeResponse(
        {"detail": "Invalid API key"}, status=401)})
    result = with_client(
        client, lambda: plugin.run_action("user_info", {}, {"api_key": "k-secret"}))
    assert result["ok"] is False
    assert "无效" in result["error"]


def test_action_user_info_business_error():
    client = FakeClient({"get_user_info": FakeResponse(
        {"code": 402, "message_zh": "余额不足"}, status=200)})
    result = with_client(
        client, lambda: plugin.run_action("user_info", {}, {"api_key": "k-secret"}))
    assert result["ok"] is False
    assert "余额不足" in result["error"]


def test_action_video_by_aweme_id():
    payload = {
        "code": 200,
        "data": {"aweme_detail": {
            "aweme_id": "7350810998023949599",
            "desc": "hello world",
            "author": {"nickname": "NASA", "unique_id": "nasa"},
            "statistics": {"play_count": 1000, "digg_count": 20,
                           "comment_count": 3, "share_count": 4},
        }},
    }
    client = FakeClient({"fetch_one_video": FakeResponse(payload)})
    result = with_client(
        client,
        lambda: plugin.run_action("video_detail", {"target": "7350810998023949599"},
                                  {"api_key": "k-secret"}))
    assert result["ok"] is True, result
    assert "作品 ID：7350810998023949599" in result["output"]
    assert "作者：NASA（@nasa）" in result["output"]
    assert "点赞：20" in result["output"]
    call = client.calls[0]
    assert call["url"].endswith("/api/v1/tiktok/app/v3/fetch_one_video")
    assert call["params"] == {"aweme_id": "7350810998023949599"}


def test_action_video_by_share_url():
    payload = {"code": 200, "data": {"aweme_detail": {"aweme_id": "1", "statistics": {}}}}
    client = FakeClient({"fetch_one_video_by_share_url": FakeResponse(payload)})
    result = with_client(
        client,
        lambda: plugin.run_action(
            "video_detail", {"target": "https://www.tiktok.com/t/ZTFNEj8Hk/"},
            {"api_key": "k-secret"}))
    assert result["ok"] is True, result
    call = client.calls[0]
    assert call["url"].endswith("/api/v1/tiktok/app/v3/fetch_one_video_by_share_url")
    assert call["params"] == {"share_url": "https://www.tiktok.com/t/ZTFNEj8Hk/"}


def test_action_video_data_as_json_string():
    inner = json.dumps({"aweme_detail": {"aweme_id": "42", "desc": "x",
                                        "statistics": {"digg_count": 7}}})
    client = FakeClient({"fetch_one_video": FakeResponse({"code": 200, "data": inner})})
    result = with_client(
        client,
        lambda: plugin.run_action("video_detail", {"target": "42"}, {"api_key": "k"}))
    assert result["ok"] is True, result
    assert "作品 ID：42" in result["output"]
    assert "点赞：7" in result["output"]


def test_action_video_business_error():
    client = FakeClient({"fetch_one_video": FakeResponse(
        {"code": 500, "message": "upstream failed"}, status=200)})
    result = with_client(
        client,
        lambda: plugin.run_action("video_detail", {"target": "42"}, {"api_key": "k"}))
    assert result["ok"] is False
    assert "upstream failed" in result["error"]


def test_action_video_http_error():
    client = FakeClient({"fetch_one_video": FakeResponse(
        {"detail": "boom"}, status=500)})
    result = with_client(
        client,
        lambda: plugin.run_action("video_detail", {"target": "42"}, {"api_key": "k"}))
    assert result["ok"] is False
    assert "HTTP 500" in result["error"]


def test_action_video_without_aweme_field():
    client = FakeClient({"fetch_one_video": FakeResponse(
        {"code": 200, "data": {"filter_detail": "video removed"}})})
    result = with_client(
        client,
        lambda: plugin.run_action("video_detail", {"target": "42"}, {"api_key": "k"}))
    assert result["ok"] is True
    assert "没有可展示的作品字段" in result["output"]


def test_action_requires_target_and_key():
    client = FakeClient({})
    result = with_client(
        client, lambda: plugin.run_action("video_detail", {}, {"api_key": "k"}))
    assert result["ok"] is False
    assert "作品 ID" in result["error"]
    result = with_client(
        client, lambda: plugin.run_action("user_info", {}, {}))
    assert result["ok"] is False
    assert "API Key" in result["error"]


def test_action_unknown():
    result = plugin.run_action("nope", {}, {"api_key": "k"})
    assert result == {"ok": False, "error": "未知操作"}


def test_display_summary():
    assert plugin.get_display_summary({"base_url": "https://api.tikhub.dev"}) == \
        "TikHub | https://api.tikhub.dev"


def test_verify_float_business_code_is_not_success():
    """``code: 200.0``（浮点）不是契约里的成功业务码，不得判 valid。"""
    result, _ = _verify({"code": 200.0, "user_data": {"balance": 1}}, status=200)
    assert result.status == "error", result


def test_verify_bool_business_code_is_not_success():
    result, _ = _verify({"code": True, "user_data": {}}, status=200)
    assert result.status == "error", result
    result, _ = _verify({"code": False, "user_data": {}}, status=200)
    assert result.status == "error", result


def test_verify_numeric_string_business_code_is_accepted():
    """数字字符串（"200"）按契约仍算整数业务码。"""
    result, _ = _verify({"code": "200", "user_data": {}}, status=200)
    assert result.status == "valid", result


def test_action_user_info_float_code_is_error():
    client = FakeClient({"get_user_info": FakeResponse(
        {"code": 200.0, "user_data": {}}, status=200)})
    result = with_client(
        client, lambda: plugin.run_action("user_info", {}, {"api_key": "k-secret"}))
    assert result["ok"] is False, result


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
