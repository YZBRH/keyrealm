"""Round 80 回归：钉钉跨字段凭据证据 / TikHub 5xx 欠费误判 / 同类 sweep。

覆盖缺陷：
1. 钉钉 ``_token_failure`` 把 JSON 各字段拼接后再匹配 ``invalidAppKey``，跨字段
   ``{"error":"invalid","field":"appkey"}`` / ``["invalid","appkey"]`` 误判 invalid；
2. TikHub 在 5xx 前先做欠费关键词匹配，502 HTML / 500 JSON 带 ``insufficient balance``
   被判 valid；
3. 同类 sweep：共享 LLM ``chat_completion`` / ``chat_completion_stream`` /
   ``quota_chat_probe`` / ``_business_auth_error``、华为 MaaS、百度文心、京东云
   signer、百度 AI OAuth、天翼云 EOP signer 的跨字段证据与 5xx 判定。

运行：.venv/bin/python tests/test_round80_fixes.py
"""
from __future__ import annotations

import importlib.util
import json
import ssl
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(LLM_DIR))

import llm_protocols  # noqa: E402
from llm_common import quota_insufficient, quota_unknown  # noqa: E402


def _load_plugin(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_dingtalk = _load_plugin("plugins/im/dingtalk/plugin.py", "r80_dingtalk")
_tikhub = _load_plugin("plugins/api/tikhub/plugin.py", "r80_tikhub")
_wenxin = _load_plugin("plugins/llm/wenxin/plugin.py", "r80_wenxin")
_huawei = _load_plugin("plugins/llm/huawei_maas/plugin.py", "r80_huawei")
_baidu = _load_plugin("plugins/api/baidu_ai/plugin.py", "r80_baidu")
_jdcloud = _load_plugin("plugins/cloud/jdcloud/plugin.py", "r80_jdcloud")
_ctyun_eop = _load_plugin("plugins/cloud/ctyun/eop_signer.py", "r80_ctyun_eop")


class JsonResponse:
    def __init__(self, status: int, body: str):
        self.status_code = status
        self.text = body
        self.headers = {}

    def json(self):
        return json.loads(self.text)


class _CM:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, *args, **kwargs):
        return self.response

    def post(self, *args, **kwargs):
        return self.response


def _patch_client(module, response):
    @contextmanager
    def cm():
        old = module.make_client
        module.make_client = lambda *a, **k: _CM(response)
        try:
            yield
        finally:
            module.make_client = old
    return cm()


# ── 缺陷 1：钉钉逐字段凭据证据 ─────────────────────────────

def _dingtalk_verify(status: int, body: str):
    resp = JsonResponse(status, body)
    with _patch_client(_dingtalk, resp):
        return _dingtalk.verify({"kind": "app", "app_key": "k", "app_secret": "s"})


def test_dingtalk_cross_field_json_not_invalid():
    bodies = (
        '{"error":"invalid","field":"appkey"}',
        '["invalid","appkey"]',
        '{"message":"invalid","field":"appkey"}',
    )
    for status in (400, 401, 403):
        for body in bodies:
            result = _dingtalk_verify(status, body)
            assert result.status == "error", (status, body, result)

            resp = JsonResponse(status, body)
            with _patch_client(_dingtalk, resp):
                token, expires, failure = _dingtalk._request_token("k", "s")
            assert token is None and expires is None and failure is not None
            assert failure.status == "error", (status, body, failure)

            resp = JsonResponse(status, body)
            with _patch_client(_dingtalk, resp):
                token, expires, failure = _dingtalk._gettoken_raw("k", "s")
            assert token is None and expires is None and failure is not None
            assert failure.status == "error", (status, body, failure)


def test_dingtalk_single_field_and_code_evidence_still_invalid():
    for body in (
        '{"errmsg":"Invalid appkey"}',
        '["\\u0069nvalidAppKey"]',
        '{"message":"invalid appkey"}',
    ):
        assert _dingtalk_verify(401, body).status == "invalid", body
    result = _dingtalk_verify(403, '{"code":"InvalidAuthentication","message":"denied"}')
    assert result.status == "invalid", result


# ── 缺陷 2：TikHub 5xx 先于欠费判定 ────────────────────────

def _tikhub_verify(status: int, body: str, not_json: bool = False):
    resp = JsonResponse(status, body)
    if not_json:
        def bad_json():
            raise ValueError("not json")
        resp.json = bad_json
    with _patch_client(_tikhub, resp):
        return _tikhub.verify({"api_key": "k-secret"})


