"""批量验证取消：started 事件带 task_id，取消后任务以 canceled 结束。"""
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-batch-cancel-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原、再删沙箱，避免同进程聚合测试
# 残留指向已删除目录的全局状态。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

# tasks._STORE / logger.LOG_DIR 在模块导入时固化；先重定向数据目录，避免写真实 data/。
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

from backend import api, logger, plugin_manager, scheduler, tasks  # noqa: E402

_ORIGINAL_PATHS["loaded_modules"] = dict(plugin_manager._loaded_modules)
# 仓库级状态文件与导入期固化的日志/任务路径：先快照，teardown 复原。
_ORIGINAL_PATHS["state_file"] = plugin_manager.STATE_FILE
_ORIGINAL_PATHS["state_cache"] = (
    set(plugin_manager._state_cache) if isinstance(plugin_manager._state_cache, set)
    else plugin_manager._state_cache)
_ORIGINAL_PATHS["state_mtime"] = plugin_manager._state_mtime
_ORIGINAL_PATHS["log_dir"] = logger.LOG_DIR
_ORIGINAL_PATHS["log_file"] = logger.LOG_FILE
_ORIGINAL_PATHS["task_store"] = tasks._STORE


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接；先清掉可能被其它模块用过的库。
    _activate_sandbox(reset=True)
    # plugins/.state.json 是仓库级状态文件：重定向到沙箱，避免读到仓库启停状态，
    # 也避免 sync_plugins 的 _write_disabled 写回仓库。缓存按 mtime 失效，换文件后清空。
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None
    # 日志 / 任务落盘同样重定向，避免写真实 data/ 或上一个模块残留的 /tmp 沙箱。
    logger.LOG_DIR = SANDBOX / "logs"
    logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"
    tasks._STORE = SANDBOX / "tasks.json"
    plugin_manager.sync_plugins()
    assert api.setup_master_password("TestPass!123")["ok"] is True


def teardown_module():
    api.lock_vault()
    # 先复原全局路径/插件缓存，再删沙箱。
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    db.DB_PATH = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
    plugin_manager.STATE_FILE = _repo_default(
        _ORIGINAL_PATHS["state_file"], plugin_manager.PLUGINS_DIR / ".state.json")
    plugin_manager._state_cache = _ORIGINAL_PATHS["state_cache"]
    plugin_manager._state_mtime = _ORIGINAL_PATHS["state_mtime"]
    logger.LOG_DIR = _repo_default(_ORIGINAL_PATHS["log_dir"], default_dir / "logs")
    logger.LOG_FILE = _repo_default(
        _ORIGINAL_PATHS["log_file"], logger.LOG_DIR / "keyrealm.log")
    tasks._STORE = _repo_default(
        _ORIGINAL_PATHS["task_store"], default_dir / "tasks.json")
    plugin_manager._loaded_modules.clear()
    plugin_manager._loaded_modules.update(_ORIGINAL_PATHS["loaded_modules"])
    # 复原后必须指回仓库默认值，而不是已删除的 /tmp 沙箱。
    assert _paths._data_dir_override is None, _paths._data_dir_override
    assert db.DATA_DIR == default_dir, db.DATA_DIR
    assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
    assert plugin_manager.STATE_FILE == plugin_manager.PLUGINS_DIR / ".state.json", (
        plugin_manager.STATE_FILE)
    assert logger.LOG_DIR == default_dir / "logs", logger.LOG_DIR
    assert tasks._STORE == default_dir / "tasks.json", tasks._STORE
    shutil.rmtree(SANDBOX, ignore_errors=True)


def test_cancel_marks_batch_canceled_and_reports_task_id():
    cred = api.create_credential(
        "批量取消测试", "llm_openai",
        {"api_key": "sk-test", "base_url": "https://api.example.com/v1"},
        auto_verify=False,
    )

    events = []
    started = threading.Event()
    release = threading.Event()
    done = threading.Event()

    original_push = scheduler._push_event
    original_verify = scheduler.verify_single_credential

    def fake_push(name, detail=None):
        events.append((name, detail or {}))
        if name == "vault:batch_verify_started":
            started.set()
        elif name == "vault:batch_verify_done":
            done.set()

    def fake_verify(credential_id, trigger_type="manual"):
        release.wait(10)
        return {"status": "valid", "message": "ok"}

    scheduler._push_event = fake_push
    scheduler.verify_single_credential = fake_verify
    try:
        total = scheduler.batch_verify(credential_ids=[cred["id"]],
                                       trigger_type="manual", concurrency=1)
        assert total == 1
        assert started.wait(5), "没有收到 batch_verify_started"

        started_event = next(e for e in events if e[0] == "vault:batch_verify_started")[1]
        task_id = started_event.get("task_id")
        assert task_id, "started 事件缺少 task_id"

        assert tasks.cancel(task_id) is True
        release.set()
        assert done.wait(10), "没有收到 batch_verify_done"

        done_event = next(e for e in events if e[0] == "vault:batch_verify_done")[1]
        assert done_event.get("canceled") is True
        assert done_event.get("done") in (0, 1)
    finally:
        release.set()
        scheduler._push_event = original_push
        scheduler.verify_single_credential = original_verify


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
