"""
集成测试：凭据编辑不覆盖密钥（数据丢失修复验证）
1. get_credential 解锁后返回完整明文 data（含敏感字段），供编辑表单预填
2. update_credential 在敏感字段为空/缺失时保留已存明文，避免覆盖密钥
运行：python tests/test_credential_update.py
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-cred-update-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原、再删沙箱，避免同进程聚合测试
# 残留指向已删除目录的全局状态。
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

from backend import api, crypto, logger, plugin_manager, tasks  # noqa: E402

_ORIGINAL_PATHS["state_file"] = plugin_manager.STATE_FILE
_ORIGINAL_PATHS["state_cache"] = (
    set(plugin_manager._state_cache) if isinstance(plugin_manager._state_cache, set)
    else plugin_manager._state_cache)
_ORIGINAL_PATHS["state_mtime"] = plugin_manager._state_mtime
_ORIGINAL_PATHS["loaded_modules"] = dict(plugin_manager._loaded_modules)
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
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接；先清掉可能被其它模块用过的库。
    _activate_sandbox(reset=True)
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None
    tasks._STORE = SANDBOX / "tasks.json"
    tasks._tasks.clear()
    tasks._cancel_events.clear()
    tasks._loaded = True
    logger.LOG_DIR = SANDBOX / "logs"
    logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"
    plugin_manager.sync_plugins()
    # 直接注入测试密钥，模拟已解锁状态
    salt = crypto.generate_salt()
    api._set_key(crypto.derive_key("test-password", salt))


def teardown_module():
    api._set_key(None)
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
    _assert_not_under_tmp()
    shutil.rmtree(SANDBOX, ignore_errors=True)


def _create_cred():
    return api.create_credential(
        name="test-secret", credential_type="llm_openai",
        data={"base_url": "https://api.openai.com/v1",
              "api_key": "sk-real-secret", "notes": "hello"},
        auto_verify=False,
    )


def test_get_credential_returns_full_decrypted_data():
    """get_credential 解锁后应返回含敏感字段的完整明文 data"""
    cred = _create_cred()
    full = api.get_credential(cred["id"])

    assert "data" in full, "get_credential 未返回 data 字段"
    assert full["data"]["api_key"] == "sk-real-secret", \
        f"敏感字段未解密返回: {full['data'].get('api_key')!r}"
    # data_plain 仍应保持非敏感（不含 api_key），供列表展示
    assert "api_key" not in (full.get("data_plain") or {}), \
        "data_plain 不应包含敏感字段"


def test_update_credential_preserves_empty_sensitive_field():
    """敏感字段提交空值时，应保留已存密钥而非覆盖为空"""
    cred = _create_cred()

    # 模拟编辑表单未预填敏感字段 → 提交空 api_key
    api.update_credential(cred["id"], data={
        "base_url": "https://api.openai.com/v1/chat",  # 改了非敏感字段
        "api_key": "",           # 空 → 应保留原值
        "notes": "updated",
    })

    full = api.get_credential(cred["id"])
    assert full["data"]["api_key"] == "sk-real-secret", \
        f"密钥被覆盖为空或丢失: {full['data'].get('api_key')!r}"
    assert full["data"]["base_url"] == "https://api.openai.com/v1/chat", "非敏感字段应正常更新"


def test_update_credential_preserves_missing_sensitive_field():
    """敏感字段完全缺失时，也应保留已存密钥"""
    cred = _create_cred()

    api.update_credential(cred["id"], data={
        "base_url": "https://api.openai.com/v1",
        "notes": "partial",
    })

    full = api.get_credential(cred["id"])
    assert full["data"]["api_key"] == "sk-real-secret", \
        f"缺失的敏感字段应保留: {full['data'].get('api_key')!r}"


def test_update_credential_allows_changing_secret():
    """用户主动输入新密钥时，应正常更新（不被防御逻辑拦截）"""
    cred = _create_cred()

    api.update_credential(cred["id"], data={
        "base_url": "https://api.openai.com/v1",
        "api_key": "sk-new-secret",
        "notes": "",
    })

    full = api.get_credential(cred["id"])
    assert full["data"]["api_key"] == "sk-new-secret", \
        f"新密钥未生效: {full['data'].get('api_key')!r}"


def test_update_credential_group_id_none_ungroups():
    """显式传 group_id=None 应取消分组（而非被当作“不修改”）"""
    group = db.create_group("temp-group", "")
    cred = api.create_credential(
        name="grouped-secret", credential_type="llm_openai",
        data={"base_url": "https://api.openai.com/v1", "api_key": "sk-g", "notes": ""},
        group_id=group["id"], auto_verify=False,
    )
    assert db.get_credential(cred["id"])["group_id"] == group["id"]

    # 模拟前端清空分组：group_id 传 None
    api.update_credential(cred["id"], group_id=None)

    assert db.get_credential(cred["id"])["group_id"] is None, \
        "group_id=None 未取消分组"

    db.delete_credential(cred["id"])
    db.delete_group(group["id"])


def test_update_credential_group_id_omitted_keeps_group():
    """省略 group_id（哨兵默认值）应保持原分组不变"""
    group = db.create_group("temp-group-2", "")
    cred = api.create_credential(
        name="keep-group", credential_type="llm_openai",
        data={"base_url": "https://api.openai.com/v1", "api_key": "sk-k", "notes": ""},
        group_id=group["id"], auto_verify=False,
    )
    # 只改 name，不传 group_id
    api.update_credential(cred["id"], name="renamed")
    assert db.get_credential(cred["id"])["group_id"] == group["id"], \
        "省略 group_id 时不应修改分组"

    db.delete_credential(cred["id"])
    db.delete_group(group["id"])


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