def test_tikhub_5xx_with_insufficient_balance_is_error():
    cases = (
        (502, "<html>insufficient balance</html>", True),
        (500, '{"detail":"insufficient balance"}', False),
        (503, '{"detail":"余额不足"}', False),
    )
    for status, body, not_json in cases:
        result = _tikhub_verify(status, body, not_json=not_json)
        assert result.status == "error", (status, body, result)
        assert str(status) in result.message
        assert "凭证有效" not in result.message

    resp = JsonResponse(502, "<html>insufficient balance</html>")
    resp.json = lambda: (_ for _ in ()).throw(ValueError("not json"))
    with _patch_client(_tikhub, resp):
        action = _tikhub.run_action("user_info", {}, {"api_key": "k-secret"})
    assert action["ok"] is False, action
    assert "HTTP 502" in action["error"]
    assert "余额不足（欠费" not in action["error"]


def test_tikhub_402_insufficient_balance_still_valid():
    result = _tikhub_verify(402, '{"detail":{"message":"Insufficient balance"}}')
    assert result.status == "valid", result
    result = _tikhub_verify(200, '{"code":402,"message_zh":"余额不足"}')
    assert result.status == "valid", result


# ── 同类 sweep：LLM 共享协议 5xx / 跨字段证据 ───────────────

def _httpx_resp(status: int, body: str) -> httpx.Response:
    return httpx.Response(
        status, text=body,
        request=httpx.Request("POST", "http://relay.example/v1/chat/completions"))


class _PostClient:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, *args, **kwargs):
        return self.response


def test_llm_chat_completion_and_quota_probe_5xx():
    for status in (500, 502, 503):
        response = _httpx_resp(status, '{"error":{"message":"insufficient balance"}}')
        with patch.object(llm_protocols, "make_client",
                          lambda *a, **k: _PostClient(response)):
            result = llm_protocols.chat_completion(
                "http://relay.example/v1", "sk-test", "test-model",
                [{"role": "user", "content": "hi"}])
        assert result["ok"] is False, (status, result)
        assert "服务端故障" in result["error"], (status, result)
        assert llm_protocols.is_server_error_text(result["error"])

        with patch.object(llm_protocols, "_probe_model_candidates",
                          lambda *a, **k: ["m1"]), \
                patch.object(llm_protocols, "make_client",
                             lambda *a, **k: _PostClient(response)):
            verdict = llm_protocols.quota_chat_probe(
                "http://relay.example/v1", "sk-test")
        assert verdict is not None, (status, verdict)
        assert verdict.get("account_info", {}).get("chat_probe") == "不可用", verdict
        assert "欠费" not in json.dumps(verdict, ensure_ascii=False)


class _StreamResponse:
    def __init__(self, status: int, text: str):
        self.status_code = status
        self.text = text

    def read(self):
        return None

    def json(self):
        raise ValueError("not json")


class _StreamCtx:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self.response

    def __exit__(self, *args):
        return False


class _StreamClient:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def stream(self, **kwargs):
        return _StreamCtx(self.response)


def test_llm_chat_completion_stream_5xx_not_insufficient():
    for status in (500, 502):
        response = _StreamResponse(status, "<html>insufficient balance</html>")
        with patch.object(llm_protocols, "make_client",
                          lambda *a, **k: _StreamClient(response)):
            result = llm_protocols.chat_completion_stream(
                "http://relay.example/v1", "sk-test", "test-model",
                [{"role": "user", "content": "hi"}])
        assert result["ok"] is False, (status, result)
        assert "服务端故障" in result["error"], (status, result)
        assert "欠费" not in result["error"]


class _RetryClient:
    def __init__(self, actions):
        self.actions = list(actions)
        self.calls = 0

    def request(self, *args, **kwargs):
        action = self.actions.pop(0)
        self.calls += 1
        if isinstance(action, BaseException):
            raise action
        return action


def _run_retry(actions):
    client = _RetryClient(actions)
    sleeps = []
    with patch.object(llm_protocols.time, "sleep", sleeps.append):
        try:
            value = llm_protocols._request_with_retry(
                client, "GET", "http://relay.example/v1/models")
            failure = None
        except Exception as exc:  # noqa: BLE001
            value = failure = exc
    return value, failure, client.calls, sleeps


def test_llm_request_with_retry_recovers_transient_connection_error():
    ok = _httpx_resp(200, '{"data":[]}')
    for first in (
        httpx.ConnectError("connect failed"),
        httpx.ProxyError("proxy failed"),
        ConnectionResetError("reset"),
    ):
        value, failure, calls, sleeps = _run_retry([first, ok])
        assert failure is None, (type(first).__name__, failure)
        assert value is ok and calls == 2 and sleeps == [0.4], (
            type(first).__name__, calls, sleeps)


def test_llm_request_with_retry_exhausts_transient_connection_budget():
    errors = [httpx.ConnectError("connect failed") for _ in range(3)]
    error, failure, calls, sleeps = _run_retry(errors + [errors[0]])
    assert failure is error
    assert calls == 3 and sleeps == [0.4, 0.8], (calls, sleeps)


