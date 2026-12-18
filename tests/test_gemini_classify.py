"""Gemini 验证分类：403/429 的 restricted / invalid 判定与受限原因细分。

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
    def __init__(self, native_response, compat_response=None, compat_error=None):
        self._native = native_response
        self._compat = compat_response
        self._compat_error = compat_error
        self.native_calls = 0
        self.compat_calls = 0
        self.compat_urls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, params=None, headers=None, **kwargs):
        if "/openai/models" in url:
            self.compat_calls += 1
            self.compat_urls.append(url)
            if self._compat_error is not None:
                raise self._compat_error
            if self._compat is None:
                raise httpx.ConnectTimeout("compat endpoint unavailable")
            return self._compat
        self.native_calls += 1
        return self._native


def _probe_full(status, payload, compat_payload=None, compat_status=403,
                compat_error=None):
    native = httpx.Response(status, json=payload)
    compat = (httpx.Response(compat_status, json=compat_payload)
              if compat_payload is not None else None)
    client = _FakeClient(native, compat, compat_error)
    with patch.object(gemini, "make_client", lambda *a, **kw: client):
        result = gemini._probe(BASE_URL, "test-key")
    return result, client


def _probe(status, payload, compat_payload=None, compat_status=403, compat_error=None):
    result, _ = _probe_full(status, payload, compat_payload, compat_status, compat_error)
    return result


def _error(status, message, reason=None, code=None, details=None):
    payload = {
        "error": {
            "code": code if code is not None else status,
            "status": status,
            "message": message,
        }
    }
    if details is not None:
        payload["error"]["details"] = details
    elif reason:
        payload["error"]["details"] = [{
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": reason,
        }]
    return payload


GENERIC_DENIED = _error(
    "PERMISSION_DENIED", "Permission denied on the service.", reason="ACCESS_DENIED")


def test_service_disabled_is_restricted():
    result, client = _probe_full(403, _error(
        "PERMISSION_DENIED",
        "Generative Language API has not been used in project 123 before or it is disabled.",
        reason="SERVICE_DISABLED",
    ))
    assert result.status == "restricted"
    assert "未启用" in result.message
    assert "（SERVICE_DISABLED）" in result.message
    # 原生已给出具体根因，不应再补发 OpenAI 兼容端点请求。
    assert client.native_calls == 1
    assert client.compat_calls == 0


def test_access_denied_falls_back_to_other():
    result, client = _probe_full(403, _error(
        "PERMISSION_DENIED",
        "The caller does not have permission",
        reason="ACCESS_DENIED",
    ), compat_error=httpx.TimeoutException("timeout"))
    assert result.status == "restricted"
    assert "权限被拒绝" in result.message
    assert "（OTHER）" in result.message
    assert "ACCESS_DENIED" not in result.message
    assert client.compat_calls == 1


def test_permission_denied_status_without_reason_is_other():
    # details 缺失时，error.status 本身仍识别为受限，但括号只能展示 OTHER。
    result = _probe(403, _error("PERMISSION_DENIED", "The caller does not have permission"),
                    compat_error=httpx.ConnectError("unreachable"))
    assert result.status == "restricted"
    assert "（OTHER）" in result.message
    assert "PERMISSION_DENIED" not in result.message


def test_consumer_suspended_from_openai_compat_endpoint():
    result, client = _probe_full(
        403, GENERIC_DENIED,
        compat_payload=_error(
            "PERMISSION_DENIED",
            "Permission denied: Consumer 'projects/1' has been suspended.",
            reason="CONSUMER_SUSPENDED",
        ),
    )
    assert result.status == "restricted"
    assert result.message == "Key 有效，但权限被拒绝/项目受限（CONSUMER_SUSPENDED）"
    assert client.compat_calls == 1
    assert client.compat_urls == [BASE_URL + "/openai/models"]


def test_api_key_service_blocked_from_openai_compat_endpoint():
    result, client = _probe_full(
        403, GENERIC_DENIED,
        compat_payload=_error(
            "PERMISSION_DENIED",
            "Requests to this API are blocked.",
            reason="API_KEY_SERVICE_BLOCKED",
        ),
    )
    assert result.status == "restricted"
    assert "API Key 有效" in result.message
    assert "（API_KEY_SERVICE_BLOCKED）" in result.message
    assert client.compat_calls == 1


def test_api_key_http_referrer_blocked_from_openai_compat_endpoint():
    result, client = _probe_full(
        403, GENERIC_DENIED,
        compat_payload=_error(
            "PERMISSION_DENIED",
            "Requests from referer <empty> are blocked.",
            reason="API_KEY_HTTP_REFERRER_BLOCKED",
        ),
    )
    assert result.status == "restricted"
    assert "API Key 有效" in result.message
    assert "（API_KEY_HTTP_REFERRER_BLOCKED）" in result.message
    assert client.compat_calls == 1


def test_service_disabled_from_openai_compat_endpoint_keeps_hint():
    result, client = _probe_full(
        403, GENERIC_DENIED,
        compat_payload=_error(
            "PERMISSION_DENIED",
            "Gemini API has not been used in project 1 before or it is disabled.",
            reason="SERVICE_DISABLED",
        ),
    )
    assert result.status == "restricted"
    assert "未启用" in result.message
    assert "（SERVICE_DISABLED）" in result.message
    assert client.compat_calls == 1


def test_other_when_compat_unknown_or_fails_does_not_change_restricted():
    cases = [
        dict(compat_payload=_error("PERMISSION_DENIED", "x", reason="SOME_NEW_REASON")),
        dict(compat_payload=_error("PERMISSION_DENIED", "x")),  # 缺 reason
        dict(compat_status=500, compat_payload=_error("INTERNAL", "x")),
        dict(compat_error=httpx.ReadTimeout("timeout")),
    ]
    for kwargs in cases:
        result, client = _probe_full(403, GENERIC_DENIED, **kwargs)
        assert result.status == "restricted", kwargs
        assert "（OTHER）" in result.message, (kwargs, result.message)
        assert "ACCESS_DENIED" not in result.message
        assert client.compat_calls == 1


def test_details_top_level_nested_and_case_insensitive():
    # 顶层 details + 小写 reason
    result, client = _probe_full(403, {
        "status": "permission_denied",
        "message": "Permission denied",
        "details": [{"reason": "consumer_suspended"}],
    })
    assert result.status == "restricted"
    assert "（CONSUMER_SUSPENDED）" in result.message
    assert client.compat_calls == 0

    # 嵌套 details + 混合大小写 reason
    result, client = _probe_full(403, {
        "error": {
            "status": "PERMISSION_DENIED",
            "message": "Blocked",
            "details": [{
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "Api_Key_Http_Referrer_Blocked",
            }],
        },
    })
    assert result.status == "restricted"
    assert "（API_KEY_HTTP_REFERRER_BLOCKED）" in result.message
    assert client.compat_calls == 0

    # 更深一层 error.error.details + 小写 service_disabled
    result, client = _probe_full(403, {
        "error": {
            "status": "PERMISSION_DENIED",
            "message": "Disabled",
            "error": {"details": [{"reason": "service_disabled"}]},
        },
    })
    assert result.status == "restricted"
    assert "未启用" in result.message
    assert "（SERVICE_DISABLED）" in result.message
    assert client.compat_calls == 0


def test_unknown_reason_with_permission_denied_stays_error():
    # 未知 reason 仍按既有口径保留 error，不因 Restricted 原因展示而改变分流。
    result, client = _probe_full(
        403, _error("PERMISSION_DENIED", "Something changed", reason="BRAND_NEW_REASON"),
        compat_error=httpx.TimeoutException("timeout"),
    )
    assert result.status == "error"
    assert "BRAND_NEW_REASON" in result.message
    assert client.compat_calls == 0


def test_other_restricted_reason_value_displays_other():
    # 属于受限判定、但不在允许展示的 4 个具体值内 → 括号统一 OTHER。
    result, client = _probe_full(
        403, _error("PERMISSION_DENIED", "Requests from this IP are blocked.",
                    reason="API_KEY_IP_ADDRESS_BLOCKED"),
        compat_error=httpx.TimeoutException("timeout"),
    )
    assert result.status == "restricted"
    assert "（OTHER）" in result.message
    assert "API_KEY_IP_ADDRESS_BLOCKED" not in result.message
    assert client.compat_calls == 1


def test_details_without_reason_falls_back_other():
    result = _probe(
        403,
        _error("PERMISSION_DENIED", "Denied", details=[
            {"@type": "type.googleapis.com/google.rpc.LocalizedMessage", "message": "Denied"},
        ]),
        compat_error=httpx.TimeoutException("timeout"),
    )
    assert result.status == "restricted"
    assert "（OTHER）" in result.message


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
    result, client = _probe_full(
        403, _error("FORBIDDEN", "Something else went wrong", reason="UNKNOWN_REASON"))
    assert result.status == "error"
    assert "UNKNOWN_REASON" in result.message
    assert client.compat_calls == 0


def test_bare_403_is_error():
    result, client = _probe_full(403, {"message": "forbidden"})
    assert result.status == "error"
    assert client.compat_calls == 0


def test_html_success_is_error():
    response = httpx.Response(200, text="<html>gateway</html>")
    client = _FakeClient(response)
    with patch.object(gemini, "make_client", lambda *a, **kw: client):
        result = gemini._probe(BASE_URL, "test-key")
    assert result.status == "error"
    assert "非预期内容" in result.message


def test_empty_success_object_is_error():
    assert _probe(200, {}).status == "error"


def test_401_html_is_error():
    response = httpx.Response(401, text="<html>401 Unauthorized</html>")
    client = _FakeClient(response)
    with patch.object(gemini, "make_client", lambda *a, **kw: client):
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
