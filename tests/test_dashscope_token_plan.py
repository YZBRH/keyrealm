"""阿里云百炼 Token Plan 识别 / 提示 / 预设测试（不联网）。

运行：.venv/bin/python tests/test_dashscope_token_plan.py
"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "llm"))

_spec = importlib.util.spec_from_file_location(
    "dashscope_plugin", ROOT / "plugins" / "llm" / "dashscope" / "plugin.py")
dashscope = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dashscope)

from backend.plugin_sdk import VerifyResult  # noqa: E402

PLAN_BJ = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
PLAN_SG = "https://token-plan.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1"
STD = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def test_token_plan_detection():
    assert dashscope._is_token_plan_key("sk-sp-abc")
    assert not dashscope._is_token_plan_key("sk-abc")
    assert dashscope._is_token_plan_base(PLAN_BJ)
    assert dashscope._is_token_plan_base(PLAN_SG)
    assert not dashscope._is_token_plan_base(STD)
    assert dashscope._token_plan_region(PLAN_BJ) == "华北2（北京）"
    assert dashscope._token_plan_region(PLAN_SG) == "新加坡（国际）"
    assert dashscope._token_plan_region(STD) == ""


def test_manifest_has_token_plan_presets():
    manifest = json.loads((ROOT / "plugins" / "llm" / "dashscope" / "manifest.json")
                          .read_text(encoding="utf-8"))
    presets = manifest["fields"][0]["presets"]
    values = {p["value"] for p in presets}
    assert PLAN_BJ in values
    assert PLAN_SG in values
    assert STD in values
    assert manifest["version"] == "1.1.0"


def test_plan_key_with_standard_base_is_actionable_error():
    with patch.object(dashscope, "probe_openai_models",
                      lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应发请求"))):
        result = dashscope.verify({"api_key": "sk-sp-test", "base_url": STD})
    assert result.status == "error"
    assert "Token Plan" in result.message
    assert "token-plan.cn-beijing" in result.message


def test_plan_key_with_plan_base_marks_plan():
    with patch.object(dashscope, "probe_openai_models",
                      lambda *a, **k: VerifyResult(status="valid", message="凭证有效")):
        result = dashscope.verify({"api_key": "sk-sp-test", "base_url": PLAN_BJ})
    assert result.status == "valid"
    assert result.account_info == {"plan": "百炼 Token Plan"}


def test_plan_key_401_hints_region_binding():
    with patch.object(dashscope, "probe_openai_models",
                      lambda *a, **k: VerifyResult(status="invalid", message="凭证无效 (HTTP 401)")):
        result = dashscope.verify({"api_key": "sk-sp-test", "base_url": PLAN_SG})
    assert result.status == "invalid"
    assert "地域绑定" in result.message
    assert "新加坡" in result.message


def test_standard_key_401_on_plan_base_hints_endpoint_type():
    with patch.object(dashscope, "probe_openai_models",
                      lambda *a, **k: VerifyResult(status="invalid", message="凭证无效 (HTTP 401)")):
        result = dashscope.verify({"api_key": "sk-test", "base_url": PLAN_BJ})
    assert result.status == "invalid"
    assert "套餐 Key" in result.message


def test_standard_key_and_base_unchanged():
    with patch.object(dashscope, "probe_openai_models",
                      lambda *a, **k: VerifyResult(status="valid", message="凭证有效")):
        result = dashscope.verify({"api_key": "sk-test", "base_url": STD})
    assert result.status == "valid"
    assert not result.account_info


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