def test_llm_request_with_retry_does_not_retry_tls_certificate_error():
    cert = ssl.SSLCertVerificationError(1, "certificate verify failed")
    failure_exc = httpx.ConnectError("connect failed")
    failure_exc.__cause__ = cert
    ok = _httpx_resp(200, '{"data":[]}')
    error, failure, calls, sleeps = _run_retry([failure_exc, ok])
    assert failure is failure_exc and calls == 1 and sleeps == []


def test_llm_business_auth_error_is_per_field():
    payload = {"success": False, "message": "access", "error_message": "key"}
    assert llm_protocols._business_auth_error(payload) == ""
    result = llm_protocols._interpret_simple(
        _httpx_resp(200, json.dumps(payload)))
    assert result.status == "error", result

    positive = {"success": False, "message": "Invalid access key"}
    assert llm_protocols._business_auth_error(positive)
    assert llm_protocols._interpret_simple(
        _httpx_resp(200, json.dumps(positive))).status == "invalid"


# ── 同类 sweep：华为 MaaS / 文心 / 京东云 / 百度 AI / 天翼云 ──

def test_huawei_maas_5xx_with_insufficient_balance_is_error():
    response = _httpx_resp(503, '{"error":{"message":"insufficient balance"}}')
    with patch.object(_huawei, "probe_openai_models",
                      lambda *a, **k: _huawei.VerifyResult(
                          status="error", message="端点不可用")), \
            patch.object(llm_protocols, "make_client",
                         lambda *a, **k: _PostClient(response)):
        result = _huawei._verify_plan("https://api.modelarts-maas.com/plan/v2", "sk-test")
    assert result.status == "error", result
    assert "凭证有效" not in result.message

    with patch.object(_huawei, "probe_requested", lambda data: True), \
            patch.object(_huawei, "probe_model", lambda data: "deepseek-v4-flash"), \
            patch.object(_huawei, "quota_chat_probe", lambda *a, **k: None), \
            patch.object(_huawei, "chat_completion",
                         lambda *a, **k: {"ok": False, "error":
                                          "服务端故障 (HTTP 503): 81004 quota exceeded"}):
        verdict = _huawei.quota_probe(
            {"probe_chat": True, "api_key": "sk-test",
             "base_url": "https://api.modelarts-maas.com/plan/v2"})
    assert verdict == quota_unknown(), verdict


class _WenxinResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self.text = json.dumps(body, ensure_ascii=False)

    def json(self):
        return json.loads(self.text)


def _wenxin_quota(status: int, body: dict):
    response = _WenxinResponse(status, body)
    with patch.object(_wenxin, "make_client", lambda *a, **k: _CM(response)), \
            patch.object(_wenxin, "_get_access_token", lambda *a, **k: ("tok", None)):
        return _wenxin.quota_probe(
            {"probe_chat": True, "api_key": "k", "secret_key": "s"})


def test_wenxin_quota_probe_5xx_and_cross_field():
    assert _wenxin_quota(
        500, {"error_code": "ChargeNotEnough", "error_msg": "余额不足"}) == quota_unknown()
    assert _wenxin_quota(
        500, {"result": "伪成功"}) == quota_unknown()
    # 跨字段拼出 "out of balance" 不构成欠费证据
    assert _wenxin_quota(
        200, {"error_code": "out", "error_msg": "of balance"}) == quota_unknown()
    # 单字段仍是明确欠费证据
    assert _wenxin_quota(
        200, {"error_code": "ChargeNotEnough"}) == quota_insufficient()


def test_jdcloud_signer_cross_field_json_not_invalid():
    signer = _jdcloud.signer
    for body in (
        '{"error":{"code":"invalid","message":"secret key"}}',
        '{"error":{"code":"invalid","message":"access key"}}',
        '{"error":{"code":"invalid","message":"secret"}}',
    ):
        result = signer.interpret(403, body)
        assert result["verdict"] == "error", (body, result)
    assert signer.interpret(
        403, '{"error":{"code":"InvalidSecretKey"}}')["verdict"] == "invalid"
    assert signer.interpret(
        403, '{"error":{"code":"AccessDenied"}}')["verdict"] == "restricted"
    assert signer.interpret(
        500, '{"error":{"code":"InvalidSecretKey"}}')["verdict"] == "error"


def test_baidu_ai_oauth_token_error_text_is_per_field():
    text = _baidu._token_error_text({"error": "unknown client", "error_description": "id"})
    assert "API Key 不正确" not in text, text
    assert "API Key 不正确" in _baidu._token_error_text({"error": "invalid_client"})


def test_ctyun_eop_signer_reason_is_per_field():
    result = _ctyun_eop.interpret(
        401, json.dumps({"message": "app", "description": "id"}))
    assert result["verdict"] == "bad_cred", result
    assert "AK 在 EOP 系统中不存在" not in result["message"], result
    positive = _ctyun_eop.interpret(
        401, json.dumps({"eopErrCode": "10002"}))
    assert "AK 在 EOP 系统中不存在" in positive["message"], positive


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {type(exc).__name__}: {exc}")
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
