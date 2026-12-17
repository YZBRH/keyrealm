"""Cloudflare Tunnel 插件单测：离线格式校验 + verify 语义（不联网）。"""
from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "cloud" / "cloudflare_tunnel" / "plugin.py"
spec = importlib.util.spec_from_file_location("cloudflare_tunnel_plugin_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

ACCOUNT_TAG = "0123456789abcdef0123456789abcdef"
ZONE_ID = "fedcba9876543210fedcba9876543210"
TUNNEL_ID = "12345678-1234-1234-1234-123456789abc"
SECRET = base64.b64encode(bytes(range(32))).decode()
DATA = {
    "account_tag": ACCOUNT_TAG,
    "tunnel_id": TUNNEL_ID,
    "tunnel_secret": SECRET,
    "zone_id": ZONE_ID,
}


def test_constants_and_no_network_helpers():
    assert plugin.LOCAL_VERIFY is True
    assert plugin.USES_PROXY is False
    assert not hasattr(plugin, "make_client")
    assert plugin.get_display_summary(DATA) == "Cloudflare Tunnel"


def test_validate_valid_and_optional_zone():
    assert plugin.validate(DATA) == []
    assert plugin.validate({
        "account_tag": ACCOUNT_TAG,
        "tunnel_id": TUNNEL_ID,
        "tunnel_secret": SECRET,
    }) == []
    # 大小写十六进制均接受
    assert plugin.validate({**DATA, "account_tag": ACCOUNT_TAG.upper(),
                            "tunnel_id": TUNNEL_ID.upper()}) == []


def test_validate_missing_and_empty():
    assert plugin.validate(None) == ["配置数据为空"]
    assert plugin.validate({}) == ["配置数据为空"]
    errors = plugin.validate({"account_tag": " ", "tunnel_id": "", "tunnel_secret": " "})
    assert errors == ["Account Tag 不能为空", "Tunnel ID 不能为空", "Tunnel Secret 不能为空"]


def test_validate_bad_account_tag():
    for bad in ("abc", "g" * 32, "0" * 31, "0" * 33):
        errors = plugin.validate({**DATA, "account_tag": bad})
        assert errors == ["Account Tag 应为 32 位十六进制字符"], (bad, errors)


def test_validate_bad_tunnel_id():
    for bad in ("not-a-uuid", "12345678123412341234123456789abc",
                "12345678-1234-1234-1234-123456789abg", "12345678-1234-1234-1234"):
        errors = plugin.validate({**DATA, "tunnel_id": bad})
        assert errors == ["Tunnel ID 应为标准 UUID（8-4-4-4-12 位十六进制）"], (bad, errors)


def test_validate_bad_tunnel_secret():
    cases = (
        "not-base64",
        base64.b64encode(b"\x01" * 31).decode(),
        base64.b64encode(b"\x01" * 33).decode(),
        base64.b64encode(b"\x01" * 16).decode(),
        "A" * 43,          # 缺 padding
        "A" * 43 + "===",  # 非法 padding
        "A" * 42 + "-=",   # 非标准 base64 字符
    )
    for bad in cases:
        errors = plugin.validate({**DATA, "tunnel_secret": bad})
        assert errors == [
            "Tunnel Secret 应为 Base64 编码的 32 字节密钥（通常为 44 个字符）"], (bad, errors)


def test_validate_bad_zone_id():
    errors = plugin.validate({**DATA, "zone_id": "short"})
    assert errors == ["Zone ID 应为 32 位十六进制字符"]


def test_verify_valid_format_is_unknown_offline():
    result = plugin.verify(DATA)
    assert result.status == "unknown", result
    assert "离线" in result.message
    assert "未连接 Cloudflare" in result.message
    assert "未验证" in result.message
    assert SECRET not in result.message
    assert result.account_info is None


def test_verify_invalid_format_is_invalid_and_hides_secret():
    bad_secret = "definitely-not-a-valid-secret"
    result = plugin.verify({**DATA, "tunnel_secret": bad_secret})
    assert result.status == "invalid", result
    assert "Tunnel Secret" in result.message
    assert bad_secret not in result.message

    result = plugin.verify({})
    assert result.status == "invalid", result
    assert "配置数据为空" in result.message

    result = plugin.verify({"account_tag": ACCOUNT_TAG})
    assert result.status == "invalid", result
    assert "Tunnel ID 不能为空" in result.message
    assert "Tunnel Secret 不能为空" in result.message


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
