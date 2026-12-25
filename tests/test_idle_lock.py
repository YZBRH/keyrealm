"""空闲自动锁定（backend/idle_lock.py）契约测试。

覆盖三块：
1. 纯函数 ``should_lock`` 的判定边界（关闭 / 未到点 / 到点 / 有任务顺延）；
2. 常量自洽（``OPTIONS`` 与 ``ALLOWED_MINUTES`` 必须一一对应，否则界面会给出后端拒绝的档位）；
3. 设置项 ``auto_lock_minutes`` 的读写往返与非法值拒绝。

隔离方式与 test_dashboard.py 一致：数据库 / 任务文件 / 日志全部落在
``tempfile.mkdtemp`` 的沙箱目录，结束清理，绝不触碰真实 data/。

运行：.venv/bin/python tests/test_idle_lock.py
"""
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-idle-"))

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

from backend import api, idle_lock, logger, tasks  # noqa: E402

_ORIGINAL_PATHS["log_dir"] = logger.LOG_DIR
_ORIGINAL_PATHS["log_file"] = logger.LOG_FILE
_ORIGINAL_PATHS["task_store"] = tasks._STORE
_ORIGINAL_PATHS["tasks"] = dict(tasks._tasks)
_ORIGINAL_PATHS["cancel_events"] = dict(tasks._cancel_events)
_ORIGINAL_PATHS["tasks_loaded"] = tasks._loaded

# 模块级路径默认指向真实 data/，测试里一并改到沙箱。
tasks._tasks.clear()
tasks._cancel_events.clear()
tasks._loaded = True
logger.LOG_DIR = SANDBOX / "logs"
logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"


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
    # 上一个模块可能留下看门狗线程；先停掉再切沙箱，避免它继续读旧路径。
    idle_lock.stop()
    # 同批其它模块可能已把路径改成自己的沙箱或复原成仓库默认值；重新激活并清库。
    _activate_sandbox(reset=True)
    tasks._STORE = SANDBOX / "tasks.json"
    tasks._tasks.clear()
    tasks._cancel_events.clear()
    tasks._loaded = True
    logger.LOG_DIR = SANDBOX / "logs"
    logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"


def teardown_module():
    # **必须最先停看门狗**：``api.set_auto_lock(>0)`` 会拉起后台线程，它每个周期都要
    # 调 ``db.get_setting``。若拖到下面把路径还原成仓库默认值之后线程还在跑，下一拍就会
    # 在真实 ``data/`` 上读/建 ``credentials.db``（曾真实发生）。
    idle_lock.stop()
    assert idle_lock._thread is None, "看门狗线程未重置"
    assert not any(t.name == "idle-lock" and t.is_alive()
                   for t in threading.enumerate()), "teardown 后仍有 idle-lock 线程"
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    db.DB_PATH = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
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
    assert _paths._data_dir_override is None, _paths._data_dir_override
    assert db.DATA_DIR == default_dir, db.DATA_DIR
    assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
    _assert_not_under_tmp()
    shutil.rmtree(SANDBOX, ignore_errors=True)


# ── 1. 纯判定逻辑 ────────────────────────────────────────

def test_disabled_never_locks():
    """关闭（0 或负数）时永远不锁，哪怕空闲了非常久。"""
    assert idle_lock.should_lock(now=10_000.0, last=0.0, minutes=0, running_count=0) is False
    assert idle_lock.should_lock(now=10_000.0, last=0.0, minutes=-5, running_count=0) is False


def test_not_yet_idle_does_not_lock():
    """差 1 秒未到点：不锁。"""
    assert idle_lock.should_lock(now=59.0, last=0.0, minutes=1, running_count=0) is False


def test_locks_exactly_at_threshold():
    """正好到点即锁（边界取 `>=`，不是 `>`）。"""
    assert idle_lock.should_lock(now=60.0, last=0.0, minutes=1, running_count=0) is True
    assert idle_lock.should_lock(now=300.0, last=0.0, minutes=5, running_count=0) is True


def test_running_tasks_defer_the_lock():
    """到点了但后台有任务在跑：顺延（本轮不锁）；任务结束后仍空闲才锁。"""
    assert idle_lock.should_lock(now=3600.0, last=0.0, minutes=1, running_count=3) is False
    assert idle_lock.should_lock(now=3600.0, last=0.0, minutes=1, running_count=0) is True


# ── 2. 常量自洽 ──────────────────────────────────────────

def test_options_match_allowed_minutes():
    """界面下发的档位必须与后端白名单完全一致，顺序也一致。"""
    assert tuple(opt["value"] for opt in idle_lock.OPTIONS) == idle_lock.ALLOWED_MINUTES
    assert idle_lock.OPTIONS[0]["value"] == idle_lock.DEFAULT_MINUTES
    for opt in idle_lock.OPTIONS:
        assert isinstance(opt["label"], str) and opt["label"]


