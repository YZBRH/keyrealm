"""短信服务商插件单测：只读账户 / 余额操作（不联网）。

覆盖 actions() 的本地判定，以及各厂商 run_action 的正常 / 鉴权失败 / 业务错误分支。
密钥只用于断言「不得出现在 output / error 中」。
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "sms_gateway_actions_test", ROOT / "plugins" / "mail" / "gateway" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

_NOT_JSON = object()

_PATH = {
    "engagelab": "wa.api.engagelab.cc/v1/templates",
    "infobip_in": "api.infobip.com/sms/1/logs",
    "infobip_hk": "api.infobip.com/sms/1/logs",
    "cm": "api.cm.com/v1.2/transactions/",
    "laaffic": "api.laaffic.com/v3/getBalance",
    "nxcloud": "api.nxcloud.com/api/common/getBalance",
    "buka": "api.itniotech.com/sms/getBalance",
    "ultramsg": "api.ultramsg.com/",
}

READONLY_VENDORS = sorted(_PATH)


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

    def _lookup(self, method, url, **kwargs):
        call = {"method": method, "url": url}
        call.update(kwargs)
        self.calls.append(call)
        for key, resp in self.responses.items():
            if key in url:
                return resp
        return FakeResponse({"detail": "not found"}, status=404)

    def get(self, url, headers=None, params=None, **kwargs):
        return self._lookup("GET", url, headers=headers or {}, params=params or {}, **kwargs)

    def post(self, url, data=None, headers=None, **kwargs):
        return self._lookup("POST", url, data=data or {}, headers=headers or {}, **kwargs)


def with_client(client, fn):
    original = plugin.make_client
    plugin.make_client = lambda: client
    try:
        return fn()
    finally:
        plugin.make_client = original


def _data(vendor, key="k-secret", secret="s-secret"):
    return {
        "vendor": vendor,
        "app_key": key,
        "app_secret": secret,
        "extra_params": "",
    }


def _run(vendor, payload, status=200, text=None, data=None, path_key=None):
    client = FakeClient({
        path_key or _PATH[vendor]: FakeResponse(payload, status=status, text=text),
    })
    result = with_client(
        client, lambda: plugin.run_action("account_info", {}, data or _data(vendor)))
    return result, client


# ── actions ─────────────────────────────────────────────

def test_actions_empty_for_unspecified_and_unknown_vendor():
    assert plugin.actions({}) == []
    assert plugin.actions({"vendor": "unspecified"}) == []
    assert plugin.actions({"vendor": "kmi"}) == []


def test_actions_declared_for_all_readonly_vendors():
    for vendor in READONLY_VENDORS:
        acts = plugin.actions({"vendor": vendor})
        assert [a["id"] for a in acts] == ["account_info"], vendor
        action = acts[0]
        assert action["kind"] == "form"
        assert action["name"]
        assert action["submit"]
        assert action["fields"] == []


def test_actions_are_local_and_do_not_network():
    def explode():
        raise AssertionError("actions() 不应发请求")

    original = plugin.make_client
    plugin.make_client = explode
    try:
        assert plugin.actions({"vendor": "laaffic"})
    finally:
        plugin.make_client = original


def test_unknown_action():
    assert plugin.run_action("nope", {}, {"vendor": "laaffic"}) == {
        "ok": False, "error": "未知操作"}


# ── 通用 ────────────────────────────────────────────────

def test_missing_credentials_returns_error_without_network():
    def explode():
        raise AssertionError("缺字段时不应发请求")

    original = plugin.make_client
    plugin.make_client = explode
    try:
        result = plugin.run_action(
            "account_info", {}, {"vendor": "laaffic", "app_key": "", "app_secret": ""})
    finally:
        plugin.make_client = original
    assert result["ok"] is False
    assert "成对" in result["error"]


def test_secret_never_echoed_in_output_or_error():
    result, _ = _run("laaffic", {"status": "0", "balance": "12.5"})
    assert result["ok"] is True
    assert "k-secret" not in result["output"]
    assert "s-secret" not in result["output"]

    result, _ = _run("laaffic", {"status": "-1", "reason": "Authentication error"})
    assert result["ok"] is False
    assert "k-secret" not in result["error"]
    assert "s-secret" not in result["error"]


def test_http_500_is_error_for_every_vendor():
    for vendor in READONLY_VENDORS:
        result, _ = _run(vendor, _NOT_JSON, status=500)
        assert result["ok"] is False, vendor


def test_json_500_is_error_for_nxcloud_and_buka():
    """非 2xx 即使正文是成功形状也不能返回 ok=True。"""
    for vendor, payload in (
        ("nxcloud", {"code": "0", "balance": "5", "currency": "USD"}),
        ("buka", {"status": "0", "balance": "5"}),
    ):
        result, _ = _run(vendor, payload, status=500)
        assert result["ok"] is False, (vendor, result)
        assert "500" in result["error"]


# ── laaffic ─────────────────────────────────────────────

def test_laaffic_balance():
    result, client = _run("laaffic", {"status": "0", "balance": "12.5", "reason": "success"})
    assert result["ok"] is True, result
    assert "余额：12.5" in result["output"]
    headers = client.calls[0]["headers"]
    assert headers["Api-Key"] == "k-secret"
    assert headers["Sign"] and headers["Timestamp"]
    assert headers["Content-Type"] == "application/json"


def test_laaffic_auth_failed():
    result, _ = _run("laaffic", {"status": "-1", "reason": "Authentication error"})
    assert result["ok"] is False
    assert "凭据无效" in result["error"]


def test_laaffic_ip_restricted_is_not_false_green():
    result, _ = _run("laaffic", {"status": "-2", "reason": "Restricted IP access"})
    assert result["ok"] is False
    assert "白名单" in result["error"]


def test_laaffic_http_status_checked_before_payload():
    """5xx / 403 HTML / 200 HTML 一律按状态与形状先判 error，不按 status=-2 或正文关键词。"""
    cases = (
        (500, {"status": "-2", "reason": "Restricted IP access"}, None),
        (500, {"status": "-1", "reason": "Authentication error"}, None),
        (403, _NOT_JSON, "<html>waf</html>"),
        (200, _NOT_JSON, "<html>Authentication error</html>"),
        (200, _NOT_JSON, "<html>Restricted IP access</html>"),
    )
    for status, payload, text in cases:
        client = FakeClient({_PATH["laaffic"]: FakeResponse(payload, status=status, text=text)})
        verify_result = with_client(client, lambda: plugin.verify(_data("laaffic")))
        assert verify_result.status == "error", (status, payload, verify_result)
        action, _ = _run("laaffic", payload, status=status, text=text)
        assert action["ok"] is False, (status, payload, action)


def test_laaffic_401_json_explicit_evidence_is_invalid():
    payload = {"status": "-1", "reason": "Authentication error"}
    client = FakeClient({_PATH["laaffic"]: FakeResponse(payload, status=401)})
    verify_result = with_client(client, lambda: plugin.verify(_data("laaffic")))
    assert verify_result.status == "invalid", verify_result
    action, _ = _run("laaffic", payload, status=401)
    assert action["ok"] is False and "凭据无效" in action["error"], action


def test_laaffic_401_html_is_error_not_invalid():
    client = FakeClient({_PATH["laaffic"]: FakeResponse(
        _NOT_JSON, status=401, text="<html>Authentication error</html>")})
    verify_result = with_client(client, lambda: plugin.verify(_data("laaffic")))
    assert verify_result.status == "error", verify_result


# ── nxcloud ─────────────────────────────────────────────

def test_nxcloud_balance():
    result, client = _run("nxcloud", {"code": "0", "balance": "7.8", "currency": "USD"})
    assert result["ok"] is True, result
    assert "余额：7.8 USD" in result["output"]
    assert client.calls[0]["method"] == "POST"
    assert client.calls[0]["data"]["appkey"] == "k-secret"


def test_nxcloud_null_balance_means_invalid():
    result, _ = _run("nxcloud", {"code": "0", "balance": None, "currency": None})
    assert result["ok"] is False
    assert "凭据无效" in result["error"]


# ── buka ────────────────────────────────────────────────

def test_buka_balance():
    result, _ = _run("buka", {"status": "0", "balance": "3.2", "reason": "success"})
    assert result["ok"] is True, result
    assert "余额：3.2" in result["output"]


def test_buka_auth_failed():
    result, _ = _run("buka", {"status": "-1", "reason": "Authentication error"})
    assert result["ok"] is False
    assert "凭据无效" in result["error"]


def test_buka_missing_header_is_request_error():
    result, _ = _run("buka", {"status": "-1", "reason": "The Api-Key cannot be empty"})
    assert result["ok"] is False
    assert "请求头未拼全" in result["error"]


def test_buka_non_json_with_auth_text_is_error():
    """200 非 JSON/HTML 即使包含 Authentication error 也判 error，不得判 invalid。"""
    body = "<html>Authentication error</html>"
    client = FakeClient({_PATH["buka"]: FakeResponse(_NOT_JSON, 200, text=body)})
    verify_result = with_client(client, lambda: plugin.verify(_data("buka")))
    assert verify_result.status == "error", verify_result
    action, _ = _run("buka", _NOT_JSON, status=200, text=body)
    assert action["ok"] is False, action
    # 401 HTML 同样不得据此判 invalid
    client = FakeClient({_PATH["buka"]: FakeResponse(_NOT_JSON, 401, text=body)})
    assert with_client(client, lambda: plugin.verify(_data("buka"))).status == "error"


def test_buka_json_auth_evidence_is_invalid():
    payload = {"status": "-1", "reason": "Authentication error"}
    client = FakeClient({_PATH["buka"]: FakeResponse(payload)})
    assert with_client(client, lambda: plugin.verify(_data("buka"))).status == "invalid"
    client = FakeClient({_PATH["buka"]: FakeResponse(payload, status=401)})
    assert with_client(client, lambda: plugin.verify(_data("buka"))).status == "invalid"


# ── Infobip ─────────────────────────────────────────────

def test_infobip_logs_readable():
    result, client = _run("infobip_in", {"results": []})
    assert result["ok"] is True, result
    assert "短信日志接口可读" in result["output"]
    assert client.calls[0]["headers"]["Authorization"] == "App k-secret"


def test_infobip_401_invalid():
    result, _ = _run("infobip_hk", {"error": "Invalid login details"}, status=401)
    assert result["ok"] is False
    assert "凭据无效" in result["error"]


def test_infobip_403_unauthorized_is_error():
    result, _ = _run(
        "infobip_in", {"error": "Unauthorized access"}, status=403,
        text='{"error":"Unauthorized access"}')
    assert result["ok"] is False
    assert "无此 Key 的访问权限" in result["error"]


# ── CM ──────────────────────────────────────────────────

def test_cm_transactions_readable():
    result, client = _run(
        "cm", {"status": 1, "message": "Success", "transactions": [{}, {}]})
    assert result["ok"] is True, result
    assert "交易接口可读：Success" in result["output"]
    assert "近 7 天交易记录：2 条" in result["output"]
    assert client.calls[0]["headers"]["X-CM-PRODUCTTOKEN"] == "k-secret"


def test_cm_auth_failed():
    result, _ = _run("cm", {"status": 9, "message": "Authorization failed"}, status=401)
    assert result["ok"] is False
    assert "凭据无效" in result["error"]


def test_cm_500_status_9_is_error():
    for payload in ({"status": "9"}, {"status": 9}):
        client = FakeClient({_PATH["cm"]: FakeResponse(payload, status=500)})
        verify_result = with_client(client, lambda: plugin.verify(_data("cm")))
        assert verify_result.status == "error", (payload, verify_result)
        action, _ = _run("cm", payload, status=500)
        assert action["ok"] is False, (payload, action)


def test_cm_status_9_invalid_only_for_2xx_or_401():
    for status in (200, 401):
        payload = {"status": "9", "message": "Authorization failed"}
        client = FakeClient({_PATH["cm"]: FakeResponse(payload, status=status)})
        verify_result = with_client(client, lambda: plugin.verify(_data("cm")))
        assert verify_result.status == "invalid", (status, verify_result)
        action, _ = _run("cm", payload, status=status)
        assert action["ok"] is False and "凭据无效" in action["error"], (status, action)


# ── Engagelab ───────────────────────────────────────────

def test_engagelab_templates_readable():
    result, client = _run("engagelab", {"errcode": 0, "data": [{"id": 1}, {"id": 2}]})
    assert result["ok"] is True, result
    assert "共 2 条模板" in result["output"]
    assert client.calls[0]["headers"]["Authorization"].startswith("Basic ")


def test_engagelab_401_invalid():
    result, _ = _run("engagelab", {"code": 2001, "message": "invalid token"}, status=401)
    assert result["ok"] is False
    assert "凭据无效" in result["error"]


def test_engagelab_app_key_missing_is_error():
    result, _ = _run("engagelab", {"errcode": 1002, "errmsg": "appkey missing"})
    assert result["ok"] is False
    assert "errcode 1002" in result["error"]


def test_engagelab_non_json_or_wrong_shape_is_error():
    """200 非 JSON / 空对象 / 结构不对，不得当成「0 条模板」报成功。"""
    for payload in (_NOT_JSON, {}, {"code": 0, "data": {}}):
        result, _ = _run("engagelab", payload)
        assert result["ok"] is False, payload


def test_engagelab_errcode_must_be_integer_zero():
    """errcode 必须是整数 0：false / 0.0 / 缺失 / 999 都不得判 valid。"""
    bad_payloads = (
        {"errcode": False, "data": [{"id": 1}]},
        {"errcode": 0.0, "data": [{"id": 1}]},
        {"data": [{"id": 1}]},
        {"errcode": 999, "data": [{"id": 1}]},
        {"errcode": "0", "data": [{"id": 1}]},
    )
    for payload in bad_payloads:
        client = FakeClient({_PATH["engagelab"]: FakeResponse(payload)})
        result = with_client(client, lambda: plugin.verify(_data("engagelab")))
        assert result.status == "error", (payload, result)
        action, _ = _run("engagelab", payload)
        assert action["ok"] is False, (payload, action)
    good = {"errcode": 0, "data": [{"id": 1}]}
    client = FakeClient({_PATH["engagelab"]: FakeResponse(good)})
    result = with_client(client, lambda: plugin.verify(_data("engagelab")))
    assert result.status == "valid", result
    action, _ = _run("engagelab", good)
    assert action["ok"] is True, action


def test_infobip_non_json_or_wrong_shape_is_error():
    for payload in (_NOT_JSON, {}, {"results": "nope"}):
        result, _ = _run("infobip_in", payload)
        assert result["ok"] is False, payload


def test_verify_engagelab_200_wrong_shape_is_error():
    """verify 同样不能把 200 空对象/陌生 JSON 当成「0 条模板」判有效。"""
    for payload in ({}, {"foo": "bar"}, {"errcode": 0}):
        client = FakeClient({_PATH["engagelab"]: FakeResponse(payload)})
        result = with_client(client, lambda: plugin.verify(_data("engagelab")))
        assert result.status == "error", (payload, result)


def test_verify_engagelab_business_error_mentions_errcode():
    client = FakeClient({_PATH["engagelab"]: FakeResponse(
        {"errcode": 1002, "errmsg": "appkey missing"})})
    result = with_client(client, lambda: plugin.verify(_data("engagelab")))
    assert result.status == "error"
    assert "1002" in result.message


def test_verify_infobip_200_wrong_shape_is_error():
    for payload in (_NOT_JSON, {}, {"results": "nope"}):
        client = FakeClient({_PATH["infobip_in"]: FakeResponse(payload)})
        result = with_client(client, lambda: plugin.verify(_data("infobip_in")))
        assert result.status == "error", (payload, result)


def test_verify_nxcloud_buka_non_2xx_with_success_shape_is_error():
    """verify 同样必须 HTTP 状态优先：非 2xx 即使正文像成功也不能判有效。"""
    for vendor, payload in (
        ("nxcloud", {"code": "0", "balance": "1.00", "currency": "USD"}),
        ("buka", {"status": "0", "balance": "9.99", "reason": "success"}),
    ):
        for status in (401, 500, 502):
            client = FakeClient({_PATH[vendor]: FakeResponse(payload, status=status)})
            result = with_client(client, lambda v=vendor: plugin.verify(_data(v)))
            assert result.status == "error", (vendor, status, result)


# ── Ultramsg ────────────────────────────────────────────

def test_ultramsg_instance_status_readable():
    result, client = _run("ultramsg", {"status": "authenticated"})
    assert result["ok"] is True, result
    assert "实例状态接口可读" in result["output"]
    assert client.calls[0]["params"]["token"] == "s-secret"
    assert "s-secret" not in result["output"]


def test_ultramsg_blanket_response_is_not_false_green():
    result, _ = _run(
        "ultramsg",
        {"error": "Your instance has been Stopped due to non-payment"},
        status=200,
        text='{"error":"Your instance has been Stopped due to non-payment"}')
    assert result["ok"] is False
    assert "无法确认" in result["error"]


def test_ultramsg_401_invalid_and_no_token_in_error():
    result, _ = _run("ultramsg", {"error": "unauthorized"}, status=401)
    assert result["ok"] is False
    assert "凭据无效" in result["error"]
    assert "s-secret" not in result["error"]


def test_ultramsg_200_requires_non_empty_status_object():
    for payload in ({}, [], {"foo": "bar"}, {"status": ""}):
        client = FakeClient({_PATH["ultramsg"]: FakeResponse(payload)})
        verify_result = with_client(client, lambda: plugin.verify(_data("ultramsg")))
        assert verify_result.status == "error", (payload, verify_result)
        action, _ = _run("ultramsg", payload)
        assert action["ok"] is False, (payload, action)
    for payload in ({"status": "authenticated"}, {"instance": "instance1"}):
        client = FakeClient({_PATH["ultramsg"]: FakeResponse(payload)})
        assert with_client(client, lambda: plugin.verify(_data("ultramsg"))).status == "valid"
        action, _ = _run("ultramsg", payload)
        assert action["ok"] is True, (payload, action)


# ── 输出净化：Engagelab Basic 令牌 / 标识 / 密钥不得回显 ──

def _basic_token(key="k-secret", secret="s-secret"):
    import base64
    return base64.b64encode(f"{key}:{secret}".encode()).decode()


def test_verify_error_body_redacts_basic_token_and_credentials():
    token = _basic_token()
    body = ('{"code":2001,"message":"invalid token Basic ' + token
            + " for k-secret:s-secret" + '"}')
    client = FakeClient({_PATH["engagelab"]: FakeResponse(
        {"code": 2001}, status=401, text=body)})
    result = with_client(client, lambda: plugin.verify(_data("engagelab")))
    assert result.status == "invalid"
    for secret in ("k-secret", "s-secret", token, f"Basic {token}"):
        assert secret not in result.message, (secret, result.message)
    assert "***" in result.message, result.message


def test_run_action_error_body_redacts_basic_token_and_credentials():
    token = _basic_token()
    body = ('{"code":2001,"message":"invalid token Basic ' + token
            + " for k-secret:s-secret" + '"}')
    client = FakeClient({_PATH["engagelab"]: FakeResponse(
        {"code": 2001}, status=401, text=body)})
    result = with_client(
        client, lambda: plugin.run_action("account_info", {}, _data("engagelab")))
    assert result["ok"] is False
    for secret in ("k-secret", "s-secret", token, f"Basic {token}"):
        assert secret not in result["error"], (secret, result["error"])
    assert "***" in result["error"], result["error"]


def test_normal_response_is_not_over_redacted():
    result, _ = _run("engagelab", {"errcode": 0, "data": [{"id": 1}, {"id": 2}]})
    assert result["ok"] is True, result
    assert "***" not in result["output"], result["output"]
    assert "共 2 条模板" in result["output"]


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
    if failed == 0:
        print("ALL PASSED")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
