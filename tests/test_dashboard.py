"""仪表盘聚合接口测试（独立沙箱，不联网）。

覆盖：状态 / 新鲜度 / 类别 / 分组 / 风险 / 最近验证 / 系统状态，
并确认返回体不夹带凭据明文与密文；锁库后仍可读（只读聚合）。

运行：.venv/bin/python tests/test_dashboard.py
"""
import json
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-dash-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原、再删沙箱，避免同进程聚合测试
# 残留指向已删除目录的全局状态。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

# tasks._STORE 等模块在导入时固化目录；先重定向数据目录，避免写真实 data/。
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
_ORIGINAL_PATHS["tasks"] = dict(tasks._tasks)
_ORIGINAL_PATHS["cancel_events"] = dict(tasks._cancel_events)
_ORIGINAL_PATHS["tasks_loaded"] = tasks._loaded


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) - delta).isoformat()


def _make_credential(name, group_id, status, verified, message=""):
    cred = api.create_credential(
        name=name, credential_type="api_tavily",
        data={"api_key": f"tvly-{name}"}, group_id=group_id, auto_verify=False,
    )
    detail = {"status": status, "message": message, "account_info": None, "duration_ms": 5}
    db.update_credential(
        cred["id"], status=status, status_detail=detail,
        last_verified_at=verified, last_valid_at=verified if status == "valid" else None,
    )
    return cred["id"]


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
    # 任务注册表是进程内状态：清空后再跑，仪表盘的运行中/总数才与本模块数据一致。
    tasks._tasks.clear()
    tasks._cancel_events.clear()
    tasks._loaded = True
    plugin_manager.sync_plugins()
    assert api.setup_master_password("TestPass!123")["ok"] is True
    group_a = api.create_group("生产", "", "#a3e635")
    group_b = api.create_group("测试", "", "#22d3ee")
    _make_credential("fresh-valid", group_a["id"], "valid", _iso(timedelta(hours=1)), "验证通过")
    _make_credential("bad-key", group_a["id"], "invalid", _iso(timedelta(hours=2)), "401 Unauthorized")
    _make_credential("never-checked", group_b["id"], "error", None, "连接超时")
    _make_credential("never-unknown", group_b["id"], "unknown", None)
    _make_credential("stale", None, "unknown", _iso(timedelta(days=10)))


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
        _ORIGINAL_PATHS["state_file"], plugin_manager.PLUGINS_DIR / ".state.json")
    plugin_manager._state_cache = _ORIGINAL_PATHS["state_cache"]
    plugin_manager._state_mtime = _ORIGINAL_PATHS["state_mtime"]
    logger.LOG_DIR = _repo_default(_ORIGINAL_PATHS["log_dir"], default_dir / "logs")
    logger.LOG_FILE = _repo_default(
        _ORIGINAL_PATHS["log_file"], logger.LOG_DIR / "keyrealm.log")
    tasks._STORE = _repo_default(
        _ORIGINAL_PATHS["task_store"], default_dir / "tasks.json")
    tasks._tasks.clear()
    tasks._tasks.update(_ORIGINAL_PATHS["tasks"])
    tasks._cancel_events.clear()
    tasks._cancel_events.update(_ORIGINAL_PATHS["cancel_events"])
    tasks._loaded = _ORIGINAL_PATHS["tasks_loaded"]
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


def test_overview_counts_and_shapes():
    data = api.dashboard_overview()
    assert data["ok"] is True

    assert data["totals"]["credentials"] == 5
    assert data["totals"]["groups"] == 2
    assert data["totals"]["plugins"] > 0

    assert data["status"]["valid"] == 1
    assert data["status"]["invalid"] == 1
    assert data["status"]["error"] == 1
    assert data["status"]["unknown"] == 2
    assert data["health"]["valid"] == 1
    assert data["health"]["total"] == 5
    assert abs(data["health"]["rate"] - 0.2) < 1e-9

    # fresh-valid / bad-key 都在 1 天内；stale 是 10 天；never-checked 从未验证
    assert data["freshness"] == {"never": 2, "day": 2, "week": 0, "month": 1, "older": 0}

    categories = {item["category"]: item for item in data["categories"]}
    assert categories["api"]["count"] == 5
    assert categories["api"]["name"]
    assert "api_tavily" in categories["api"]["types"]


def test_groups_risks_and_recent():
    data = api.dashboard_overview()
    groups = {item["id"]: item for item in data["groups"]}
    assert groups[None]["count"] == 1
    assert sum(item["count"] for item in data["groups"]) == 5

    risks = data["risks"]
    assert [item["severity"] for item in risks] == [0, 1, 2, 3]
    assert risks[0]["name"] == "bad-key"
    assert "401" in risks[0]["reason"]
    assert risks[2]["name"] == "never-unknown"
    assert risks[2]["reason"] == "从未验证"
    assert "天未验证" in risks[3]["reason"]

    recent = data["recent"]
    assert [item["name"] for item in recent][:2] == ["fresh-valid", "bad-key"]
    assert all(item["at"] for item in recent)


def test_tasks_schedules_and_system():
    data = api.dashboard_overview()
    assert set(data["tasks"]) == {"running", "total", "items"}
    assert data["tasks"]["running"] == 0
    assert set(data["schedules"]) == {"total", "enabled", "next_run_at"}
    system = data["system"]
    assert {"mcp", "proxy", "tls_version", "anonymous"} <= set(system)
    assert "running" in system["mcp"]
    assert "display" in system["proxy"]


def test_readable_while_locked_and_no_secrets():
    api.lock_vault()
    data = api.dashboard_overview()
    assert data["totals"]["credentials"] == 5

    # 聚合返回体不能出现凭据明文 / 密文 / 数据字段
    blob = json.dumps(data, ensure_ascii=False)
    for forbidden in ("data_plain", "data_encrypted", "tvly-"):
        assert forbidden not in blob


def test_restricted_status_is_first_class():
    """插件会返回 restricted（已认证但受配额 / 白名单限制），仪表盘与手动标记都要认它。"""
    if api._get_key() is None:
        assert api.unlock("TestPass!123", auto_check=False)["ok"] is True
    before = api.dashboard_overview()["status"].get("restricted", 0)
    cid = _make_credential("limited-key", None, "restricted",
                           _iso(timedelta(minutes=5)), "IP 白名单")
    try:
        data = api.dashboard_overview()
        assert data["status"]["restricted"] == before + 1
        res = api.set_credential_status(cid, "restricted", "手动复核")
        assert res.get("ok") is True
        assert res["credential"]["status"] == "restricted"
    finally:
        db.delete_credential(cid)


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
