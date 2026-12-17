"""SiliconFlow 验证路径：`probe_openai_models` 的成功结构 / 5xx / 401-403 契约。

运行：.venv/bin/python tests/test_siliconflow_plugin.py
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

import llm_protocols  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "siliconflow_plugin_test", LLM_DIR / "siliconflow" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

BASE_URL = "https://api.siliconflow.cn/v1"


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

    def request(self, method, url, **kwargs):
        return self._response


def _verify(status, body):
    response = FakeResponse(status, body)
    with patch.object(llm_protocols, "make_client",
                      lambda *a, **k: FakeClient(response)), \
            patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
        return plugin.verify({"base_url": BASE_URL, "api_key": "sk-test"})


def test_models_list_is_valid():
    result = _verify(200, '{"object":"list","data":[{"id":"Qwen/Qwen3-8B"}]}')
    assert result.status == "valid"


def test_empty_models_list_is_valid():
    result = _verify(200, '{"object":"list","data":[]}')
    assert result.status == "valid"


def test_html_200_is_error():
    result = _verify(200, "<html><body>gateway</body></html>")
    assert result.status == "error"


def test_empty_object_200_is_error():
    assert _verify(200, "{}").status == "error"


def test_success_false_200_is_error():
    assert _verify(200, '{"success":false}').status == "error"


def test_500_is_error():
    result = _verify(500, '{"error":{"message":"Insufficient balance"}}')
    assert result.status == "error"
    assert "服务端故障" in result.message


def test_bare_401_is_error():
    for body in ("", "{}", "<html>401</html>"):
        assert _verify(401, body).status == "error", body


def test_401_invalid_key_is_invalid():
    result = _verify(401, '{"error":{"message":"Invalid API key"}}')
    assert result.status == "invalid"


def test_403_html_is_error():
    result = _verify(403, "<html><title>403 Forbidden</title></html>")
    assert result.status == "error"


def test_403_identity_verification_is_restricted():
    """未实名账号 403「Access denied: please complete identity verification…」= restricted。

    实测正文：{"data":null,"message":"Access denied: please complete identity
    verification before trying again."} —— Key 被服务端识别，只是账号需实名认证。
    """
    result = _verify(403, '{"data":null,"message":"Access denied: '
                          'please complete identity verification before trying again."}')
    assert result.status == "restricted"
    assert "实名认证" in result.message


def test_403_identity_verification_cn_is_restricted():
    result = _verify(403, '{"message":"请完成实名认证后再试"}')
    assert result.status == "restricted"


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
