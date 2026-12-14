"""Gemini 验证分类：403/429 的 restricted / invalid 判定。

运行：.venv/bin/python tests/test_gemini_classify.py
"""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

_spec = importlib.util.spec_from_file_location(
    "gemini_plugin_classify", ROOT / "plugins" / "llm" / "gemini" / "plugin.py")
gemini = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gemini)

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class _FakeClient:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, params=None):
        return self._response


def _probe(status, payload):
    response = httpx.Response(status, json=payload)
    with patch.object(gemini, "make_client", lambda: _FakeClient(response)):
        return gemini._probe(BASE_URL, "test-key")


def _error(status, message, reason=None, code=None):
    payload = {
        "error": {
            "code": code if code is not None else status,
            "status": status,
            "message": message,
        }
    }
    if reason:
        payload["error"]["details"] = [{"reason": reason}]
    return payload


def test_service_disabled_is_restricted():
    result = _probe(403, _error(
        "PERMISSION_DENIED",
        "Generative Language API has not been used in project 123 before or it is disabled.",
        reason="SERVICE_DISABLED",
    ))
    assert result.status == "restricted"
    assert "未启用" in result.message
    assert "SERVICE_DISABLED" in result.message


def test_access_denied_is_restricted():
    result = _probe(403, _error(
        "PERMISSION_DENIED",
        "The caller does not have permission",
        reason="ACCESS_DENIED",
    ))
    assert result.status == "restricted"
    assert "权限被拒绝" in result.message
    assert "ACCESS_DENIED" in result.message


def test_permission_denied_status_without_reason_is_restricted():
    # details 缺失时，error.status 本身就要能识别为「权限受限」。
    result = _probe(403, _error("PERMISSION_DENIED", "The caller does not have permission"))
    assert result.status == "restricted"
    assert "PERMISSION_DENIED" in result.message


def test_leaked_key_is_invalid():
    result = _probe(403, _error(
        "PERMISSION_DENIED",
        "This API key was reported as leaked. Please use another API key.",
        reason="ACCESS_DENIED",
    ))
    assert result.status == "invalid"


def test_api_key_not_valid_is_invalid():
    result = _probe(400, _error(
        "INVALID_ARGUMENT",
        "API key not valid. Please pass a valid API key.",
        reason="API_KEY_INVALID",
    ))
    assert result.status == "invalid"


def test_rate_limit_is_restricted():
    result = _probe(429, _error(
        "RESOURCE_EXHAUSTED",
        "You exceeded your current quota, please check your plan and billing details.",
    ))
    assert result.status == "restricted"
    assert "限流" in result.message
    assert "未能确认" in result.message


def test_success_does_not_add_model_count():
    # 模型列表不作为附加信息展示；没有组织字段时 account_info 为空
    result = _probe(200, {"models": [{"name": "models/gemini-2.5-flash"}]})
    assert result.status == "valid"
    assert result.account_info is None


def test_success_keeps_org_info():
    result = _probe(200, {"models": [], "org_id": "org-1"})
    assert result.status == "valid"
    assert result.account_info == {"org_id": "org-1"}


def test_failed_precondition_region_is_error():
    result = _probe(400, _error(
        "FAILED_PRECONDITION",
        "User location is not supported for the API use.",
    ))
    assert result.status == "error"
    assert "地区" in result.message


def test_unknown_403_is_error():
    result = _probe(403, _error("FORBIDDEN", "Something else went wrong", reason="UNKNOWN_REASON"))
    assert result.status == "error"
    assert "UNKNOWN_REASON" in result.message


def test_html_success_is_error():
    response = httpx.Response(200, text="<html>gateway</html>")
    with patch.object(gemini, "make_client", lambda: _FakeClient(response)):
        result = gemini._probe(BASE_URL, "test-key")
    assert result.status == "error"
    assert "非预期内容" in result.message


def test_empty_success_object_is_error():
    assert _probe(200, {}).status == "error"


def test_401_html_is_error():
    response = httpx.Response(401, text="<html>401 Unauthorized</html>")
    with patch.object(gemini, "make_client", lambda: _FakeClient(response)):
        result = gemini._probe(BASE_URL, "test-key")
    assert result.status == "error"


def test_401_google_error_is_invalid():
    result = _probe(401, _error(
        "UNAUTHENTICATED", "Request had invalid authentication credentials."))
    assert result.status == "invalid"


def test_401_generic_error_is_error():
    """401 + 普通 error dict 但没有明确凭据无效证据 → error。"""
    for payload in (
        {"error": {}},
        {"error": {"message": "Unauthorized"}},
        {"error": {"code": 401, "status": "PERMISSION_DENIED",
                   "message": "authentication failed"}},
    ):
        result = _probe(401, payload)
        assert result.status == "error", (payload, result.status)


def test_401_api_key_invalid_reason_is_invalid():
    result = _probe(401, _error(
        "INVALID_ARGUMENT", "API key not valid", reason="API_KEY_INVALID"))
    assert result.status == "invalid"


def test_500_is_error():
    result = _probe(500, _error("INTERNAL", "upstream failure"))
    assert result.status == "error"
    assert "服务端故障" in result.message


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