# ── 3. 设置项读写 ────────────────────────────────────────

def test_read_minutes_falls_back_on_garbage():
    """库里存了非法值 / 空值 → 回落到默认（关闭），不能让界面卡住。"""
    for bad in ("", "  ", "0x10", "abc", "7", "-1", "999"):
        db.set_setting(idle_lock.SETTING_KEY, bad)
        assert idle_lock.read_minutes() == idle_lock.DEFAULT_MINUTES, f"非法值 {bad!r} 未回落"


def test_get_auto_lock_shape():
    """get_auto_lock 必须同时给「当前值」与「可选档位」。"""
    db.set_setting(idle_lock.SETTING_KEY, "10")
    got = api.get_auto_lock()
    assert got["minutes"] == 10
    assert [opt["value"] for opt in got["options"]] == list(idle_lock.ALLOWED_MINUTES)


def test_set_auto_lock_round_trip():
    """写入合法档位后，读回来必须一致。"""
    for value in idle_lock.ALLOWED_MINUTES:
        res = api.set_auto_lock(value)
        assert res.get("ok") is True, f"档位 {value} 被拒: {res}"
        assert res["minutes"] == value
        assert idle_lock.read_minutes() == value
        assert db.get_setting(idle_lock.SETTING_KEY) == str(value)


def test_set_auto_lock_rejects_unknown_value():
    """不在白名单里的档位必须拒绝，且保持库中现值不变。"""
    db.set_setting(idle_lock.SETTING_KEY, "5")
    for bad in (2, 7, -1, 999):
        res = api.set_auto_lock(bad)
        assert res.get("ok") is False, f"非法档位 {bad} 竟被接受"
        assert db.get_setting(idle_lock.SETTING_KEY) == "5", "拒绝时不应改动库中值"


def test_set_auto_lock_rejects_non_numeric():
    """非数字输入（桥接传了字符串/None/列表）必须拒绝而不是抛异常。"""
    for bad in ("abc", None, [1], {}):
        res = api.set_auto_lock(bad)
        assert res.get("ok") is False, f"非数字 {bad!r} 竟被接受"


def test_set_auto_lock_rejects_float_string():
    """'5.5' 这类浮点串应被拒绝（int() 会抛，走的是非法分支）。"""
    res = api.set_auto_lock("5.5")
    assert res.get("ok") is False


def test_touch_resets_idle_clock():
    """touch() 之后空闲时长归零，不会立刻命中锁定。"""
    idle_lock.touch()
    last = idle_lock.last_activity()
    assert idle_lock.should_lock(now=last + 1.0, last=last, minutes=1, running_count=0) is False
    assert idle_lock.should_lock(now=last + 61.0, last=last, minutes=1, running_count=0) is True


def test_restart_after_stop_timeout_retires_old_loop():
    """stop 超时后旧线程仍被阻塞时，重启不能让旧代恢复轮询。"""
    import time

    old_tick = idle_lock._tick
    old_watch = idle_lock.WATCH_INTERVAL
    old_timeout = idle_lock.STOP_TIMEOUT
    entered = threading.Event()
    release = threading.Event()
    per_thread = {}
    first_id = {}

    def blocking_tick():
        tid = threading.get_ident()
        per_thread[tid] = per_thread.get(tid, 0) + 1
        if not first_id:
            first_id["id"] = tid
            entered.set()
            release.wait(2)
        return False

    try:
        idle_lock.stop()
        idle_lock.WATCH_INTERVAL = 0.01
        idle_lock.STOP_TIMEOUT = 0.05
        idle_lock._tick = blocking_tick
        idle_lock.start()
        assert entered.wait(1)
        first = idle_lock._thread
        assert first is not None and first.is_alive()
        idle_lock.stop()  # join 超时，旧线程仍在阻塞的 tick 里
        assert first.is_alive()
        idle_lock.start()
        second = idle_lock._thread
        assert second is not None and second is not first and second.is_alive()
        release.set()
        deadline = time.monotonic() + 1.0
        while first.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not first.is_alive(), "旧代看门狗恢复后未退出"
        old_count = per_thread.get(first_id["id"], 0)
        time.sleep(0.05)
        assert per_thread.get(first_id["id"], 0) == old_count, "旧代线程恢复后仍在轮询"
    finally:
        release.set()
        idle_lock.stop()
        idle_lock._tick = old_tick
        idle_lock.WATCH_INTERVAL = old_watch
        idle_lock.STOP_TIMEOUT = old_timeout


if __name__ == "__main__":
    setup_module()
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
            failed += 1
    teardown_module()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
