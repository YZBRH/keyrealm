"""schema_version 守卫：init_db 不替迁移运行器推进已有语义化版本。"""
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-schema-guard-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原、再删沙箱，避免同进程聚合测试
# 残留指向已删除目录的 DB_PATH。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

_paths._data_dir_override = SANDBOX

from backend import database as db  # noqa: E402
from backend.version import SCHEMA_VERSION  # noqa: E402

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


def _fresh_sandbox():
    """重置本模块沙箱（每个用例需要干净的库），返回其路径。"""
    _activate_sandbox(reset=True)
    return SANDBOX


def _set_disk_version(value: str) -> None:
    db._conn.close()
    db._conn = None
    conn = sqlite3.connect(str(db.DB_PATH))
    conn.execute("UPDATE settings SET value=? WHERE key='schema_version'", (value,))
    conn.commit()
    conn.close()
    db.init_db()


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


def teardown_module():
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


def test_existing_semver_is_not_advanced():
    _fresh_sandbox()
    _set_disk_version("1.2.3")
    assert db.get_setting("schema_version") == "1.2.3"
    assert db.get_setting("schema_version") != SCHEMA_VERSION


def test_legacy_integer_is_stamped_to_current():
    _fresh_sandbox()
    _set_disk_version("6")
    assert db.get_setting("schema_version") == SCHEMA_VERSION


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    setup_module()
    passed = failed = 0
    try:
        for test in tests:
            try:
                test()
                print(f"  PASS  {test.__name__}")
                passed += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  FAIL  {test.__name__}: {exc}")
                failed += 1
    finally:
        teardown_module()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
