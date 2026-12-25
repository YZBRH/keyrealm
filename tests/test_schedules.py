"""
集成测试：定时计划（schedule）两个后端契约 bug 的修复验证
1. update_schedule 必须能以 (id, payload_dict) 位置参数形式调用（pywebview 桥接）
2. type-scoped 计划必须把 target_id 当作 credential_type 过滤，而非验证全部
运行：python tests/test_schedules.py
"""
import shutil
import sys
import tempfile
from contextlib import contextmanager
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-schedules-"))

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

from backend import api, logger, scheduler, tasks  # noqa: E402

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
    # 同批其它模块可能已把路径改成自己的沙箱或复原成仓库默认值；重新激活并清库。
    _activate_sandbox(reset=True)
    tasks._STORE = SANDBOX / "tasks.json"
    tasks._tasks.clear()
    tasks._cancel_events.clear()
    tasks._loaded = True
    logger.LOG_DIR = SANDBOX / "logs"
    logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"


def teardown_module():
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


# ── Bug 1: update_schedule 位置参数契约 ──────────────────

def test_update_schedule_accepts_payload_dict():
    """前端以 update_schedule(id, payload_dict) 调用，必须能解包更新"""
    sched = db.create_schedule(
        name="test-update", trigger_type="interval",
        trigger_args={"hours": 6}, target_scope="all", target_id=None,
    )
    # 模拟 pywebview 桥接：位置参数 (id, payload)
    result = api.update_schedule(sched["id"], {"name": "renamed", "enabled": False})
    assert isinstance(result, list), "update_schedule 应返回计划列表"

    updated = next(s for s in db.list_schedules() if s["id"] == sched["id"])
    assert updated["name"] == "renamed", f"name 未更新: {updated['name']}"
    assert not updated["enabled"], "enabled 未更新为 False"

    db.delete_schedule(sched["id"])


def test_update_schedule_signature_is_positional():
    """update_schedule 第二参数必须是普通位置参数（非 **kwargs），否则 JS 无法触达"""
    import inspect
    sig = inspect.signature(api.update_schedule)
    params = list(sig.parameters.values())
    # 不能有 VAR_KEYWORD（**kwargs）
    assert not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params), \
        "update_schedule 仍含 **kwargs，pywebview 桥接无法传入"
    # 第二个参数应为 payload（POSITIONAL_OR_KEYWORD）
    assert len(params) >= 2
    assert params[1].name == "payload", f"第二参数应为 payload，实际 {params[1].name}"


def test_update_schedule_empty_payload_noop():
    """空 payload 不应报错"""
    sched = db.create_schedule(
        name="test-noop", trigger_type="interval", trigger_args={"minutes": 30},
    )
    result = api.update_schedule(sched["id"], {})
    assert isinstance(result, list)
    db.delete_schedule(sched["id"])


# ── Bug 2: type-scoped 计划过滤 ──────────────────────────

def test_type_scoped_schedule_reads_target_id_as_credential_type():
    """_run_schedule 在 scope=='type' 时应把 target_id 作为 credential_type 传给 batch_verify"""
    captured = {}

    def fake_batch_verify(scope="all", group_id=None, credential_type=None, trigger_type="manual"):
        captured["scope"] = scope
        captured["group_id"] = group_id
        captured["credential_type"] = credential_type

    orig = scheduler.batch_verify
    orig_update = db.update_schedule
    scheduler.batch_verify = fake_batch_verify
    db.update_schedule = lambda *a, **k: None  # 避免写库
    try:
        schedule = {
            "id": 999,
            "target_scope": "type",
            "target_id": "llm_openai",  # 前端把类型名存进 target_id
        }
        scheduler._run_schedule(schedule)
    finally:
        scheduler.batch_verify = orig
        db.update_schedule = orig_update

    assert captured["scope"] == "type"
    assert captured["credential_type"] == "llm_openai", \
        f"type-scoped 计划未正确读取 credential_type: {captured}"
    assert captured["group_id"] is None


def test_group_scoped_schedule_reads_target_id_as_group_id():
    """_run_schedule 在 scope=='group' 时应把 target_id 作为 group_id"""
    captured = {}

    def fake_batch_verify(scope="all", group_id=None, credential_type=None, trigger_type="manual"):
        captured.update(scope=scope, group_id=group_id, credential_type=credential_type)

    orig = scheduler.batch_verify
    orig_update = db.update_schedule
    scheduler.batch_verify = fake_batch_verify
    db.update_schedule = lambda *a, **k: None
    try:
        scheduler._run_schedule({"id": 998, "target_scope": "group", "target_id": 5})
    finally:
        scheduler.batch_verify = orig
        db.update_schedule = orig_update

    assert captured["scope"] == "group"
    assert captured["group_id"] == 5
    assert captured["credential_type"] is None


def test_target_id_roundtrips_int_and_str():
    """target_id 列须能同时保存 int(分组) 与 str(类型) 并原样读回（SQLite 动态类型亲和）"""
    g = db.create_schedule(name="grp", trigger_type="interval", trigger_args={"hours": 1},
                           target_scope="group", target_id=7)
    t = db.create_schedule(name="typ", trigger_type="interval", trigger_args={"hours": 1},
                           target_scope="type", target_id="llm_openai")

    g_read = next(s for s in db.list_schedules() if s["id"] == g["id"])
    t_read = next(s for s in db.list_schedules() if s["id"] == t["id"])

    assert g_read["target_id"] == 7 and isinstance(g_read["target_id"], int), \
        f"分组 target_id 应为 int 7，实际 {g_read['target_id']!r}"
    assert t_read["target_id"] == "llm_openai" and isinstance(t_read["target_id"], str), \
        f"类型 target_id 应为 str，实际 {t_read['target_id']!r}"

    db.delete_schedule(g["id"])
    db.delete_schedule(t["id"])


