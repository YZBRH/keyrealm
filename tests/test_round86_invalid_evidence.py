"""Round 86 回归：明确鉴权失败被归为 error 的凭据无效证据补全。

覆盖真实分组重验里落入 ``error`` 的明确鉴权失败：
1. OpenRouter 401 ``{"error":{"message":"User not found.","code":401}}``；
2. SiliconFlow / 兼容接口 401 ``{"code":30014,"message":"Token is invalid."}``；
3. DashScope 401 ``InvalidApiKey`` / ``Invalid API-key provided.``；
4. Ark 401 ``AuthenticationError`` / ``The API key doesn't exist``；
5. GLM 401 ``code=1000 身份验证失败``；
6. NewAPI 401 ``type=new_api_error`` + ``Invalid token (request id: …)``
   （裸 ``Invalid token`` 仍保持泛化文案，不判 invalid）；
7. 兼容接口 401 ``invalid key`` / 印尼语 ``API key tidak valid …``；
8. 兼容接口 400 ``type=expired_key``；
9. Gemini 401 ``status=UNAUTHENTICATED`` + ``reason=ACCOUNT_STATE_INVALID``：
   ``reason`` 不能遮蔽 ``status``。

同时覆盖负例：泛化 401/403 文案、HTML/WAF 页面、跨字段 JSON 仍判 ``error``。

运行：.venv/bin/python tests/test_round86_invalid_evidence.py
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

import llm_protocols  # noqa: E402


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_openrouter = _load("plugins/llm/openrouter/plugin.py", "r86_openrouter")
_gemini = _load("plugins/llm/gemini/plugin.py", "r86_gemini")
_siliconflow = _load("plugins/llm/siliconflow/plugin.py", "r86_siliconflow")
_dashscope = _load("plugins/llm/dashscope/plugin.py", "r86_dashscope")
_ark = _load("plugins/llm/ark/plugin.py", "r86_ark")
_glm = _load("plugins/llm/glm/plugin.py", "r86_glm")
_newapi = _load("plugins/llm/newapi/plugin.py", "r86_newapi")
_openai_compatible = _load(
    "plugins/llm/openai_compatible/plugin.py", "r86_openai_compatible")


class _Client:
    """按预设响应返回，并记录请求 URL。"""

    def __init__(self, response):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        return self.response

    def get(self, url, *args, **kwargs):
        self.calls.append(("GET", url))
        return self.response

    def post(self, url, *args, **kwargs):
        self.calls.append(("POST", url))
        return self.response


def _response(status: int, body):
    request = httpx.Request("GET", "http://relay.example/v1/models")
    if isinstance(body, str):
        return httpx.Response(status, text=body, request=request)
    return httpx.Response(status, text=json.dumps(body, ensure_ascii=False),
                          request=request)


# 401/403 与 400 都应识别的明确凭据无效文案（逐条来自真实重验响应）。
_EXPLICIT_INVALID_BODIES = (
    # SiliconFlow / 兼容接口
    '{"code":30014,"data":null,"message":"Token is invalid."}',
    # DashScope：code 是驼峰 InvalidApiKey，message 用连字符 API-key
    '{"request_id":"req-1","code":"InvalidApiKey","message":"Invalid API-key provided."}',
    # Ark：AuthenticationError + API key doesn't exist
    '{"error":{"code":"AuthenticationError","message":"The API key doesn\'t exist. '
    'Request id: req-1","param":"","type":"Unauthorized"}}',
    # GLM：code 1000 + 中文固定文案
    '{"error":{"code":"1000","message":"身份验证失败。"}}',
    # NewAPI：type=new_api_error + Invalid token 固定文案（带 request id）
    '{"error":{"code":"","message":"Invalid token (request id: req-1)",'
    '"type":"new_api_error"}}',
    '{"error":{"code":"","message":"Invalid token","type":"new_api_error"}}',
    # 兼容接口：空格形式 invalid key
    '{"error":"invalid key"}',
    # 兼容接口：印尼语「API key tidak valid …」
    '{"error":{"message":"API key tidak valid atau sudah tidak aktif",'
    '"type":"invalid_request_error"}}',
    # api key does not exist 变体
    '{"error":{"message":"The API key does not exist."}}',
)

_EXPLICIT_400_BODIES = (
    # 兼容接口 400：type=expired_key / message 里的 Expired Key
    '{"error":{"message":"Authentication Error - Expired Key. Key Expiry time '
    '2026-11-09 17:16:13+00:00 and current time 2026-12-17 17:03:17+00:00",'
    '"type":"expired_key","param":"x","code":"400"}}',
)


def test_shared_probes_recognize_explicit_invalid_evidence():
    for status in (401, 403, 400):
        for body in _EXPLICIT_INVALID_BODIES:
            simple = llm_protocols._interpret_simple(_response(status, body))
            chat = llm_protocols._interpret_chat(_response(status, body))
            assert simple.status == "invalid", (status, body, simple)
            assert chat.status == "invalid", (status, body, chat)

    for body in _EXPLICIT_400_BODIES:
        simple = llm_protocols._interpret_simple(_response(400, body))
        chat = llm_protocols._interpret_chat(_response(400, body))
        assert simple.status == "invalid", (body, simple)
        assert chat.status == "invalid", (body, chat)
        assert "HTTP 400 鉴权失败" in simple.message


def test_shared_probes_generic_401_403_stay_error():
    generic = (
        '{"error":{"message":"Unauthorized"}}',
        '{"error":{"message":"token expired"}}',
        '{"error":{"message":"authentication failed"}}',
        '{"error":{"message":"invalid credentials"}}',
        '{"error":{"message":"Invalid token"}}',
        '{"error":{"message":"Invalid token scope"}}',
        '{"error":"invalid","field":"api key"}',
        '["invalid", "api key"]',
        '{"error":"token is","field":"invalid"}',
        '{"error":{"code":401,"message":"authentication failed"}}',
        '{"error":{"message":"Forbidden"}}',
        '{"error":{"type":"forbidden","message":"Request not allowed"}}',
        '{"code":"GROUP_NOT_ALLOWED","message":"API Key 所属专属分组不再允许当前用户使用"}',
    )
    for status in (401, 403):
        for body in generic:
            simple = llm_protocols._interpret_simple(_response(status, body))
            chat = llm_protocols._interpret_chat(_response(status, body))
            assert simple.status == "error", (status, body, simple)
            assert chat.status == "error", (status, body, chat)


def test_shared_probes_html_and_waf_pages_stay_error():
    pages = (
        "<html><title>403 Forbidden</title>Access denied: Token is invalid</html>",
        "<html><body>Unauthorized: invalid key / invalid api-key</body></html>",
        "服务不可用：身份验证失败",
        "plain text token expired",
        "",
        "{}",
    )
    for status in (401, 403):
        for body in pages:
            simple = llm_protocols._interpret_simple(_response(status, body))
            assert simple.status == "error", (status, body, simple)
    # 400 的既有口径是 raw snippet 上的 _AUTH_FAILURE_MESSAGES（含 token expired）；
    # HTML / 非鉴权正文仍判 error。
    for body in ("<html>403 Forbidden</html>", "plain text gateway error", ""):
        assert llm_protocols._interpret_simple(_response(400, body)).status == "error", body
        assert llm_protocols._interpret_chat(_response(400, body)).status == "error", body


def test_shared_400_generic_stays_error():
    for body in (
        '{"error":{"message":"Invalid token"}}',
        '{"error":{"message":"model not found"}}',
        '{"error":"invalid","field":"api key"}',
        '{"error":{"message":"invalid request"}}',
    ):
        assert llm_protocols._interpret_simple(_response(400, body)).status == "error", body
        assert llm_protocols._interpret_chat(_response(400, body)).status == "error", body


def test_newapi_bare_invalid_token_not_evidence_without_new_api_error():
    for status in (400, 401, 403):
        for body in (
            '{"error":{"message":"Invalid token"}}',
            '{"error":{"message":"Invalid token (request id: req-1)"}}',
            '{"error":{"message":"Invalid token","type":"other_error"}}',
        ):
            assert llm_protocols._interpret_simple(_response(status, body)).status == "error", (
                status, body)
            assert llm_protocols._interpret_chat(_response(status, body)).status == "error", (
                status, body)


# ── 插件验证路径 ─────────────────────────────────────────

def _verify_plugin(plugin, data, status, body):
    client = _Client(_response(status, body))
    with patch.object(llm_protocols, "make_client", lambda *a, **k: client):
        result = plugin.verify(data)
    return result, client


def test_siliconflow_401_token_is_invalid_is_invalid():
    result, _ = _verify_plugin(
        _siliconflow,
        {"api_key": "sk-test", "base_url": "https://api.siliconflow.cn/v1"},
        401, '{"code":30014,"data":null,"message":"Token is invalid."}',
    )
    assert result.status == "invalid", result


def test_dashscope_401_invalid_api_key_is_invalid():
    result, _ = _verify_plugin(
        _dashscope,
        {"api_key": "sk-test",
         "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
        401,
        '{"request_id":"req-1","code":"InvalidApiKey",'
        '"message":"Invalid API-key provided."}',
    )
    assert result.status == "invalid", result


def test_ark_401_api_key_doesnt_exist_is_invalid():
    result, _ = _verify_plugin(
        _ark,
        {"api_key": "sk-test", "base_url": "https://ark.cn-beijing.volces.com/api/v3"},
        401,
        '{"error":{"code":"AuthenticationError","message":"The API key doesn\'t exist. '
        'Request id: req-1","param":"","type":"Unauthorized"}}',
    )
    assert result.status == "invalid", result


def test_ark_401_api_key_status_not_active_is_invalid():
    result, _ = _verify_plugin(
        _ark,
        {"api_key": "sk-test", "base_url": "https://ark.cn-beijing.volces.com/api/v3"},
        401,
        '{"error":{"code":"AuthenticationError","message":"The API key status is not active. '
        'Request id: req-1","param":"","type":"Unauthorized"}}',
    )
    assert result.status == "invalid", result


def test_dashscope_403_ip_restriction_is_restricted():
    result, _ = _verify_plugin(
        _dashscope,
        {"api_key": "sk-test",
         "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
        403,
        '{"request_id":"req-1","code":"AccessDenied",'
        '"message":"IP access denied by API-Key restriction."}',
    )
    assert result.status == "restricted", result
    assert "IP" in result.message


def test_glm_401_chinese_auth_failure_is_invalid():
    # probe_model 留空时需要先选模型；这里强制走不需要模型的 /models 探针。
    with patch.object(_glm, "resolve_chat_model", lambda *a, **k: ""):
        result, _ = _verify_plugin(
            _glm,
            {"api_key": "sk-test", "base_url": "https://open.bigmodel.cn/api/paas/v4"},
            401, '{"error":{"code":"1000","message":"身份验证失败。"}}',
        )
    assert result.status == "invalid", result


def test_newapi_401_invalid_token_is_invalid():
    result, client = _verify_plugin(
        _newapi,
        {"api_key": "sk-test", "base_url": "https://relay.example/v1"},
        401,
        '{"error":{"code":"","message":"Invalid token (request id: req-1)",'
        '"type":"new_api_error"}}',
    )
    assert result.status == "invalid", result
    assert len(client.calls) == 1, client.calls


def test_openai_compatible_401_and_400_invalid_evidence_is_invalid():
    data = {"api_key": "sk-test", "base_url": "https://relay.example/v1",
            "api_style": "openai"}
    cases = (
        (401, '{"error":"invalid key"}'),
        (401, '{"error":{"message":"API key tidak valid atau sudah tidak aktif",'
              '"type":"invalid_request_error"}}'),
        (400, '{"error":{"message":"Authentication Error - Expired Key. Key Expiry time '
              '2026-11-09 17:16:13+00:00 and current time 2026-12-17 17:03:17+00:00",'
              '"type":"expired_key","param":"x","code":"400"}}'),
    )
    for status, body in cases:
        result, client = _verify_plugin(_openai_compatible, data, status, body)
        assert result.status == "invalid", (status, body, result)
        assert len(client.calls) == 1, (status, body, client.calls)


# ── OpenRouter /auth/key ─────────────────────────────────

def _openrouter_probe(status: int, body):
    response = _response(status, body)
    client = _Client(response)
    with patch.object(_openrouter, "make_client", lambda *a, **k: client):
        return _openrouter._probe_auth_key("https://openrouter.ai/api/v1", "sk-test")


def test_openrouter_401_user_not_found_is_invalid():
    body = '{"error":{"message":"User not found.","code":401}}'
    for status in (401, 403):
        result = _openrouter_probe(status, body)
        assert result.status == "invalid", (status, result)


def test_openrouter_200_user_not_found_stays_error():
    # 200 不走 invalid 证据分支；非预期成功结构应判 error。
    result = _openrouter_probe(200, '{"error":{"message":"User not found.","code":401}}')
    assert result.status == "error", result


def test_openrouter_generic_401_403_and_html_stay_error():
    for status in (401, 403):
        for body in (
            '{"error":{"message":"Unauthorized"}}',
            '{"error":{"message":"Invalid token"}}',
            '{"error":"invalid credentials"}',
            '{"error":"invalid","field":"api key"}',
            '["invalid", "api key"]',
            "<html><title>403 Forbidden</title>User not found.</html>",
            "plain text user not found",
        ):
            result = _openrouter_probe(status, body)
            assert result.status == "error", (status, body, result)


# ── Gemini ───────────────────────────────────────────────

def _gemini_probe(status: int, payload):
    response = _response(status, payload)
    client = _Client(response)
    with patch.object(_gemini, "make_client", lambda *a, **k: client):
        return _gemini._probe(
            "https://generativelanguage.googleapis.com/v1beta", "test-key")


def _account_state_payload(status: str):
    return {
        "error": {
            "code": 401,
            "message": ("The bound service account is deleted or disabled. "
                        "The service account bound to the API key must be active."),
            "status": status,
            "details": [
                {"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                 "reason": "ACCOUNT_STATE_INVALID",
                 "domain": "googleapis.com"},
            ],
        }
    }


def test_gemini_account_state_invalid_with_unauthenticated_is_invalid():
    for status in (401, 403):
        result = _gemini_probe(status, _account_state_payload("UNAUTHENTICATED"))
        assert result.status == "invalid", (status, result)


def test_gemini_account_state_invalid_without_unauthenticated_not_invalid():
    # reason=ACCOUNT_STATE_INVALID 单独出现、error.status 不是 UNAUTHENTICATED：
    # 不得据此判 invalid（保持 error，不误伤原有分流）。
    for status in (401, 403):
        result = _gemini_probe(status, _account_state_payload("PERMISSION_DENIED"))
        assert result.status == "error", (status, result)


def test_gemini_generic_401_stays_error():
    for payload in (
        {"error": {"code": 401, "message": "Unauthorized"}},
        {"error": {"code": 401, "status": "PERMISSION_DENIED",
                   "message": "Request had invalid authentication credentials."}},
        "<html>401 Unauthorized</html>",
    ):
        result = _gemini_probe(401, payload)
        assert result.status == "error", (payload, result)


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
