"""LLM 通用探针判定修正：429 / 400 鉴权文案 / 404 提示。

覆盖 `_interpret_simple`（GET /models 类）与 `_interpret_chat`（对话类）的关键分支。
运行：.venv/bin/python tests/test_llm_protocols_classify.py
"""
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "llm"))

import llm_protocols  # noqa: E402


def _resp(status, body):
    return httpx.Response(status, text=body,
                          request=httpx.Request("GET", "http://relay.example"))


def test_simple_429_is_restricted_not_valid():
    result = llm_protocols._interpret_simple(_resp(429, '{"error":{"message":"rate limited"}}'))
    assert result.status == "restricted"
    assert "429" in result.message
    assert "未能完成鉴权确认" in result.message


def test_simple_400_invalid_api_key_text_is_invalid():
    result = llm_protocols._interpret_simple(_resp(
        400, '{"error":{"message":"Please pass a valid API key"}}'))
    assert result.status == "invalid"
    assert "Please pass a valid API key" in result.message


def test_simple_400_other_is_error():
    result = llm_protocols._interpret_simple(_resp(
        400, '{"error":{"message":"model not found"}}'))
    assert result.status == "error"


def test_simple_200_models_list_has_no_account_info():
    # 模型列表本身不作为「附加信息」展示（用户明确不要“模型数”）
    result = llm_protocols._interpret_simple(_resp(
        200, '{"object":"list","data":[{"id":"a"},{"id":"b"},{"id":"c"}]}'))
    assert result.status == "valid"
    assert result.account_info is None


def test_simple_200_keeps_org_info():
    result = llm_protocols._interpret_simple(_resp(
        200, '{"object":"list","data":[],"org_id":"org-1"}'))
    assert result.status == "valid"
    assert result.account_info == {"org_id": "org-1"}


def test_simple_404_message_is_actionable():
    result = llm_protocols._interpret_simple(_resp(404, '{"message":"not found"}'))
    assert result.status == "error"
    assert "探测使用的模型" in result.message
    assert "对话验证" in result.message


def test_simple_200_business_401_is_invalid():
    result = llm_protocols._interpret_simple(_resp(
        200, '{"code":401,"msg":"token expired or incorrect","success":false}'))
    assert result.status == "invalid"
    assert "鉴权" in result.message


def test_chat_400_invalid_api_key_text_is_invalid():
    result = llm_protocols._interpret_chat(_resp(
        400, '{"error":{"message":"Incorrect API key provided: sk-xxx"}}'))
    assert result.status == "invalid"
    assert "鉴权失败" in result.message


def test_chat_429_stays_valid():
    result = llm_protocols._interpret_chat(_resp(429, '{"error":{"message":"rate limited"}}'))
    assert result.status == "valid"
    assert "速率限制" in result.message


def test_chat_glm_request_level_code_stays_valid():
    """智谱欠费/请求级码逻辑不能被 400 鉴权识别改坏。"""
    result = llm_protocols._interpret_chat(_resp(
        400, '{"error":{"code":"1211","message":"模型不存在"}}'))
    assert result.status == "valid"
    assert "1211" in result.message


# ── 200 成功结构校验 / 5xx / 401-403 分层 ─────────────────

def test_simple_200_html_is_error():
    result = llm_protocols._interpret_simple(
        _resp(200, "<html><body>gateway</body></html>"))
    assert result.status == "error"
    assert "非预期内容" in result.message


def test_simple_200_empty_object_is_error():
    result = llm_protocols._interpret_simple(_resp(200, "{}"))
    assert result.status == "error"


def test_simple_200_success_false_is_error():
    result = llm_protocols._interpret_simple(_resp(200, '{"success":false}'))
    assert result.status == "error"


def test_simple_200_error_string_is_error():
    result = llm_protocols._interpret_simple(_resp(200, '{"error":"upstream broke"}'))
    assert result.status == "error"


def test_simple_500_is_error_even_with_insufficient_text():
    result = llm_protocols._interpret_simple(_resp(
        500, '{"error":{"message":"Insufficient balance"}}'))
    assert result.status == "error"
    assert "服务端故障" in result.message


def test_simple_401_bare_is_error_not_invalid():
    for body in ("", "{}", '{"message":"upstream failure"}',
                 "<html>401 Unauthorized</html>"):
        result = llm_protocols._interpret_simple(_resp(401, body))
        assert result.status == "error", body


def test_simple_401_generic_unauthorized_json_is_error():
    """泛化的认证状态词 / 自然语言文案不算凭据无效证据（WAF 也可能这么写）。"""
    for body in ('{"error":{"message":"Unauthorized"}}',
                 '{"error":{"status":"UNAUTHENTICATED"}}',
                 '{"error":{"message":"authentication failed"}}',
                 '{"error":{"message":"invalid credentials"}}',
                 '{"error":{"message":"Invalid token"}}',
                 '{"error":{"message":"token expired"}}'):
        for status in (401, 403):
            result = llm_protocols._interpret_simple(_resp(status, body))
            assert result.status == "error", (status, body)


