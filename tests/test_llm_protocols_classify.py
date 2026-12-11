"""LLM 通用探针判定修正：429 / 400 鉴权文案 / model_count / 404 提示。

覆盖 `_interpret_simple`（GET /models 类）与 `_interpret_chat`（对话类）的关键分支。
运行：.venv/bin/python tests/test_llm_protocols_classify.py
"""
import sys
from pathlib import Path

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


def test_simple_200_models_list_sets_model_count():
    result = llm_protocols._interpret_simple(_resp(
        200, '{"object":"list","data":[{"id":"a"},{"id":"b"},{"id":"c"}]}'))
    assert result.status == "valid"
    assert result.account_info["model_count"] == 3


def test_simple_200_gemini_models_list_sets_model_count():
    result = llm_protocols._interpret_simple(_resp(
        200, '{"models":[{"name":"models/a"},{"name":"models/b"}]}'))
    assert result.status == "valid"
    assert result.account_info["model_count"] == 2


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
