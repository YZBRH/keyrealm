"""「不锁定」契约测试（独立沙箱，不碰仓库真实数据）。

覆盖：
1. 会话密钥的本机绑定加密往返与清理；
2. 开启后解锁 / 重启恢复 / 手动锁定清除 / 关闭设置清除；
3. 「不锁定」开启时空闲锁定看门狗不触发；
4. 开机自启命令带 `--autostart`。

运行：.venv/bin/python tests/test_never_lock.py
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-neverlock-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原、再删沙箱。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

_paths._data_dir_override = SANDBOX

from backend import database as db  # noqa: E402

_ORIGINAL_PATHS["data_dir"] = db.DATA_DIR
_ORIGINAL_PATHS["db_path"] = db.DB_PATH


def _activate_sandbox(reset=False):
    """把 db 全局路径指回本模块沙箱并重建连接。

    pytest 先导入同批所有模块再逐个执行，上一个模块可能已打开指向其它数据库
    （甚至真实 data/）的连接；必须先关旧连接再 init_db()，否则会继续复用旧库。
    """
    _paths._data_dir_override = SANDBOX
    db.DATA_DIR = SANDBOX
    db.DB_PATH = SANDBOX / "credentials.db"
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
    db._conn = None
    if reset:
        for suffix in ("", "-wal", "-shm"):
            (SANDBOX / f"credentials.db{suffix}").unlink(missing_ok=True)
    db.init_db()


_activate_sandbox()

from backend import api, autostart, idle_lock, session_key  # noqa: E402

_original_save = session_key.save


def _repo_default(value, fallback):
    """导入前值若落在测试临时目录（当前或上一个模块的沙箱），退化为仓库默认。"""
    if value is None:
        return fallback
    try:
        resolved = Path(value).resolve()
    except (OSError, TypeError):
        return fallback
    for root in (Path(tempfile.gettempdir()), ROOT / "tmp"):
        try:
            resolved.relative_to(root.resolve())
        except (OSError, ValueError):
            continue
        return fallback
    return value


def _assert_not_under_tmp():
    tmp = Path(tempfile.gettempdir()).resolve()
    for label, value in (("override", _paths._data_dir_override),
                         ("DATA_DIR", db.DATA_DIR), ("DB_PATH", db.DB_PATH)):
        if value is None:
            continue
        try:
            Path(value).resolve().relative_to(tmp)
        except (OSError, ValueError):
            continue
        raise AssertionError(f"{label} 仍指向系统临时目录: {value}")


def setup_module():
    # 同批其它模块可能已把路径改成自己的沙箱或复原成仓库默认值；重新激活并清库。
    _activate_sandbox(reset=True)
    # 测试统一走本机绑定加密，避免在开发机上写系统钥匙串 / DPAPI。
    session_key.save = lambda key, force="": _original_save(key, force="machine")


def teardown_module():
    api._set_key(None)
    session_key.save = _original_save
    try:
        # clear() 按 db.DATA_DIR 定位标记文件，必须在复原路径之前执行。
        session_key.clear()
    finally:
        if getattr(db, "_conn", None) is not None:
            db._conn.close()
            db._conn = None
        default_dir = _paths.default_data_dir()
        _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
        db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
        db.DB_PATH = _repo_default(
            _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
        assert _paths._data_dir_override is None, _paths._data_dir_override
        assert db.DATA_DIR == default_dir, db.DATA_DIR
        assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
        _assert_not_under_tmp()
        shutil.rmtree(SANDBOX, ignore_errors=True)


def test_session_key_machine_round_trip():
    key = os.urandom(32)
    assert session_key.save(key, force="machine") is True
    assert session_key.exists() is True
    assert session_key.protection() == "machine"
    assert session_key.load() == key
    session_key.clear()
    assert session_key.exists() is False
    assert session_key.load() is None


def test_never_lock_restore_and_manual_lock():
    assert api.setup_master_password("TestPass!123")["ok"] is True
    assert api.get_never_lock()["enabled"] is False

    enabled = api.set_never_lock(True)
    assert enabled["ok"] is True and enabled["enabled"] is True
    assert enabled["persisted"] is True
    assert session_key.exists() is True

    # 模拟进程重启：内存密钥清空，启动恢复
    api._set_key(None)
    restored = api.restore_persisted_session()
    assert restored["ok"] is True and restored["restored"] is True
    assert api.is_unlocked()["unlocked"] is True

    # 手动锁定会删除持久化密钥，重启后保持锁定
    assert api.lock_vault()["ok"] is True
    assert session_key.exists() is False
    assert api.restore_persisted_session()["restored"] is False
    assert api.is_unlocked()["unlocked"] is False

    # 再次手动解锁后重新持久化
    assert api.unlock("TestPass!123", auto_check=False)["ok"] is True
    assert api.get_never_lock()["persisted"] is True

    # 关闭「不锁定」清除密钥
    disabled = api.set_never_lock(False)
    assert disabled["enabled"] is False
    assert session_key.exists() is False


def test_idle_lock_skips_when_never_lock_enabled():
    locked = []
    idle_lock.set_callbacks(lambda: locked.append(True), lambda: True)
    db.set_setting(idle_lock.SETTING_KEY, "1")
    idle_lock.touch()
    last = idle_lock.last_activity()

    db.set_setting(idle_lock.NEVER_LOCK_KEY, "1")
    assert idle_lock._tick(now=last + 3600) is False
    assert locked == []

    db.set_setting(idle_lock.NEVER_LOCK_KEY, "0")
    assert idle_lock._tick(now=last + 3600) is True
    assert locked == [True]


def test_autostart_argv_marks_autostart():
    argv = autostart.launch_argv()
    assert argv and argv[-1] == "--autostart"


def main():
    setup_module()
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
    teardown_module()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
