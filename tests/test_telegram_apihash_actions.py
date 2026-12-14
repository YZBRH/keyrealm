"""Telegram API ID / Hash 插件「会话信息」操作单测。

该操作纯本地：解析 Telethon StringSession，不联网、不回显会话串。
"""
import base64
import importlib.util
import socket
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "telegram_apihash_actions_test", ROOT / "plugins" / "im" / "telegram_apihash" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


def _make_session(dc_id=2, ip="149.154.167.51", port=443, key=b"\x11" * 256):
    """按 Telethon StringSession 布局构造一段会话串。"""
    blob = struct.pack(">B4sH256s", dc_id, socket.inet_aton(ip), port, key)
    return "1" + base64.urlsafe_b64encode(blob).decode().rstrip("=")


def _make_ipv6_session(dc_id=2, ip="2001:db8::1", port=443, key=b"\x22" * 256):
    """IPv6 会话串使用 16 字节地址布局（>B16sH256s）。"""
    blob = struct.pack(
        ">B16sH256s", dc_id, socket.inet_pton(socket.AF_INET6, ip), port, key)
    return "1" + base64.urlsafe_b64encode(blob).decode().rstrip("=")


def test_actions_only_when_session_present():
    assert plugin.actions({}) == []
    assert plugin.actions({"api_id": "123", "api_hash": "a" * 32}) == []
    actions = plugin.actions({"session_string": _make_session()})
    assert [a["id"] for a in actions] == ["session_info"]
    action = actions[0]
    assert action["kind"] == "form"
    assert action["fields"] == []
    assert action["name"] == "查看会话信息"


def test_session_info_outputs_structure_without_echo():
    session = _make_session(dc_id=4, ip="149.154.167.51", port=443)
    result = plugin.run_action("session_info", {}, {"session_string": session})
    assert result["ok"] is True
    output = result["output"]
    assert "数据中心 (DC)：4" in output
    assert "149.154.167.51:443" in output
    assert "SHA-256 指纹" in output
    assert "是否已授权：结构上已登录" in output
    assert "远端登录态未联网验证" in output
    assert "用户 ID" in output
    # 会话串与 auth_key 原文绝不回显
    assert session not in output
    assert "11111111" not in output


def test_session_info_brackets_ipv6():
    session = _make_ipv6_session(ip="2001:db8::1", port=443)
    result = plugin.run_action("session_info", {}, {"session_string": session})
    assert result["ok"] is True
    assert "服务器：[2001:db8::1]:443" in result["output"]


def test_invalid_session_reports_parse_error():
    result = plugin.run_action("session_info", {}, {"session_string": "1!!!!"})
    assert result["ok"] is False
    assert "无法解析" in result["error"]

    wrong_version = plugin.run_action("session_info", {}, {"session_string": "2AAAA"})
    assert wrong_version["ok"] is False
    assert "版本号" in wrong_version["error"]


def test_missing_session_and_unknown_action():
    missing = plugin.run_action("session_info", {}, {})
    assert missing == {"ok": False, "error": "缺少会话串"}
    unknown = plugin.run_action("nope", {}, {"session_string": _make_session()})
    assert unknown == {"ok": False, "error": "未知操作"}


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