def test_simple_401_with_machine_readable_evidence_is_invalid():
    for body in ('{"error":{"code":"invalid_api_key","message":"bad key"}}',
                 '{"error":{"code":"invalid_client"}}',
                 '{"error":{"status":"invalid_token"}}',
                 '{"error":{"type":"authentication_error"}}'):
        result = llm_protocols._interpret_simple(_resp(401, body))
        assert result.status == "invalid", body


def test_simple_401_top_level_or_nested_string_evidence_is_invalid():
    for status in (401, 403):
        for body in (
            '{"error":"invalid_api_key"}',
            '{"error":"Incorrect API key provided"}',
            '{"error":{"code":"invalid_client"}}',
            '{"errors":[{"reason":"invalid_credentials"}]}',
        ):
            result = llm_protocols._interpret_simple(_resp(status, body))
            assert result.status == "invalid", (status, body, result.status)


def test_simple_401_generic_json_still_error():
    for status in (401, 403):
        for body in (
            '{"error":"Unauthorized"}',
            '{"error":{"message":"authentication failed"}}',
            '{"error":{"message":"Invalid token"}}',
        ):
            assert llm_protocols._interpret_simple(_resp(status, body)).status == "error", (status, body)


def test_simple_403_html_or_bare_is_error_not_invalid():
    for body in ("<html><title>403 Forbidden</title></html>", "{}",
                 '{"message":"Forbidden"}'):
        result = llm_protocols._interpret_simple(_resp(403, body))
        assert result.status == "error", body


def test_chat_200_html_and_empty_are_error():
    for body in ("<html>oops</html>", "{}", '{"success":false}', '{"error":"bad"}'):
        result = llm_protocols._interpret_chat(_resp(200, body))
        assert result.status == "error", body


def test_chat_500_is_error():
    result = llm_protocols._interpret_chat(_resp(
        500, '{"error":{"message":"upstream"}}'))
    assert result.status == "error"
    assert "服务端故障" in result.message


def test_chat_401_bare_is_error():
    for body in ("", "{}", "<html>401</html>"):
        result = llm_protocols._interpret_chat(_resp(401, body))
        assert result.status == "error", body


def test_chat_401_invalid_key_evidence_is_invalid():
    result = llm_protocols._interpret_chat(_resp(
        401, '{"error":{"message":"Incorrect API key provided"}}'))
    assert result.status == "invalid"


def test_chat_top_level_error_string_evidence_is_invalid():
    for status in (401, 403):
        for body in ('{"error":"invalid_api_key"}',
                     '{"error":{"code":"invalid_client"}}',
                     '{"error":"Incorrect API key provided"}'):
            result = llm_protocols._interpret_chat(_resp(status, body))
            assert result.status == "invalid", (status, body, result.status)
        generic = llm_protocols._interpret_chat(_resp(status, '{"error":"Unauthorized"}'))
        assert generic.status == "error", (status, generic.status)


# ── Responses 探针（PROBE 端点契约）──────────────────────

class _FakeClient:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **kwargs):
        return self._response


def _probe_responses(status, body):
    response = httpx.Response(
        status, text=body,
        request=httpx.Request("POST", "http://relay.example/v1/responses"))
    with patch.object(llm_protocols, "make_client",
                      lambda *a, **k: _FakeClient(response)), \
            patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
        return llm_protocols.probe_openai_responses(
            "http://relay.example/v1", "sk-test", "test-model")


def test_responses_200_expected_shape_is_valid():
    for body in ('{"id":"resp_1","status":"incomplete"}',
                 '{"object":"response","status":"completed"}',
                 '{"output":[]}'):
        result = _probe_responses(200, body)
        assert result.status == "valid", body


def test_responses_200_html_or_empty_is_error():
    for body in ("<html>oops</html>", "{}", '{"success":false}'):
        result = _probe_responses(200, body)
        assert result.status == "error", body


def test_responses_500_is_error():
    result = _probe_responses(500, '{"error":{"message":"upstream"}}')
    assert result.status == "error"
    assert "服务端故障" in result.message


def test_responses_401_bare_is_error():
    result = _probe_responses(401, "<html>401 Unauthorized</html>")
    assert result.status == "error"


def test_responses_401_invalid_key_is_invalid():
    result = _probe_responses(
        401, '{"error":{"message":"Incorrect API key provided"}}')
    assert result.status == "invalid"


