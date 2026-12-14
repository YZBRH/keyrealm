"""POSIX 单实例锁：只有「锁被占用」才算已有实例。

运行：.venv/bin/python tests/test_single_instance_lock.py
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


def test_env_override_lock_path():
    """``KEYREALM_INSTANCE_LOCK``（绝对路径）可把锁挪出真实安装目录。"""
    if os.name == "nt":
        return  # Windows 走互斥体，见 test_mutex_name_follows_override
    previous = os.environ.get(single_instance.LOCK_ENV)
    with tempfile.TemporaryDirectory(prefix="kr-single-env-") as tmp:
        lock = Path(tmp) / "nested" / ".instance.lock"
        other = Path(tmp) / "other.lock"
        os.environ[single_instance.LOCK_ENV] = str(lock)
        single_instance.release()
        try:
            assert single_instance.acquire() is True
            assert lock.is_file(), "覆盖路径应被创建（含父目录）"
            assert single_instance.acquire() is False, "同一路径第二次拿锁必须失败"
            # 切换到另一个覆盖路径，锁身份应互不影响
            os.environ[single_instance.LOCK_ENV] = str(other)
            assert single_instance.acquire() is True
            assert other.is_file()
        finally:
            single_instance.release()
            if previous is None:
                os.environ.pop(single_instance.LOCK_ENV, None)
            else:
                os.environ[single_instance.LOCK_ENV] = previous


def test_override_does_not_touch_repo_lock():
    """子进程使用覆盖路径时，仓库默认 ``data/.instance.lock`` 不被创建/改写。"""
    repo_lock = ROOT / "data" / ".instance.lock"

    def _snapshot() -> tuple[bytes, int] | None:
        if not repo_lock.is_file():
            return None
        return repo_lock.read_bytes(), repo_lock.stat().st_mtime_ns

    before = _snapshot()
    with tempfile.TemporaryDirectory(prefix="kr-single-proc-") as tmp:
        lock = Path(tmp) / ".instance.lock"
        env = os.environ.copy()
        env[single_instance.LOCK_ENV] = str(lock)
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from backend import single_instance\n"
            "ok = single_instance.acquire()\n"
            "single_instance.release()\n"
            "print('acquired' if ok else 'blocked')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=str(ROOT), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "acquired", proc.stdout
        assert lock.is_file(), "覆盖路径应被创建"
    assert _snapshot() == before, "仓库 data/.instance.lock 不应被创建或改写"


def test_mutex_name_follows_override():
    """Windows 互斥体名随覆盖路径变化；未设置时沿用固定名（平台无关地验证逻辑）。"""
    previous = os.environ.get(single_instance.LOCK_ENV)
    try:
        os.environ.pop(single_instance.LOCK_ENV, None)
        assert single_instance._mutex_name() == single_instance.MUTEX_NAME

        os.environ[single_instance.LOCK_ENV] = str(Path(tempfile.gettempdir()) / "kr-a.lock")
        name_a = single_instance._mutex_name()
        os.environ[single_instance.LOCK_ENV] = str(Path(tempfile.gettempdir()) / "kr-b.lock")
        name_b = single_instance._mutex_name()
        assert name_a != single_instance.MUTEX_NAME
        assert name_a != name_b, "不同覆盖路径必须派生不同互斥体名"

        # 非绝对路径不算覆盖：行为回到默认
        os.environ[single_instance.LOCK_ENV] = "relative/.instance.lock"
        assert single_instance._mutex_name() == single_instance.MUTEX_NAME
    finally:
        if previous is None:
            os.environ.pop(single_instance.LOCK_ENV, None)
        else:
            os.environ[single_instance.LOCK_ENV] = previous


def main() -> int:
    test_posix_lock_contention_and_unwritable_dir()
    test_env_override_lock_path()
    test_override_does_not_touch_repo_lock()
    test_mutex_name_follows_override()
    print("4 passed, 0 failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
