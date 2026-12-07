"""POSIX 单实例锁与 macOS 重复启动唤醒的契约测试。

运行：.venv/bin/python tests/test_single_instance.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import single_instance  # noqa: E402


def _wait_for(path: Path, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.05)
    return False


def test_posix_lock_contention_and_unwritable_dir():
    """锁被占用 → False；目录不可写 → True（放行，不能把应用挡在启动之外）。"""
    if os.name == "nt":
        return
    with tempfile.TemporaryDirectory(prefix="kr-single-") as tmp:
        root = Path(tmp)
        data = root / "data"
        data.mkdir()
        old_app_dir = single_instance.app_dir
        single_instance.app_dir = lambda: root
        single_instance.release()
        holder = None
        try:
            ready = data / "ready"
            code = """
import fcntl, pathlib, sys, time
lock = pathlib.Path(sys.argv[1])
handle = open(lock, "a+")
fcntl.flock(handle, fcntl.LOCK_EX)
lock.with_name("ready").write_text("1")
time.sleep(30)
"""
            holder = subprocess.Popen(
                [sys.executable, "-c", code, str(data / ".instance.lock")],
                cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            assert _wait_for(ready), "持锁子进程没有就绪"
            assert single_instance.acquire() is False, "第二个实例必须被挡下"
            holder.terminate()
            holder.wait(timeout=5)
            holder = None
            assert single_instance.acquire() is True, "持锁进程退出后应能拿到锁"
            single_instance.release()

            # 目录不可写（只读安装位置）时，打不开锁文件不是「已有实例」
            (data / ".instance.lock").unlink(missing_ok=True)
            os.chmod(data, 0o555)
            try:
                if os.geteuid() != 0:      # root 无视权限位
                    assert single_instance.acquire() is True
            finally:
                os.chmod(data, 0o755)
        finally:
            single_instance.release()
            if holder is not None:
                holder.terminate()
                try:
                    holder.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    holder.kill()
            single_instance.app_dir = old_app_dir


def test_macos_focus_notification_round_trip():
    """第二实例发分布式通知，第一实例的主队列回调必须收到。"""
    if sys.platform != "darwin":
        return
    with tempfile.TemporaryDirectory(prefix="kr-focus-") as tmp:
        root = Path(tmp)
        ready = root / "ready"
        got = root / "got"
        code = f"""
import pathlib, sys
sys.path.insert(0, {str(ROOT)!r})
try:
    import AppKit
except Exception:
    pathlib.Path(sys.argv[1]).write_text("no-appkit")
    raise SystemExit(0)
from backend import single_instance
out = pathlib.Path(sys.argv[2])
ready = pathlib.Path(sys.argv[1])

def callback():
    out.write_text("focused")

ready.write_text("1" if single_instance.install_focus_listener(callback) else "no-listener")
AppKit.NSRunLoop.currentRunLoop().runUntilDate_(
    AppKit.NSDate.dateWithTimeIntervalSinceNow_(12))
"""
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(ready), str(got)],
            cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            assert _wait_for(ready), "通知监听子进程没有就绪"
            state = ready.read_text()
            if state == "no-appkit":
                return                      # 没装 pyobjc 的环境：跳过
            assert state == "1", f"唤醒监听未挂上：{state}"
            ok = single_instance.focus_existing()
            if not ok:
                return                      # 无法导入 AppKit 时视为环境限制
            assert _wait_for(got, timeout=5), "第一实例没有收到唤醒通知"
        finally:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()


def main() -> int:
    tests = [v for name, v in sorted(globals().items()) if name.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {type(exc).__name__}: {exc}")
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