def test_responses_top_level_error_string_evidence_matches_401_403():
    for status in (401, 403):
        for body in ('{"error":"invalid_api_key"}',
                     '{"error":{"code":"invalid_client"}}'):
            result = _probe_responses(status, body)
            assert result.status == "invalid", (status, body, result.status)
        generic = _probe_responses(status, '{"error":"Unauthorized"}')
        assert generic.status == "error", (status, generic.status)


# ── 业务码只认整数 0（MiniMax base_resp）────────────────

class _PostClient:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, *args, **kwargs):
        return self._response


def _chat_completion(body):
    response = httpx.Response(
        200, text=body,
        request=httpx.Request("POST", "http://relay.example/v1/chat/completions"))
    with patch.object(llm_protocols, "make_client",
                      lambda *a, **k: _PostClient(response)):
        return llm_protocols.chat_completion(
            "http://relay.example/v1", "sk-test", "test-model",
            [{"role": "user", "content": "hi"}])


def test_chat_completion_integer_zero_business_code_is_success():
    result = _chat_completion(
        '{"base_resp":{"status_code":0},"choices":[{"message":{"content":"hi"}}]}')
    assert result["ok"] is True


def _chat_completion_status(status, body):
    response = httpx.Response(
        status, text=body,
        request=httpx.Request("POST", "http://relay.example/v1/chat/completions"))
    with patch.object(llm_protocols, "make_client",
                      lambda *a, **k: _PostClient(response)):
        return llm_protocols.chat_completion(
            "http://relay.example/v1", "sk-test", "test-model",
            [{"role": "user", "content": "hi"}])


def test_chat_completion_auth_invalid_requires_explicit_evidence():
    natural = _chat_completion_status(
        401, '{"error":{"message":"token expired"}}')
    assert natural["ok"] is False
    assert not natural.get("auth_invalid"), natural

    explicit = _chat_completion_status(
        401, '{"error":{"code":"invalid_api_key","message":"bad key"}}')
    assert explicit["ok"] is False
    assert explicit.get("auth_invalid") is True


def test_chat_completion_bool_or_float_business_code_is_not_success():
    for code in ("false", "0.0"):
        result = _chat_completion(
            '{"base_resp":{"status_code":%s,"status_msg":"bad"},'
            '"choices":[{"message":{"content":"hi"}}]}' % code)
        assert result["ok"] is False, code


def test_structured_denials_require_specific_evidence():
    cases = [
        (401, '{"error":{"type":"authorized_error","message":"login fail (1004)","http_code":401}}', "invalid"),
        (401, '{"error":{"type":"authorized_error","message":"login fail","code":1004}}', "invalid"),
        (401, '{"error":{"type":"invalid_request_error","message":"Invalid authentication credentials"}}', "invalid"),
        (401, '{"error":{"code":"authentication_failed"}}', "invalid"),
        (401, '{"error":{"code":"AuthenticationError","message":"The API key status is not active. Request id: req-1","param":"","type":"Unauthorized"}}', "invalid"),
        (401, '{"error":{"code":"AuthenticationError","message":"API KEY STATUS IS NOT ACTIVE"}}', "invalid"),
        (401, '{"error":{"code":"AuthenticationError","message":"Unauthorized"}}', "error"),
        (403, '{"request_id":"req-1","code":"AccessDenied","message":"IP access denied by API-Key restriction."}', "restricted"),
        (403, '{"error":{"code":"AccessDenied","message":"ip access denied by api key restriction"}}', "restricted"),
        (403, '{"code":"AccessDenied","message":"Access denied."}', "error"),
        (403, '{"error":{"type":"permission_error","message":"Workspace access denied"}}', "restricted"),
        (403, '{"error":{"code":"","message":"No permission to access group deepseek-v4-flash (request id: abc)","type":"new_api_error"}}', "restricted"),
        (403, '{"error":{"type":"permission_error","message":"No Permission To Access workspace"}}', "restricted"),
        (403, '{"error":{"type":"new_api_error","message":"该令牌无权限访问模型"}}', "restricted"),
        (401, '{"error":{"type":"invalid_request_error","message":"Unauthorized"}}', "error"),
        (401, '{"error":{"type":"authorized_error","http_code":401}}', "error"),
        (403, '{"error":{"type":"permission_error","message":"Forbidden"}}', "error"),
        (403, '{"error":{"type":"new_api_error"},"message":"无权限"}', "error"),
        (403, '{"message":"Workspace access denied"}', "error"),
        (401, '', "error"), (403, '', "error"),
    ]
    for status, body, expected in cases:
        for result in (llm_protocols._interpret_simple(_resp(status, body)),
                       llm_protocols._interpret_chat(_resp(status, body)),
                       _probe_responses(status, body)):
            assert result.status == expected, (status, body, result)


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
