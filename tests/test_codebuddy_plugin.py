"""CodeBuddy 额度探针判定：严格业务码 0、5xx 与裸 403 契约。

运行：.venv/bin/python tests/test_codebuddy_plugin.py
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
    "codebuddy_plugin_test", LLM_DIR / "codebuddy" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

ENDPOINT = "https://copilot.tencent.com"
_CANDIDATES = ["www.codebuddy.cn"]
_OK_BODY = '{"code":0,"data":{"Response":{"Data":{"Accounts":[]}}}}'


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
        return plugin._probe_quota(
            ENDPOINT, "access-token", "uid-1", "", _CANDIDATES)


def test_integer_code_zero_is_ok():
    verdict, quota, domain, status = _probe(200, _OK_BODY)
    assert verdict == "ok"
    assert domain == "www.codebuddy.cn"
    assert status == 200


def test_bool_code_false_is_not_ok():
    body = '{"code":false,"data":{"Response":{"Data":{"Accounts":[]}}}}'
    assert _probe(200, body)[0] != "ok"


def test_float_and_string_code_zero_are_not_ok():
    for code in ("0.0", '"0"'):
        body = ('{"code":%s,"data":{"Response":{"Data":{"Accounts":[]}}}}' % code)
        assert _probe(200, body)[0] != "ok", code


def test_200_without_expected_structure_is_unknown():
    for body in ("{}", '{"code":0}', '{"code":0,"data":[]}', "<html>gateway</html>"):
        assert _probe(200, body)[0] == "unknown", body


def test_500_is_unknown():
    assert _probe(500, '{"code":500,"message":"upstream"}')[0] == "unknown"


def test_bare_403_is_unknown():
    for body in ("", "<html><title>403 Forbidden</title></html>",
                 '{"code":403,"message":"Forbidden"}',
                 '{"message":"upstream failure"}'):
        assert _probe(403, body)[0] == "unknown", body


def test_403_auth_evidence_is_auth_failed():
    assert _probe(403, '{"error":"invalid token"}')[0] == "auth_failed"
    assert _probe(403, '{"error":"token expired"}')[0] == "auth_failed"


def test_bare_401_is_unknown():
    for body in ("", "{}", '{"message":"Unauthorized"}',
                 '{"error":"authentication failed"}',
                 "<html>401</html>"):
        assert _probe(401, body)[0] == "unknown", body


def test_non_json_plain_text_fallback():
    """非 JSON 响应只认机器码形状标记，不接受自然语言短语 / WAF HTML。"""
    for body in ("invalid token", "token expired",
                 "<html>WAF: invalid token</html>",
                 "<html>token expired</html>",
                 "<html>401 Unauthorized</html>"):
        assert _probe(401, body)[0] == "unknown", body
        assert _probe(403, body)[0] == "unknown", body
    for body in ("invalid_token", "token_expired",
                 "invalid_api_key", "invalid_client"):
        assert _probe(401, body)[0] == "auth_failed", body
        assert _probe(403, body)[0] == "auth_failed", body


def test_401_auth_evidence_is_auth_failed():
    assert _probe(401, '{"error":"invalid token"}')[0] == "auth_failed"
    assert _probe(401, '{"error":"token expired"}')[0] == "auth_failed"


def test_unicode_escaped_evidence_is_auth_failed():
    """原始 JSON 里是 \\uXXXX 转义，解析后的字符串值仍是明确证据。"""
    for status in (401, 403):
        body = '{"error":"\\u767b\\u5f55\\u6001\\u65e0\\u6548"}'
        assert _probe(status, body)[0] == "auth_failed", (status, body)
        nested = ('{"data":{"errors":[{"message":'
                  '"\\u4ee4\\u724c\\u5df2\\u8fc7\\u671f"}]}}')
        assert _probe(status, nested)[0] == "auth_failed", (status, nested)


def test_generic_auth_words_are_not_evidence():
    for body in (
        '{"error":"Unauthorized"}',
        '{"error":"unauthorized"}',
        '{"message":"Forbidden"}',
        '{"error":"authentication failed"}',
        '{"error":"invalid credentials"}',
    ):
        assert _probe(401, body)[0] == "unknown", body


def _jwt(payload):
    import base64
    raw = base64.urlsafe_b64encode(
        json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{raw}."


def _verify(status, body, access=None):
    response = FakeResponse(status, body)
    access = access or _jwt({"exp": 4102444800})   # 2100 年，尚未过期
    with patch.object(plugin, "make_client", lambda *a, **k: FakeClient(response)):
        return plugin._verify({"access_token": access, "uid": "uid-1",
                               "domain": "www.codebuddy.cn"})


def test_json_machine_code_evidence_is_auth_failed():
    """JSON 响应中的机器码凭据无效证据与纯文本兜底同口径命中。"""
    for marker in ("invalid_api_key", "invalid_client", "invalid_grant",
                   "unauthorized_client", "invalid_credentials"):
        for status in (401, 403):
            for body in (json.dumps({"error": marker}),
                         json.dumps({"error": {"code": marker}}),
                         json.dumps([marker])):
                verdict, _quota, _domain, code = _probe(status, body)
                assert verdict == "auth_failed", (status, marker, body, verdict)
                assert code == status, (status, marker, body, code)
                result = _verify(status, body)
                assert result.status == "invalid", (status, marker, body, result)
                assert f"上游返回 {status}" in result.message, result.message


def test_top_level_json_array_and_string_evidence():
    """顶层 JSON 数组 / 字符串解析后的值参与证据匹配（含 Unicode 转义）。"""
    for status in (401, 403):
        for body in (
            '["\\u767b\\u5f55\\u6001\\u65e0\\u6548"]',
            '["invalid token"]',
            '"\\u767b\\u5f55\\u6001\\u65e0\\u6548"',
            '"invalid token"',
        ):
            verdict, _quota, _domain, code = _probe(status, body)
            assert verdict == "auth_failed", (status, body, verdict)
            assert code == status, (status, body, code)
            result = _verify(status, body)
            assert result.status == "invalid", (status, body, result)
    # 非 JSON 自然语言仍不认；合法但无证据的 JSON 值仍 unknown
    for body in ("invalid token", "token expired", "123", "true", "null",
                 '""', "[]"):
        assert _probe(401, body)[0] == "unknown", body


def test_json_cross_field_concatenation_is_not_evidence():
    """JSON 证据按单个字符串值匹配，不得跨字段拼接出人为短语。"""
    for status in (401, 403):
        for body in (
            '{"error":"invalid","field":"token"}',
            '{"error":"token","field":"expired"}',
            '{"error":"invalid","details":{"reason":"token"}}',
            '["invalid", "token"]',
            '["token", "expired"]',
        ):
            verdict, _quota, _domain, code = _probe(status, body)
            assert verdict == "unknown", (status, body, verdict)
            assert code == 0, (status, body, code)
            result = _verify(status, body)
            assert result.status == "valid", (status, body, result)
            assert "本地校验（未联网）：登录态有效" in result.message, (
                status, body, result.message)
        # 单个字符串值内命中（大小写不敏感、可嵌在更长文案中）仍是证据
        for body in (
            '{"error":"INVALID TOKEN"}',
            '{"error":{"detail":"Token Expired"}}',
            '{"error":"invalid","detail":"invalid token"}',
            '["token expired"]',
        ):
            assert _probe(status, body)[0] == "auth_failed", (status, body)


def test_verify_message_uses_actual_upstream_status():
    for code in (401, 403):
        access = _jwt({"exp": 4102444800})   # 2100 年，尚未过期
        with patch.object(plugin, "_probe_quota",
                          lambda *a, **k: ("auth_failed", None, "", code)):
            result = plugin._verify(
                {"access_token": access, "uid": "uid-1",
                 "domain": "www.codebuddy.cn"})
        assert result.status == "invalid", result
        assert f"上游返回 {code}" in result.message, result.message
        assert f"上游返回 {401 if code == 403 else 403}" not in result.message, (
            result.message)

    # accessToken / refreshToken 都过期：仍显示实际 403
    with patch.object(plugin, "_probe_quota",
                      lambda *a, **k: ("auth_failed", None, "", 403)):
        result = plugin._verify(
            {"access_token": "not-a-jwt", "uid": "uid-1",
             "domain": "www.codebuddy.cn"})
    assert result.status == "invalid", result
    assert "上游返回 403" in result.message, result.message
    assert "401" not in result.message, result.message


def test_refresh_token_does_not_override_auth_failed():
    """携带未过期 refresh_token 时，401/403 明确凭据无效证据仍判 invalid。"""
    unexpired = _jwt({"exp": 4102444800})
    expired = _jwt({"exp": 1})
    for status in (401, 403):
        for body in (json.dumps({"error": "invalid_client"}),
                     json.dumps({"error": {"code": "invalid_token"}}),
                     json.dumps(["invalid_grant"])):
            response = FakeResponse(status, body)
            with patch.object(plugin, "make_client",
                              lambda *a, **k: FakeClient(response)):
                for access, access_expired in ((unexpired, False), (expired, True)):
                    result = plugin._verify({
                        "access_token": access, "refresh_token": unexpired,
                        "uid": "uid-1", "domain": "www.codebuddy.cn"})
                    assert result.status == "invalid", (
                        status, body, access, result)
                    assert f"上游返回 {status}" in result.message, result.message
                    assert "refreshToken" not in result.message, result.message
                    if access_expired:
                        assert "accessToken 已过期" in result.message, (
                            result.message)
                    else:
                        assert "accessToken 已过期" not in result.message, (
                            result.message)
                    assert unexpired not in json.dumps(
                        {"message": result.message,
                         "account_info": result.account_info},
                        ensure_ascii=False)


def test_local_fallback_ignores_refresh_token():
    """联网未知时仅按 access_token 的 exp 回退，refresh_token 不改变结论。"""
    unexpired = _jwt({"exp": 4102444800})
    expired = _jwt({"exp": 1})
    cases = (
        (unexpired, unexpired, "valid", "本地校验（未联网）"),
        (expired, unexpired, "invalid", "accessToken 已过期"),
        ("not-a-jwt", unexpired, "error", "无法解析 JWT 到期时间"),
    )
    for access, refresh, expected, needle in cases:
        with patch.object(plugin, "_probe_quota",
                          lambda *a, **k: ("unknown", None, "", 0)):
            result = plugin._verify({
                "access_token": access, "refresh_token": refresh,
                "uid": "uid-1", "domain": "www.codebuddy.cn"})
        assert result.status == expected, (access, refresh, result)
        assert needle in result.message, result.message
        assert "refreshToken" not in result.message, result.message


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
