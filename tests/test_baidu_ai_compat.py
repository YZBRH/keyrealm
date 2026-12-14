"""百度 AI 类型改名的旧数据兼容：别名归一、状态文件、备份导入。"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-baidu-compat-"))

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

from backend import backup, data_upgrades, plugin_manager  # noqa: E402

OLD = "api_baidu_face"
NEW = "api_baidu_ai"


def test_canonical_type_and_default_auth_mode():
    assert data_upgrades.canonical_type(OLD) == NEW
    assert data_upgrades.canonical_type(NEW) == NEW
    assert data_upgrades.canonical_type("api_fofa") == "api_fofa"
    assert data_upgrades.upgrade_credential(NEW, {"api_key": "a"})["auth_mode"] == "ak_sk"
    cleaned = data_upgrades.upgrade_credential(NEW, {
        "auth_mode": "access_token", "access_token": "t",
        "probe_path": "/old", "probe_body": "{}",
    })
    assert cleaned == {"auth_mode": "access_token", "access_token": "t"}
    same = {"auth_mode": "access_token", "access_token": "t"}
    assert data_upgrades.upgrade_credential(NEW, same) == same


def test_old_state_file_key_is_canonicalized():
    state = Path(tempfile.mkdtemp(prefix="kr-state-alias-")) / ".state.json"
    state.write_text(json.dumps({"disabled": [OLD, "api_fofa"]}), encoding="utf-8")
    old_file = plugin_manager.STATE_FILE
    old_cache, old_mtime = plugin_manager._state_cache, plugin_manager._state_mtime
    plugin_manager.STATE_FILE = state
    plugin_manager._state_cache, plugin_manager._state_mtime = None, None
    try:
        assert plugin_manager.is_plugin_enabled(NEW) is False
        assert plugin_manager.is_plugin_enabled("api_fofa") is False
        assert OLD not in plugin_manager.disabled_types()
    finally:
        plugin_manager.STATE_FILE = old_file
        plugin_manager._state_cache, plugin_manager._state_mtime = old_cache, old_mtime


def test_backup_disabled_types_are_canonicalized():
    captured = {}
    old_set = backup.plugin_manager.set_disabled
    backup.plugin_manager.set_disabled = lambda types: captured.setdefault("types", types)
    try:
        count = backup._import_plugins_disabled({"plugins_disabled": [OLD, "api_fofa"]})
    finally:
        backup.plugin_manager.set_disabled = old_set
    assert count == 2
    assert captured["types"] == [NEW, "api_fofa"]


def test_backup_schedule_type_is_canonicalized():
    captured = {}
    old_list = backup.db.list_schedules
    old_create = backup.db.create_schedule
    backup.db.list_schedules = lambda: []
    backup.db.create_schedule = lambda **kw: captured.update(kw) or {"id": 1}
    try:
        count = backup._import_schedules({"schedules": [{
            "name": "旧计划",
            "trigger_type": "interval",
            "trigger_args": {"hours": 1},
            "target_scope": "type",
            "target_id": OLD,
        }]})
    finally:
        backup.db.list_schedules = old_list
        backup.db.create_schedule = old_create
    assert count == 1
    assert captured["target_id"] == NEW


def test_old_backup_entry_gets_auth_mode_default():
    manifest = json.loads(
        (ROOT / "plugins" / "api" / "baidu_ai" / "manifest.json").read_text())
    effective, errors = backup._prepare_entry(
        manifest["fields"],
        {"api_key": "a", "secret_key": "b", "base_url": "https://aip.baidubce.com"},
    )
    assert errors == []
    assert effective["auth_mode"] == "ak_sk"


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
