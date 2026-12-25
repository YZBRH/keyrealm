"""Round 31 审计：插件判定 / 密钥卫生回归测试（全部用 FakeClient，不联网）。

覆盖重点：
- 成功必须是 2xx + 预期 JSON/XML 形状（200 HTML / ``{}`` 不得 valid）
- 5xx 一律 error，且不得据响应体判 valid/invalid
- 裸 401/403 不判 invalid（WAF / 代理），只有明确凭据证据才 invalid
- 布尔 errcode 不得被当成 0
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "storage"))

_NOT_JSON = object()


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeResponse:
    def __init__(self, payload=None, status=200, text=None, headers=None):
        self._payload = payload
        self.status_code = status
        self.headers = headers or {}
        if text is not None:
            self.text = text
        elif payload is _NOT_JSON or payload is None:
            self.text = "<html>blocked by waf</html>"
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is _NOT_JSON or self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses.items())
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def _lookup(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        for fragment, resp in self.responses:
            if fragment in url:
                return resp
        return FakeResponse({"detail": "not found"}, status=404, text='{"detail":"not found"}')

    def get(self, url, headers=None, params=None, **kwargs):
        return self._lookup("GET", url, headers=headers or {}, params=params or {}, **kwargs)

    def post(self, url, data=None, json=None, headers=None, **kwargs):
        return self._lookup("POST", url, data=data or {}, json=json or {},
                            headers=headers or {}, **kwargs)


def with_client(module, client, fn):
    original = module.make_client
    module.make_client = lambda *args, **kwargs: client
    try:
        return fn()
    finally:
        module.make_client = original


def verify(mod, client, data):
    return with_client(mod, client, lambda: mod.verify(data))


# ── S3 ──────────────────────────────────────────────────

S3 = load("round31_s3", "plugins/storage/s3/plugin.py")
S3_DATA = {"endpoint": "https://s3.example.com", "access_key": "AK", "secret_key": "SK"}


def test_s3_200_html_is_error():
    resp = FakeResponse(_NOT_JSON, 200, text="<html>login page</html>")
    result = verify(S3, FakeClient({"": resp}), S3_DATA)
    assert result.status == "error", result


def test_s3_200_expected_xml_is_valid():
    xml = ("<ListAllMyBucketsResult><Buckets><Bucket><Name>b1</Name></Bucket>"
           "</Buckets></ListAllMyBucketsResult>")
    result = verify(S3, FakeClient({"": FakeResponse(None, 200, text=xml)}), S3_DATA)
    assert result.status == "valid", result
    assert result.account_info == {"bucket_count": 1}


def test_s3_200_listbucketresult_root_is_valid():
    xml = "<ListBucketResult></ListBucketResult>"
    result = verify(S3, FakeClient({"": FakeResponse(None, 200, text=xml)}), S3_DATA)
    assert result.status == "valid", result


def test_s3_bare_401_403_html_is_not_valid():
    for status in (401, 403):
        resp = FakeResponse(_NOT_JSON, status, text="<html>waf</html>")
        result = verify(S3, FakeClient({"": resp}), S3_DATA)
        assert result.status == "error", (status, result)


def test_s3_403_access_denied_xml_is_valid_restricted():
    xml = "<Error><Code>AccessDenied</Code><Message>denied</Message></Error>"
    result = verify(S3, FakeClient({"": FakeResponse(None, 403, text=xml)}), S3_DATA)
    assert result.status == "valid", result
    assert "AccessDenied" in result.message


def test_s3_5xx_is_always_error():
    xml = "<Error><Code>InvalidAccessKeyId</Code></Error>"
    result = verify(S3, FakeClient({"": FakeResponse(None, 500, text=xml)}), S3_DATA)
    assert result.status == "error", result


# ── Dify ────────────────────────────────────────────────

DIFY = load("round31_dify", "plugins/api/dify/plugin.py")
DIFY_DATA = {"api_key": "app-test", "base_url": "https://dify.example.com/v1"}


def _dify_client(parameters, info=None):
    responses = {"parameters": parameters}
    if info is not None:
        responses["/info"] = info
    return FakeClient(responses)


def test_dify_200_non_json_is_error():
    result = verify(DIFY, _dify_client(
        FakeResponse(_NOT_JSON, 200, text="<html>portal</html>")), DIFY_DATA)
    assert result.status == "error", result


def test_dify_200_empty_object_is_error():
    result = verify(DIFY, _dify_client(FakeResponse({}, 200, text="{}")), DIFY_DATA)
    assert result.status == "error", result


def test_dify_200_expected_json_is_valid():
    payload = {"opening_statement": "hi", "user_input_form": [], "system_parameters": {}}
    result = verify(DIFY, _dify_client(FakeResponse(payload)), DIFY_DATA)
    assert result.status == "valid", result


def test_dify_403_html_is_error():
    result = verify(DIFY, _dify_client(
        FakeResponse(_NOT_JSON, 403, text="<html>waf</html>")), DIFY_DATA)
    assert result.status == "error", result


def test_dify_4xx_with_explicit_code_is_invalid():
    for status, payload in (
        (401, {"code": "unauthorized", "message": "bad token"}),
        (403, {"code": "access_denied", "message": "denied"}),
    ):
        result = verify(DIFY, _dify_client(FakeResponse(payload, status)), DIFY_DATA)
        assert result.status == "invalid", (status, result)


def test_dify_5xx_with_auth_code_is_error():
    payload = {"code": "unauthorized", "message": "bad token"}
    result = verify(DIFY, _dify_client(FakeResponse(payload, 500)), DIFY_DATA)
    assert result.status == "error", result


def test_dify_429_is_not_valid():
    result = verify(DIFY, _dify_client(FakeResponse({"message": "slow down"}, 429)), DIFY_DATA)
    assert result.status == "error", result


def _dify_action(resp, action_id):
    key = "/info" if action_id == "app_info" else "parameters"
    return with_client(DIFY, FakeClient({key: resp}),
                      lambda: DIFY.run_action(action_id, {}, DIFY_DATA))


def test_dify_app_info_200_html_is_not_ok():
    result = _dify_action(
        FakeResponse(_NOT_JSON, 200, text="<html>portal</html>"), "app_info")
    assert result["ok"] is False, result
    assert "不是预期的 Dify JSON" in result["error"], result


def test_dify_app_info_200_empty_object_is_not_ok():
    result = _dify_action(FakeResponse({}, 200, text="{}"), "app_info")
    assert result["ok"] is False, result
    assert "不是预期的 Dify JSON" in result["error"], result


def test_dify_app_info_200_business_error_is_not_ok():
    result = _dify_action(
        FakeResponse({"code": "unauthorized", "message": "bad token"}), "app_info")
    assert result["ok"] is False, result
    assert "不是预期的 Dify JSON" in result["error"], result


def test_dify_app_info_200_expected_shape_is_ok():
    payload = {"name": "Demo", "mode": "chat", "author_name": "me",
               "description": "desc", "tags": ["t1"]}
    result = _dify_action(FakeResponse(payload), "app_info")
    assert result["ok"] is True, result
    assert result["total"] == 5, result


def test_dify_app_parameters_200_html_is_not_ok():
    result = _dify_action(
        FakeResponse(_NOT_JSON, 200, text="<html>portal</html>"), "app_parameters")
    assert result["ok"] is False, result
    assert "不是预期的 Dify JSON" in result["error"], result


def test_dify_app_parameters_200_empty_object_is_not_ok():
    result = _dify_action(FakeResponse({}, 200, text="{}"), "app_parameters")
    assert result["ok"] is False, result
    assert "不是预期的 Dify JSON" in result["error"], result


def test_dify_app_parameters_200_business_error_is_not_ok():
    result = _dify_action(
        FakeResponse({"code": "unauthorized", "message": "bad token"}), "app_parameters")
    assert result["ok"] is False, result
    assert "不是预期的 Dify JSON" in result["error"], result


def test_dify_app_parameters_200_expected_shape_is_ok():
    payload = {"opening_statement": "hi", "user_input_form": [],
               "suggested_questions": [], "file_upload": {"enabled": False},
               "system_parameters": {}}
    result = _dify_action(FakeResponse(payload), "app_parameters")
    assert result["ok"] is True, result
    assert result["total"] >= 1, result


# ── mail/gateway（Ultramsg）─────────────────────────────

GATEWAY = load("round31_gateway", "plugins/mail/gateway/plugin.py")
GATEWAY_DATA = {"vendor": "ultramsg", "app_key": "instance123", "app_secret": "token",
                "extra_params": ""}


def _ultramsg(resp):
    return FakeClient({"api.ultramsg.com": resp})


def test_ultramsg_200_non_json_is_error():
    result = verify(GATEWAY, _ultramsg(
        FakeResponse(_NOT_JSON, 200, text="<html>portal</html>")), GATEWAY_DATA)
    assert result.status == "error", result


def test_ultramsg_200_json_is_valid():
    result = verify(GATEWAY, _ultramsg(FakeResponse({"status": "authenticated"})), GATEWAY_DATA)
    assert result.status == "valid", result


def test_ultramsg_403_html_is_error():
    result = verify(GATEWAY, _ultramsg(
        FakeResponse(_NOT_JSON, 403, text="<html>waf</html>")), GATEWAY_DATA)
    assert result.status == "error", result


def test_ultramsg_401_with_explicit_evidence_is_invalid():
    result = verify(GATEWAY, _ultramsg(
        FakeResponse({"error": "unauthorized"}, 401)), GATEWAY_DATA)
    assert result.status == "invalid", result


def test_ultramsg_5xx_with_evidence_is_error():
    result = verify(GATEWAY, _ultramsg(
        FakeResponse({"error": "unauthorized"}, 500)), GATEWAY_DATA)
    assert result.status == "error", result


def test_ultramsg_account_403_html_is_error():
    result = with_client(GATEWAY, _ultramsg(
        FakeResponse(_NOT_JSON, 403, text="<html>waf</html>")),
        lambda: GATEWAY.run_action("account_info", {}, GATEWAY_DATA))
    assert result["ok"] is False
    assert "无法判定" in result["error"] or "拒绝" in result["error"]


# ── Google API credentials ──────────────────────────────

GOOGLE = load("round31_google", "plugins/api/google_api_credentials/plugin.py")
GOOGLE_API_DATA = {"secret": "AIza-test-key"}
GOOGLE_OAUTH_DATA = {
    "kind": "google_oauth_secret",
    "secret": "GOCSPX-test",
    "client_id": "123456789012-abc.apps.googleusercontent.com",
}


def test_google_api_key_200_html_is_error():
    result = verify(GOOGLE, FakeClient({"": FakeResponse(
        _NOT_JSON, 200, text="<html>portal</html>")}), GOOGLE_API_DATA)
    assert result.status == "error", result


def test_google_api_key_200_empty_object_is_error():
    result = verify(GOOGLE, FakeClient({"": FakeResponse({}, 200, text="{}")}), GOOGLE_API_DATA)
    assert result.status == "error", result


def test_google_api_key_200_identity_json_is_valid():
    result = verify(GOOGLE, FakeClient({"": FakeResponse(
        {"projectId": "demo", "authorizedDomains": ["example.com"]})}), GOOGLE_API_DATA)
    assert result.status == "valid", result


def test_google_api_key_5xx_with_invalid_marker_is_error():
    payload = {"error": {"message": "API key not valid",
                         "details": [{"reason": "API_KEY_INVALID"}]}}
    result = verify(GOOGLE, FakeClient({"": FakeResponse(payload, 500)}), GOOGLE_API_DATA)
    assert result.status == "error", result


def test_google_api_key_403_html_is_error():
    result = verify(GOOGLE, FakeClient({"": FakeResponse(
        _NOT_JSON, 403, text="<html>waf</html>")}), GOOGLE_API_DATA)
    assert result.status == "error", result


def test_google_api_key_403_structured_json_is_valid_restricted():
    payload = {"error": {"message": "API key blocked",
                         "details": [{"reason": "API_KEY_SERVICE_BLOCKED"}]}}
    result = verify(GOOGLE, FakeClient({"": FakeResponse(payload, 403)}), GOOGLE_API_DATA)
    assert result.status == "valid", result


def test_google_api_key_400_invalid_is_invalid():
    payload = {"error": {"message": "API key not valid",
                         "details": [{"reason": "API_KEY_INVALID"}]}}
    result = verify(GOOGLE, FakeClient({"": FakeResponse(payload, 400)}), GOOGLE_API_DATA)
    assert result.status == "invalid", result


def test_google_oauth_5xx_invalid_client_is_error():
    payload = {"error": "invalid_client", "error_description": "bad secret"}
    result = verify(GOOGLE, FakeClient({"": FakeResponse(payload, 500)}), GOOGLE_OAUTH_DATA)
    assert result.status == "error", result


def test_google_oauth_400_invalid_client_is_invalid():
    payload = {"error": "invalid_client", "error_description": "bad secret"}
    result = verify(GOOGLE, FakeClient({"": FakeResponse(payload, 400)}), GOOGLE_OAUTH_DATA)
    assert result.status == "invalid", result


def test_google_oauth_400_invalid_grant_is_valid():
    payload = {"error": "invalid_grant", "error_description": "bad code"}
    result = verify(GOOGLE, FakeClient({"": FakeResponse(payload, 400)}), GOOGLE_OAUTH_DATA)
    assert result.status == "valid", result


# ── GitHub ──────────────────────────────────────────────

GITHUB = load("round31_github", "plugins/dev/github/plugin.py")
GITHUB_DATA = {"token": "ghp_test"}


def test_github_200_html_or_empty_is_error():
    for resp in (FakeResponse(_NOT_JSON, 200, text="<html>portal</html>"),
                 FakeResponse({}, 200, text="{}")):
        result = verify(GITHUB, FakeClient({"": resp}), GITHUB_DATA)
        assert result.status == "error", result


def test_github_200_login_is_valid():
    result = verify(GITHUB, FakeClient({"": FakeResponse(
        {"login": "octocat", "id": 1}, headers={"X-OAuth-Scopes": "repo"})}), GITHUB_DATA)
    assert result.status == "valid", result
    assert result.account_info["login"] == "octocat"


def test_github_remaining_requests():
    for raw, expected in (("0", 0), ("123", 123), (None, None), ("bad", None),
                          ("-1", None), ("1.5", None)):
        headers = {} if raw is None else {"X-RateLimit-Remaining": raw}
        resp = FakeResponse({"login": "octocat"}, headers=headers)
        result = verify(GITHUB, FakeClient({"": resp}), GITHUB_DATA)
        assert result.status == "valid"
        info = {"login": "octocat"}
        if expected is not None:
            info["API 剩余请求次数"] = expected
        assert result.account_info == info


def test_github_status_layering():
    assert verify(GITHUB, FakeClient({"": FakeResponse(
        {"message": "Bad credentials"}, 401)}), GITHUB_DATA).status == "invalid"
    assert verify(GITHUB, FakeClient({"": FakeResponse(
        {"message": "rate limit"}, 403)}), GITHUB_DATA).status == "error"
    assert verify(GITHUB, FakeClient({"": FakeResponse(_NOT_JSON, 500, text="oops")}),
                  GITHUB_DATA).status == "error"


# ── DNSPod ──────────────────────────────────────────────

DNSPOD = load("round31_dnspod", "plugins/dns/dnspod/plugin.py")
DNSPOD_DATA = {"dp_id": "12345", "dp_key": "secret-key"}


def _dnspod(status, payload):
    return FakeClient({"dnsapi.cn": FakeResponse(payload, status)})


def test_dnspod_200_code_1_is_valid():
    payload = {"status": {"code": "1", "message": "ok"}, "info": [{}]}
    assert verify(DNSPOD, _dnspod(200, payload), DNSPOD_DATA).status == "valid"


def test_dnspod_5xx_is_error_even_with_success_code():
    payload = {"status": {"code": "1", "message": "ok"}, "info": [{}]}
    assert verify(DNSPOD, _dnspod(500, payload), DNSPOD_DATA).status == "error"


def test_dnspod_5xx_auth_code_is_error_not_invalid():
    payload = {"status": {"code": "6", "message": "bad token"}}
    assert verify(DNSPOD, _dnspod(500, payload), DNSPOD_DATA).status == "error"


def test_dnspod_non_2xx_success_code_is_error():
    payload = {"status": {"code": "1", "message": "ok"}, "info": []}
    assert verify(DNSPOD, _dnspod(401, payload), DNSPOD_DATA).status == "error"


def test_dnspod_200_auth_code_is_invalid():
    payload = {"status": {"code": "6", "message": "bad token"}}
    assert verify(DNSPOD, _dnspod(200, payload), DNSPOD_DATA).status == "invalid"


def test_dnspod_200_non_json_is_error():
    result = verify(DNSPOD, FakeClient({"dnsapi.cn": FakeResponse(
        _NOT_JSON, 200, text="<html>portal</html>")}), DNSPOD_DATA)
    assert result.status == "error", result


def test_dnspod_action_5xx_success_code_is_not_ok():
    payload = {"status": {"code": "1", "message": "ok"}, "domains": []}
    result = with_client(DNSPOD, _dnspod(500, payload),
                         lambda: DNSPOD.run_action("list_domains", {}, DNSPOD_DATA))
    assert result["ok"] is False, result


# ── GoDaddy ─────────────────────────────────────────────

GODADDY = load("round31_godaddy", "plugins/dns/godaddy/plugin.py")
GODADDY_DATA = {"api_key": "key", "api_secret": "secret"}


def test_godaddy_200_html_or_empty_is_error():
    for resp in (FakeResponse(_NOT_JSON, 200, text="<html>portal</html>"),
                 FakeResponse({}, 200, text="{}")):
        result = verify(GODADDY, FakeClient({"": resp}), GODADDY_DATA)
        assert result.status == "error", result


def test_godaddy_200_list_is_valid():
    result = verify(GODADDY, FakeClient({"": FakeResponse(
        [{"domain": "example.com"}])}), GODADDY_DATA)
    assert result.status == "valid", result


def test_godaddy_401_is_invalid_403_html_is_error():
    assert verify(GODADDY, FakeClient({"": FakeResponse({}, 401)}),
                  GODADDY_DATA).status == "invalid"
    assert verify(GODADDY, FakeClient({"": FakeResponse(
        _NOT_JSON, 403, text="<html>waf</html>")}), GODADDY_DATA).status == "error"


def test_godaddy_5xx_is_error():
    assert verify(GODADDY, FakeClient({"": FakeResponse({}, 500)}),
                  GODADDY_DATA).status == "error"


# ── 微信 iLink Bot ──────────────────────────────────────

ILINK = load("round31_ilink", "plugins/im/wechat_ilink/plugin.py")
ILINK_DATA = {"account": "bot123@im.bot", "credential": "0123456789abcdef0123456789abcdef"}


def _ilink(resp):
    return FakeClient({"getupdates": resp})


def test_ilink_200_html_or_empty_is_error():
    for resp in (FakeResponse(_NOT_JSON, 200, text="<html>portal</html>"),
                 FakeResponse({}, 200, text="{}")):
        result = verify(ILINK, _ilink(resp), ILINK_DATA)
        assert result.status == "error", result


def test_ilink_200_expected_json_is_valid():
    for payload in ({"msgs": []}, {"ret": 0, "msgs": []}):
        assert verify(ILINK, _ilink(FakeResponse(payload)), ILINK_DATA).status == "valid"


def test_ilink_403_html_is_error_and_401_session_is_invalid():
    assert verify(ILINK, _ilink(FakeResponse(
        _NOT_JSON, 403, text="<html>waf</html>")), ILINK_DATA).status == "error"
    assert verify(ILINK, _ilink(FakeResponse(
        {"ret": -14, "errmsg": "session expired"}, 401)), ILINK_DATA).status == "invalid"


def test_ilink_5xx_is_error():
    assert verify(ILINK, _ilink(FakeResponse({}, 500)), ILINK_DATA).status == "error"


def test_ilink_action_200_html_is_error():
    result = with_client(ILINK, _ilink(FakeResponse(
        _NOT_JSON, 200, text="<html>portal</html>")),
        lambda: ILINK.run_action("messages", {"wait": 0}, ILINK_DATA))
    assert result["ok"] is False, result


# ── 微信公众号 / 小程序 _fetch_token ────────────────────

WECHAT_MP = load("round31_wechat_mp", "plugins/im/wechat_mp/plugin.py")
WECHAT_MINI = load("round31_wechat_mini", "plugins/im/wechat_miniprogram/plugin.py")
WECHAT_DATA = {"appid": "wx123", "secret": "appsecret-value"}


def _wechat(module, token_resp, action_resp=None):
    responses = {"stable_token": token_resp}
    if action_resp is not None:
        responses["/cgi-bin/"] = action_resp
    return FakeClient(responses)


def test_wechat_token_success_requires_2xx_and_token():
    for module in (WECHAT_MP, WECHAT_MINI):
        result = verify(module, _wechat(module, FakeResponse(
            {"access_token": "tok", "expires_in": 7200})), WECHAT_DATA)
        assert result.status == "valid", (module.NAME, result)


def test_wechat_5xx_with_errcode_is_error_not_invalid():
    for module in (WECHAT_MP, WECHAT_MINI):
        payload = {"errcode": 40001, "errmsg": "invalid appsecret"}
        result = verify(module, _wechat(module, FakeResponse(payload, 500)), WECHAT_DATA)
        assert result.status == "error", (module.NAME, result)


def test_wechat_4xx_explicit_invalid_code_is_invalid():
    for module in (WECHAT_MP, WECHAT_MINI):
        payload = {"errcode": 40001, "errmsg": "invalid appsecret"}
        result = verify(module, _wechat(module, FakeResponse(payload, 401)), WECHAT_DATA)
        assert result.status == "invalid", (module.NAME, result)


def test_wechat_4xx_html_is_error():
    for module in (WECHAT_MP, WECHAT_MINI):
        result = verify(module, _wechat(module, FakeResponse(
            _NOT_JSON, 401, text="<html>waf</html>")), WECHAT_DATA)
        assert result.status == "error", (module.NAME, result)


def test_wechat_200_errcode_40001_is_invalid():
    for module in (WECHAT_MP, WECHAT_MINI):
        payload = {"errcode": 40001, "errmsg": "invalid appsecret"}
        result = verify(module, _wechat(module, FakeResponse(payload)), WECHAT_DATA)
        assert result.status == "invalid", (module.NAME, result)


def test_wechat_boolean_errcode_is_not_treated_as_zero():
    for module in (WECHAT_MP, WECHAT_MINI):
        token = FakeResponse({"access_token": "tok", "expires_in": 7200})
        action = FakeResponse({"errcode": False, "errmsg": "boolean"})
        client = _wechat(module, token, action)
        result = with_client(module, client, lambda m=module: m.run_action(
            "users" if m is WECHAT_MP else "basicinfo", {}, WECHAT_DATA))
        assert result["ok"] is False, (module.NAME, result)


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
