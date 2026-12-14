"""开屏动画设置与「每进程只播一次」契约。

运行：python tests/test_splash.py
"""
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = ROOT / "tmp" / "test_splash"

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原、再删沙箱，避免同进程聚合测试
# 残留指向已删除目录的全局状态。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

from backend import database as db  # noqa: E402

_ORIGINAL_PATHS["data_dir"] = db.DATA_DIR
_ORIGINAL_PATHS["db_path"] = db.DB_PATH

DB_FILE = SANDBOX / "splash.db"


def _activate_sandbox(reset=False):
    """把 db 全局路径指回本模块沙箱并重建连接。

    pytest 会先导入同批所有测试模块、再逐个执行；上一个模块可能已经打开了指向
    其它数据库（甚至真实 data/）的连接。这里必须先关掉旧连接再 init_db()，
    否则 get_conn() 会继续复用旧库。setup_module 里会再次调用，防止前一个模块
    的 teardown 已经把全局路径复原成仓库默认值。

    reset=True 用于 setup：先删沙箱库再建，避免读到其它模块写入的主密码等状态。
    """
    _paths._data_dir_override = SANDBOX
    db.DATA_DIR = SANDBOX
    db.DB_PATH = DB_FILE
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
    db._conn = None
    if reset:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{DB_FILE}{suffix}").unlink(missing_ok=True)
    db.init_db()


_activate_sandbox()

from backend import api  # noqa: E402


def _restore_repo_defaults():
    """关闭沙箱连接并复原仓库默认路径（必须在删除沙箱之前调用）。"""
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = None
    db.DATA_DIR = default_dir
    db.DB_PATH = default_dir / "credentials.db"
    assert _paths._data_dir_override is None, _paths._data_dir_override
    assert db.DATA_DIR == default_dir, db.DATA_DIR
    assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接（并清掉可能被其它模块用过的库）。
    _activate_sandbox(reset=True)


def teardown_module():
    _restore_repo_defaults()
    shutil.rmtree(SANDBOX, ignore_errors=True)


def test_default_enabled_and_single_claim():
    assert api.get_splash_disabled() == {"disabled": False, "always": False}
    first = api.claim_splash()
    assert first["show"] is True and first["reason"] == "startup"
    assert first["always"] is False
    second = api.claim_splash()
    assert second["show"] is False and second["reason"] == "already"


def test_disable_consumes_startup_slot():
    # 模拟「本次进程尚未认领过」：禁用状态下第一次 claim 也应消耗播放机会，
    # 之后重新启用不会在同一个进程里补播。
    api._splash_claimed = False
    assert api.set_splash_disabled(True)["ok"] is True
    assert api.get_splash_disabled() == {"disabled": True, "always": False}
    first = api.claim_splash()
    assert first["show"] is False and first["reason"] == "disabled"
    assert api.set_splash_disabled(False)["ok"] is True
    assert api.claim_splash()["show"] is False


def test_always_replays_and_disable_wins():
    api._splash_claimed = False
    assert api.set_splash_always(True)["ok"] is True
    assert api.get_splash_disabled() == {"disabled": False, "always": True}
    # 开启「总是展示」后，同一进程内每次都播放。
    first = api.claim_splash()
    assert first["show"] is True and first["reason"] == "always"
    second = api.claim_splash()
    assert second["show"] is True and second["reason"] == "always"
    # 禁用优先：即使「总是展示」还开着也不播。
    assert api.set_splash_disabled(True)["ok"] is True
    blocked = api.claim_splash()
    assert blocked["show"] is False and blocked["reason"] == "disabled"
    assert api.set_splash_disabled(False)["ok"] is True
    assert api.set_splash_always(False)["ok"] is True


def main():
    setup_module()
    try:
        test_default_enabled_and_single_claim()
        test_disable_consumes_startup_slot()
        test_always_replays_and_disable_wins()
    finally:
        teardown_module()
    print("3 passed, 0 failed")


if __name__ == "__main__":
    main()
