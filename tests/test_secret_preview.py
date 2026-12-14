"""敏感值预览开关契约测试（独立沙箱，不碰仓库真实数据）。

覆盖：
1. 默认开启，短值按「前 4 位…」展示；
2. 关闭后凭据列表与去重结果的预览位置统一为 ******；
3. 重新开启后恢复掩码；
4. 同一凭据在开关切换后不复用旧掩码（缓存键必须包含开关状态）。

运行：.venv/bin/python tests/test_secret_preview.py
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-preview-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 时先复原、再删沙箱，避免同进程聚合测试
# 残留指向已删除目录的全局状态。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

# 日志等模块在导入时固化目录；先重定向数据目录，避免写真实 data/。
_paths._data_dir_override = SANDBOX

from backend import database as db  # noqa: E402

_ORIGINAL_PATHS["data_dir"] = db.DATA_DIR
_ORIGINAL_PATHS["db_path"] = db.DB_PATH


def _activate_sandbox(reset=False):
    """把 db 全局路径指回本模块沙箱并重建连接。

    pytest 会先导入同批所有测试模块、再逐个执行；上一个模块可能已经打开了指向
    其它数据库（甚至真实 data/）的连接。这里必须先关掉旧连接再 init_db()，
    否则 get_conn() 会继续复用旧库。setup_module 里会再次调用，防止前一个模块
    的 teardown 已经把全局路径复原成仓库默认值。

    reset=True 用于 setup：同批里未隔离的模块可能在本模块导入后、setup 前就用
    本模块的沙箱库跑过（因为 db 全局路径是共享的），先删库再建可避免读到它们
    写入的主密码等状态。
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

from backend import api, logger, plugin_manager, tasks  # noqa: E402

# 仓库级状态文件与导入期固化的日志/任务路径：先快照，teardown 复原。
_ORIGINAL_STATE = {
    "state_file": plugin_manager.STATE_FILE,
    "state_cache": (
        set(plugin_manager._state_cache) if isinstance(plugin_manager._state_cache, set)
        else plugin_manager._state_cache),
    "state_mtime": plugin_manager._state_mtime,
    "loaded_modules": dict(plugin_manager._loaded_modules),
    "log_dir": logger.LOG_DIR,
    "log_file": logger.LOG_FILE,
    "task_store": tasks._STORE,
}


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接；先清掉可能被其它模块用过的库。
    _activate_sandbox(reset=True)
    # plugins/.state.json 是仓库级状态文件：重定向到沙箱，避免读到仓库启停状态，
    # 也避免 sync_plugins 的 _write_disabled 写回仓库。缓存按 mtime 失效，换文件后清空。
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None
    # 日志 / 任务落盘同样重定向，避免写真实 data/。
    logger.LOG_DIR = SANDBOX / "logs"
    logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"
    tasks._STORE = SANDBOX / "tasks.json"
    plugin_manager.sync_plugins()
    assert api.setup_master_password("TestPass!123")["ok"] is True


def teardown_module():
    api.lock_vault()
    # 先关闭沙箱 DB 连接并复原全局路径，再删沙箱。
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    db.DB_PATH = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
    plugin_manager.STATE_FILE = _repo_default(
        _ORIGINAL_STATE["state_file"], plugin_manager.PLUGINS_DIR / ".state.json")
    plugin_manager._state_cache = _ORIGINAL_STATE["state_cache"]
    plugin_manager._state_mtime = _ORIGINAL_STATE["state_mtime"]
    logger.LOG_DIR = _repo_default(_ORIGINAL_STATE["log_dir"], default_dir / "logs")
    logger.LOG_FILE = _repo_default(
        _ORIGINAL_STATE["log_file"], logger.LOG_DIR / "keyrealm.log")
    tasks._STORE = _repo_default(
        _ORIGINAL_STATE["task_store"], default_dir / "tasks.json")
    plugin_manager._loaded_modules.clear()
    plugin_manager._loaded_modules.update(_ORIGINAL_STATE["loaded_modules"])
    # 复原后必须指回仓库默认值，而不是已删除的 /tmp 沙箱。
    assert _paths._data_dir_override is None, _paths._data_dir_override
    assert db.DATA_DIR == default_dir, db.DATA_DIR
    assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
    assert logger.LOG_DIR == default_dir / "logs", logger.LOG_DIR
    assert tasks._STORE == default_dir / "tasks.json", tasks._STORE
    shutil.rmtree(SANDBOX, ignore_errors=True)


def _create(name: str, api_key: str) -> dict:
    return api.create_credential(
        name=name,
        credential_type="llm_openai",
        data={"base_url": "https://api.openai.com/v1", "api_key": api_key, "notes": ""},
        auto_verify=False,
    )


def test_preview_enabled_by_default_and_short_mask():
    assert api.get_secret_preview()["enabled"] is True
    _create("preview-a", "sk-12345")
    row = next(item for item in api.list_credentials() if item["name"] == "preview-a")
    assert row["data_masked"]["api_key"] == "sk-1…"


def test_preview_disabled_replaces_list_and_dedupe():
    _create("preview-b", "dup-secret")
    _create("preview-c", "dup-secret")

    assert api.set_secret_preview(False)["enabled"] is False
    rows = api.list_credentials()
    assert rows
    assert all(
        value == "******"
        for row in rows
        for value in (row.get("data_masked") or {}).values()
    )

    groups = api.find_duplicate_credentials()["groups"]
    assert groups
    assert groups[0]["match"][0]["masked"] == "******"

    assert api.set_secret_preview(True)["enabled"] is True
    assert api.get_secret_preview()["enabled"] is True


def _mask_of(name: str) -> str:
    row = next(item for item in api.list_credentials() if item["name"] == name)
    return row["data_masked"]["api_key"]


def test_preview_toggle_off_then_on_does_not_reuse_cache():
    """先关闭取一次（缓存 ******），再开启必须重新计算预览掩码。"""
    _create("toggle-off-on", "sk-abcdef123456789")
    assert api.set_secret_preview(False)["enabled"] is False
    assert _mask_of("toggle-off-on") == "******"
    assert api.set_secret_preview(True)["enabled"] is True
    assert _mask_of("toggle-off-on") == "sk-abc…6789"


def test_preview_toggle_on_then_off_does_not_reuse_cache():
    """先开启取一次（缓存预览掩码），再关闭必须返回 ******。"""
    _create("toggle-on-off", "sk-toggle-a-123456")
    assert api.set_secret_preview(True)["enabled"] is True
    assert _mask_of("toggle-on-off") == "sk-tog…3456"
    assert api.set_secret_preview(False)["enabled"] is False
    assert _mask_of("toggle-on-off") == "******"
    assert api.set_secret_preview(True)["enabled"] is True


def test_decorate_reads_preview_setting_once():
    """列表装饰时预览开关只读一次设置，不随凭据条数线性增长。"""
    for index in range(20):
        _create(f"bulk-{index}", f"sk-bulk-{index:04d}")

    calls: list[int] = []
    original = api.read_secret_preview

    def _counting() -> bool:
        calls.append(1)
        return original()

    api.read_secret_preview = _counting
    try:
        rows = api.list_credentials()
    finally:
        api.read_secret_preview = original

    assert len([r for r in rows if r["name"].startswith("bulk-")]) == 20
    assert len(calls) == 1, f"预览设置被读取 {len(calls)} 次，应只读一次"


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