# ── scope=='credentials'：只验证勾选的具体凭据 ────────────

def test_credentials_scoped_schedule_passes_credential_ids():
    """_run_schedule 在 scope=='credentials' 时应把勾选 id 原样交给 batch_verify"""
    captured = {}

    def fake_batch_verify(**kwargs):
        captured.update(kwargs)

    orig = scheduler.batch_verify
    orig_update = db.update_schedule
    scheduler.batch_verify = fake_batch_verify
    db.update_schedule = lambda *a, **k: None
    try:
        scheduler._run_schedule({
            "id": 997,
            "name": "勾选巡检",
            "target_scope": "credentials",
            "target_id": None,
            "credential_ids": [3, 1, 2],
        })
    finally:
        scheduler.batch_verify = orig
        db.update_schedule = orig_update

    assert captured.get("credential_ids") == [3, 1, 2], \
        f"未把勾选 id 交给 batch_verify: {captured}"
    assert captured.get("trigger_type") == "schedule"


def test_credentials_scoped_empty_selection_is_skipped():
    """空勾选必须短路：batch_verify 对空 credential_ids 视同「不带筛选」→ 会去验全库"""
    called = {"n": 0}

    def fake_batch_verify(**kwargs):
        called["n"] += 1

    ran = {"n": 0}
    orig = scheduler.batch_verify
    orig_update = db.update_schedule
    scheduler.batch_verify = fake_batch_verify
    db.update_schedule = lambda *a, **k: ran.__setitem__("n", ran["n"] + 1)
    try:
        scheduler._run_schedule({
            "id": 996, "name": "空勾选", "target_scope": "credentials",
            "target_id": None, "credential_ids": [],
        })
        # 字段缺失（老记录 / 坏数据）同样按空处理，不许掉进全库分支
        scheduler._run_schedule({
            "id": 995, "name": "字段缺失", "target_scope": "credentials", "target_id": None,
        })
    finally:
        scheduler.batch_verify = orig
        db.update_schedule = orig_update

    assert called["n"] == 0, "空勾选不应触发任何验证（否则会验全库）"
    assert ran["n"] == 2, "跳过也算「运行过」，应刷新 last_run_at"


def test_credential_ids_roundtrip():
    """credential_ids 列须能存入并读回为 int 列表；坏值丢弃而非抛错"""
    sched = db.create_schedule(
        name="ids", trigger_type="interval", trigger_args={"hours": 1},
        target_scope="credentials", target_id=None, credential_ids=[5, 2],
    )
    read = next(s for s in db.list_schedules() if s["id"] == sched["id"])
    assert read["credential_ids"] == [5, 2], f"credential_ids 未原样读回: {read['credential_ids']!r}"

    # 其它 scope 不传时为空列表（不是 None，前端 v-model 需要数组）
    plain = db.create_schedule(name="plain", trigger_type="interval",
                               trigger_args={"hours": 1}, target_scope="all", target_id=None)
    plain_read = next(s for s in db.list_schedules() if s["id"] == plain["id"])
    assert plain_read["credential_ids"] == []

    db.delete_schedule(sched["id"])
    db.delete_schedule(plain["id"])


@contextmanager
def _fake_batch():
    events = []
    creds = [{"id": 1, "credential_type": "fake"}]
    with (patch.object(db, "list_credentials", return_value=creds),
          patch.object(scheduler.plugin_manager, "batchable_types", return_value={"fake"}),
          patch.object(scheduler, "_push_event", lambda name, data: events.append((name, data))),
          patch.object(scheduler, "verify_single_credential") as verify,
          patch.object(scheduler, "_executor") as outer,
          patch.object(scheduler, "ThreadPoolExecutor") as pool):
        yield events, verify, outer, pool
        assert [name for name, _ in events] == ["vault:batch_verify_started", "vault:batch_verify_done"]
        assert tasks.running_count() == 0
        assert tasks.clear_finished() == 1
        assert events[0][1]["task_id"] not in tasks._cancel_events


def test_cancel_before_batch_starts():
    with _fake_batch() as (events, verify, outer, pool):
        assert scheduler.batch_verify(concurrency=1) == 1
        tid = events[0][1]["task_id"]
        assert tasks.cancel(tid)
        outer.submit.call_args.args[0]()
        verify.assert_not_called()
        pool.assert_not_called()
        assert tasks.get(tid)["status"] == tasks.CANCELED
        assert events[-1][1]["canceled"] and events[-1][1]["done"] == 0


def test_batch_executor_failures_finish_once():
    for stage in ("outer", "init", "submit"):
        with _fake_batch() as (events, verify, outer, pool):
            target = {"outer": outer.submit, "init": pool, "submit": pool.return_value.submit}[stage]
            target.side_effect = RuntimeError("executor unavailable")
            if stage == "outer":
                try:
                    scheduler.batch_verify(concurrency=1)
                except RuntimeError as exc:
                    assert str(exc) == "executor unavailable"
                else:
                    raise AssertionError("外层提交异常应继续向调用方传播")
            else:
                assert scheduler.batch_verify(concurrency=1) == 1
                outer.submit.call_args.args[0]()
            task = tasks.get(events[0][1]["task_id"])
            assert task["status"] == tasks.FAILED and task["finished_at"]
            assert "executor unavailable" in task["error"]
            assert events[-1][1]["error"] == 1
            verify.assert_not_called()
            if stage == "submit":
                pool.return_value.shutdown.assert_called_once_with(wait=False, cancel_futures=True)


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
