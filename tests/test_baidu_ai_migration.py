"""1.2.4 → 1.2.5 迁移：百度人脸 → 百度 AI 开放平台类型改名（幂等）。"""
import importlib.util
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-baidu-migration-"))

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
    db.DB_PATH = SANDBOX / "credentials.db"
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
    db._conn = None
    if reset:
        for suffix in ("", "-wal", "-shm"):
            (SANDBOX / f"credentials.db{suffix}").unlink(missing_ok=True)
    db.init_db()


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


_activate_sandbox()

MIG_PATH = ROOT / "scripts" / "migrations" / "m_1.2.4__to_1.2.5.py"
_spec = importlib.util.spec_from_file_location("mig_baidu_ai_test", MIG_PATH)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)

OLD = "api_baidu_face"
NEW = "api_baidu_ai"


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE credentials (
            id INTEGER PRIMARY KEY, name TEXT, credential_type TEXT
        );
        CREATE TABLE plugins (
            credential_type TEXT PRIMARY KEY, name TEXT, version TEXT
        );
        CREATE TABLE schedules (
            id INTEGER PRIMARY KEY, name TEXT, target_scope TEXT, target_id TEXT
        );
        CREATE TABLE preset_defaults (
            scope TEXT, scope_key TEXT, payload TEXT, updated_at TEXT,
            PRIMARY KEY (scope, scope_key)
        );
    """)
    return conn


def _seed(conn):
    conn.execute("INSERT INTO credentials (id, name, credential_type) VALUES (1,'a',?)", (OLD,))
    conn.execute("INSERT INTO credentials (id, name, credential_type) VALUES (2,'b','api_fofa')")
    conn.execute("INSERT INTO plugins VALUES (?, '百度人脸', '1.0.1')", (OLD,))
    conn.execute("INSERT INTO plugins VALUES (?, '百度 AI 开放平台', '1.1.0')", (NEW,))
    conn.execute("INSERT INTO schedules VALUES (1,'按类型','type',?)", (OLD,))
    conn.execute("INSERT INTO schedules VALUES (2,'按分组','group','3')")
    conn.execute("INSERT INTO preset_defaults VALUES ('plugin',?,?,CURRENT_TIMESTAMP)",
                 (OLD, json.dumps({"base_url": "https://aip.baidubce.com", "notes": "old"})))
    conn.execute("INSERT INTO preset_defaults VALUES ('plugin',?,?,CURRENT_TIMESTAMP)",
                 (NEW, json.dumps({"notes": "new"})))
    conn.commit()


def test_migration_renames_all_references():
    conn = _conn()
    _seed(conn)
    state = Path(tempfile.mkdtemp(prefix="kr-baidu-state-")) / ".state.json"
    state.write_text(json.dumps({"disabled": [OLD, "api_fofa", OLD]}), encoding="utf-8")
    old_state = mig._STATE_FILE
    mig._STATE_FILE = state
    try:
        preview = mig.preview(conn)
        assert preview["credentials"] == 1
        assert preview["schedules_type"] == 1
        assert preview["preset_plugin"] == 1
        json.dumps(preview)

        mig.apply(conn)
        mig.apply(conn)  # 幂等
        conn.commit()

        assert conn.execute(
            "SELECT credential_type FROM credentials WHERE id=1").fetchone()[0] == NEW
        assert conn.execute(
            "SELECT credential_type FROM credentials WHERE id=2").fetchone()[0] == "api_fofa"
        assert conn.execute(
            "SELECT COUNT(*) FROM plugins WHERE credential_type=?", (OLD,)).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM plugins WHERE credential_type=?", (NEW,)).fetchone()[0] == 1
        assert conn.execute(
            "SELECT target_id FROM schedules WHERE id=1").fetchone()[0] == NEW
        assert conn.execute(
            "SELECT target_id FROM schedules WHERE id=2").fetchone()[0] == "3"
        rows = conn.execute(
            "SELECT scope_key,payload FROM preset_defaults WHERE scope='plugin' "
            "ORDER BY scope_key").fetchall()
        assert [r[0] for r in rows] == [NEW]
        assert json.loads(rows[0][1]) == {"base_url": "https://aip.baidubce.com", "notes": "new"}

        disabled = json.loads(state.read_text(encoding="utf-8"))["disabled"]
        assert disabled == [NEW, "api_fofa"]
        assert json.loads(json.dumps(preview))
    finally:
        mig._STATE_FILE = old_state


def test_migration_renames_single_old_plugin_row():
    conn = _conn()
    conn.execute("INSERT INTO plugins VALUES (?, '百度人脸', '1.0.1')", (OLD,))
    conn.commit()
    state = Path(tempfile.mkdtemp(prefix="kr-baidu-state2-")) / ".state.json"
    old_state = mig._STATE_FILE
    mig._STATE_FILE = state
    try:
        mig.apply(conn)
        conn.commit()
        row = conn.execute(
            "SELECT credential_type,name,version FROM plugins").fetchone()
        assert row == (NEW, "百度 AI 开放平台", "1.1.0")
    finally:
        mig._STATE_FILE = old_state


def test_migration_is_noop_without_old_data():
    conn = _conn()
    state = Path(tempfile.mkdtemp(prefix="kr-baidu-state3-")) / ".state.json"
    old_state = mig._STATE_FILE
    mig._STATE_FILE = state
    try:
        mig.apply(conn)
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM credentials").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM plugins").fetchone()[0] == 0
    finally:
        mig._STATE_FILE = old_state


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
