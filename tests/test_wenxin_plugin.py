"""百度文心 OAuth 换 token 判定：2xx + access_token、5xx、invalid_client 分层。

运行：.venv/bin/python tests/test_wenxin_plugin.py
"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

_spec = importlib.util.spec_from_file_location(
    "wenxin_plugin_test", LLM_DIR / "wenxin" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

BASE_URL = "https://aip.baidubce.com"


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = body

    def json(self):
        return json.loads(self.text)


class FakeClient:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, *args, **kwargs):
        return self._response


def _probe(status, body):
    response = FakeResponse(status, body)
    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient(response)):
        return plugin._probe(BASE_URL, "client-id", "client-secret")


def test_success_requires_2xx_and_nonempty_token():
    result = _probe(200, '{"access_token":"tok-1","expires_in":2592000}')
    assert result.status == "valid"
    assert result.account_info == {"expires_in": 2592000}


def test_200_without_token_is_error():
    for body in ("{}", '{"expires_in":100}', '{"access_token":true}'):
        assert _probe(200, body).status == "error", body


def test_html_200_is_error():
    assert _probe(200, "<html>gateway</html>").status == "error"


def test_500_with_error_is_error_not_invalid():
    for body in ('{"error":"server_error"}', '{"error":"invalid_client"}'):
        result = _probe(500, body)
        assert result.status == "error", body
        assert "服务端故障" in result.message


def test_400_invalid_client_is_invalid():
    result = _probe(400, '{"error":"invalid_client","error_description":"unknown client id"}')
    assert result.status == "invalid"
    assert "凭证无效" in result.message


def test_400_other_error_is_error():
    assert _probe(400, '{"error":"invalid_request"}').status == "error"


def test_non_2xx_with_token_is_not_valid():
    for status in (400, 401, 403, 500):
        assert _probe(status, '{"access_token":"tok-1"}').status != "valid", status


def test_bare_401_403_is_error():
    for status in (401, 403):
        for body in ("", "{}", "<html>Unauthorized</html>",
                     '{"message":"upstream failure"}'):
            assert _probe(status, body).status == "error", (status, body)


def test_generic_auth_wording_is_error_not_invalid():
    """泛化认证状态词（WAF / 网关常这么写）不算凭据无效证据。"""
    for status in (401, 403):
        for body in (
            '{"error":"unauthorized"}',
            '{"error":"UNAUTHENTICATED"}',
            '{"error_description":"authentication failed"}',
            '{"message":"鉴权失败"}',
            '{"error":"invalid credentials"}',
        ):
            result = _probe(status, body)
            assert result.status == "error", (status, body, result.status)


def test_explicit_credential_error_is_invalid():
    for body in (
        '{"error":"invalid_api_key"}',
        '{"error":"invalid_client"}',
        '{"error_description":"invalid api key"}',
        '{"message":"invalid secret"}',
    ):
        assert _probe(401, body).status == "invalid", body


def test_bare_401_generic_is_error():
    result = _probe(401, '{"error":"unauthorized"}')
    assert result.status == "error"
    assert "凭证无效" not in result.message


def test_get_access_token_requires_2xx():
    token, error = _get_token(400, '{"access_token":"tok-1"}')
    assert token is None and error
    token, error = _get_token(200, '{"access_token":"tok-1"}')
    assert token == "tok-1" and error is None


def test_get_access_token_invalid_client_message():
    token, error = _get_token(400, '{"error":"invalid_client"}')
    assert token is None
    assert "鉴权失败" in error


def test_get_access_token_generic_auth_wording_not_auth_failed():
    for status in (401, 403):
        for body in (
            '{"error":"unauthorized"}',
            '{"error_description":"authentication failed"}',
            '{"message":"鉴权失败"}',
        ):
            token, error = _get_token(status, body)
            assert token is None
            assert "鉴权失败" not in error, (status, body, error)
            assert f"HTTP {status}" in error, (status, body, error)


def _get_token(status, body):
    response = FakeResponse(status, body)
    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient(response)):
        return plugin._get_access_token(BASE_URL, "client-id", "client-secret")


def _chat(status, body, model="ernie-3.5-8k"):
    """走 chat 操作：跳过换 token，直接注入聊天端点响应。"""
    response = FakeResponse(status, body)
    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient(response)), \
            patch.object(plugin, "_get_access_token", lambda *a, **k: ("tok-1", None)):
        return plugin.run_action(
            "chat",
            {"model": model, "messages": [{"role": "user", "content": "hi"}]},
            {"api_key": "client-id", "secret_key": "client-secret"},
        )


def test_chat_non_2xx_with_result_is_not_success():
    for status in (403, 500):
        result = _chat(status, '{"result":"伪成功回答"}')
        assert result.get("ok") is False, (status, result)
        assert "output" not in result, (status, result)
        assert "伪成功回答" not in json.dumps(result, ensure_ascii=False), (status, result)


def test_chat_200_with_result_is_success():
    result = _chat(200, '{"result":"正常回答"}')
    assert result.get("ok") is True
    assert result.get("output") == "正常回答"


def test_chat_keeps_existing_error_texts():
    result = _chat(500, '{"error_code":18,"error_msg":"qps limit"}')
    assert result.get("ok") is False
    assert result.get("error") == "18: qps limit"
    result = _chat(403, "{}")
    assert result.get("ok") is False
    assert result.get("error") == "HTTP 403"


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
