"""启动器 / macOS 系统弹窗的参数转义测试。

运行：.venv/bin/python tests/test_launcher_alert.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import launcher  # noqa: E402


def test_macos_error_box_passes_message_as_argv():
    """中文 / 换行 / 引号必须作为 argv 传给 osascript，不能拼进 AppleScript 字面量。"""
    message = '更新失败：\n"引号" 与 \\ 反斜杠'
    calls: list[tuple[list[str], dict]] = []

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            calls.append((list(cmd), kwargs))

    old_platform = launcher.sys.platform
    old_popen = launcher.subprocess.Popen
    old_name = launcher.app_name
    launcher.sys.platform = "darwin"
    launcher.subprocess.Popen = FakePopen
    launcher.app_name = lambda: "Keyrealm"
    try:
        launcher._show_error_box(message)
    finally:
        launcher.sys.platform = old_platform
        launcher.subprocess.Popen = old_popen
        launcher.app_name = old_name

    assert calls, "macOS 上应尝试用 osascript 弹窗"
    cmd, _kwargs = calls[0]
    assert cmd[0] == "osascript"
    assert cmd[3] == "--", "消息必须是 osascript 的 argv，而不是 -e 的脚本内容"
    assert cmd[-1] == message
    assert "\\u" not in " ".join(cmd), "不能把中文转成 AppleScript 不认的 \\uXXXX"


def main() -> int:
    test_macos_error_box_passes_message_as_argv()
    print("1 passed, 0 failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
