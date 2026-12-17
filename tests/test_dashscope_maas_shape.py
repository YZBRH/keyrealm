"""DashScope MaaS 专属端点形状识别（不联网）。

MaaS 专属端点（``https://llm-<id>.<region>.maas.aliyuncs.com/api/v1``）的
``GET {base}/models`` 不是 OpenAI 形状，而是
``{"code":null,"message":null,"success":true,"output":{"total":…,"page_no":1,
"page_size":20,"models":[{"model":…}]}}`` —— 应判 valid（附加信息带模型数 / 首个模型）；
缺 models / 空 models / 非 JSON 仍按通用判定报 error。

运行：.venv/bin/python tests/test_dashscope_maas_shape.py
"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "llm"))

_spec = importlib.util.spec_from_file_location(
    "dashscope_plugin", ROOT / "plugins" / "llm" / "dashscope" / "plugin.py")
dashscope = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dashscope)

MAAS = "https://llm-a1b2c3.cn-beijing.maas.aliyuncs.com/api/v1"
STD = "https://dashscope.aliyuncs.com/compatible-mode/v1"

MAAS_BODY = ('{"code":null,"message":null,"success":true,"output":{"total":2,"page_no":1,'
             '"page_size":20,"models":[{"model":"qwen-max"},{"model":"qwen-plus"}]}}')


def _resp(status, body):
    return httpx.Response(status, text=body,
                          request=httpx.Request("GET", MAAS + "/models"))


def _probe_with_response(status, body):
    import llm_protocols

    response = _resp(status, body)

    def fake_probe(base_url, api_key, *args, **kwargs):
        return llm_protocols._interpret_simple(response), response

    with patch.object(dashscope, "probe_models_response", fake_probe):
        return dashscope._probe_models(MAAS, "sk-test")


def test_maas_base_detection():
    assert dashscope._is_maas_dedicated_base(MAAS)
    assert not dashscope._is_maas_dedicated_base(STD)
    # token-plan 是兼容端点、/compatible-mode/ 也不是专属端点
    assert not dashscope._is_maas_dedicated_base(
        "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")
    assert not dashscope._is_maas_dedicated_base(
        "https://dashscope.aliyuncs.com/api/v1")


def test_maas_models_shape_is_valid():
    result = _probe_with_response(200, MAAS_BODY)
    assert result.status == "valid"
    assert "MaaS 专属端点" in result.message
    assert result.account_info == {"models": 2, "first_model": "qwen-max"}


def test_maas_empty_models_is_error():
    body = ('{"code":null,"success":true,"output":{"total":0,"models":[]}}')
    result = _probe_with_response(200, body)
    assert result.status == "error"


def test_maas_missing_models_is_error():
    result = _probe_with_response(200, '{"success":true,"output":{"total":1}}')
    assert result.status == "error"


def test_maas_non_json_is_error():
    result = _probe_with_response(200, "<html><body>gateway</body></html>")
    assert result.status == "error"


def test_maas_models_items_without_model_key_is_error():
    body = ('{"success":true,"output":{"models":[{"id":"x"}]}}')
    result = _probe_with_response(200, body)
    assert result.status == "error"


def test_maas_401_still_follows_generic_interpretation():
    """非 200 不做形状识别，走通用判定（401 裸回 → error）。"""
    result = _probe_with_response(401, "")
    assert result.status == "error"


def test_standard_base_uses_generic_probe_only():
    """标准兼容端点：通用判定 valid 即 valid，不做 MaaS 形状兜底。"""
    response = _resp(200, '{"object":"list","data":[{"id":"qwen-max"}]}')

    def fake_probe(base_url, api_key, *a, **k):
        import llm_protocols
        return llm_protocols._interpret_simple(response), response

    with patch.object(dashscope, "probe_models_response", fake_probe):
        result = dashscope._probe_models(STD, "sk-test")
    assert result.status == "valid"


def test_maas_shape_not_applied_to_html_but_generic_error_kept():
    """专属端点 + HTML 200：形状不匹配 → 落回通用判定的「非预期内容」error。"""
    result = _probe_with_response(200, "<html>ok</html>")
    assert result.status == "error"
    assert "非预期内容" in result.message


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
