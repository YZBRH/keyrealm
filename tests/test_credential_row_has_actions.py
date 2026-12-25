"""凭据列表行级 has_actions：按凭据数据判定、缓存失效、插件禁用与异常兜底（独立沙箱）。

运行：.venv/bin/python tests/test_credential_row_has_actions.py
"""
import json
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-row-actions-"))

from backend import paths as _paths  # noqa: E402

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
    """把 db 全局路径指回本模块沙箱并重建连接。"""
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
from backend.crypto import encrypt_dict  # noqa: E402

_ORIGINAL_PATHS["loaded_modules"] = dict(plugin_manager._loaded_modules)
_ORIGINAL_PATHS["plugins_dir"] = plugin_manager.PLUGINS_DIR
_ORIGINAL_PATHS["state_file"] = plugin_manager.STATE_FILE
_ORIGINAL_PATHS["state_cache"] = plugin_manager._state_cache
_ORIGINAL_PATHS["state_mtime"] = plugin_manager._state_mtime
_ORIGINAL_PATHS["log_dir"] = logger.LOG_DIR
_ORIGINAL_PATHS["log_file"] = logger.LOG_FILE
_ORIGINAL_PATHS["task_store"] = tasks._STORE

plugin_manager.STATE_FILE = SANDBOX / ".state.json"
plugin_manager._state_cache = None
plugin_manager._state_mtime = None
logger.LOG_DIR = SANDBOX / "logs"
logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"
tasks._STORE = SANDBOX / "tasks.json"


def _prepare_data():
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None
    logger.LOG_DIR = SANDBOX / "logs"
    logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"
    tasks._STORE = SANDBOX / "tasks.json"
    plugin_manager._loaded_modules.clear()
    plugin_manager._plugin_source_cache.clear()
    plugin_manager.sync_plugins()
    api._mask_cache.clear()
    api._actions_cache.clear()
    assert api.setup_master_password("TestPass!123")["ok"] is True


_prepare_data()


def setup_module():
    _activate_sandbox(reset=True)
    (SANDBOX / ".state.json").unlink(missing_ok=True)
    _prepare_data()


def teardown_module():
    api.lock_vault()
    api._mask_cache.clear()
    api._actions_cache.clear()
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    db.DB_PATH = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
    plugin_manager.PLUGINS_DIR = _repo_default(
        _ORIGINAL_PATHS["plugins_dir"], plugin_manager.PLUGINS_DIR)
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
    shutil.rmtree(SANDBOX, ignore_errors=True)


AMAP_SECRET = "amap-secret-key-0123456789"


def _amap(name, key_type="web_service"):
    result = api.create_credential(
        name=name,
        credential_type="map_amap",
        data={"key": AMAP_SECRET, "key_type": key_type, "notes": ""},
        auto_verify=False,
    )
    assert "error" not in result, result
    return result


def _row(token, cred_id):
    rows = api.list_credentials(search=token)
    return next(row for row in rows if row["id"] == cred_id)


def test_row_has_actions_reflects_actions_data_and_hides_secrets():
    token = "ha-data-token"
    web = _amap(f"{token}-web", "web_service")
    jsapi = _amap(f"{token}-jsapi", "jsapi")
    # 另一款按数据返回空 actions 的插件（openai chatgpt 模式缺 access_token）
    key = api._get_key()
    openai_missing = db.create_credential(
        name=f"{token}-openai",
        credential_type="llm_openai",
        data_encrypted=encrypt_dict(key, {"auth_mode": "chatgpt", "access_token": ""}),
        data_plain={"auth_mode": "chatgpt"},
    )

    rows = {row["id"]: row for row in api.list_credentials(search=token)}
    assert rows[web["id"]]["has_actions"] is True
    assert rows[jsapi["id"]]["has_actions"] is False
    assert rows[openai_missing["id"]]["has_actions"] is False

    page = api.list_credentials_page(search=token, offset=0, limit=50)
    page_rows = {row["id"]: row for row in page["items"]}
    assert page_rows[web["id"]]["has_actions"] is True
    assert page_rows[jsapi["id"]]["has_actions"] is False

    by_ids = api.list_credentials_by_ids([web["id"], jsapi["id"]])
    assert [row["has_actions"] for row in by_ids] == [True, False]

    dumped = json.dumps(list(rows.values()), ensure_ascii=False)
    assert AMAP_SECRET not in dumped
    assert all("data_encrypted" not in row for row in rows.values())


def test_row_has_actions_cache_reuses_and_invalidates_on_data_update():
    token = "ha-cache-token"
    cred = _amap(f"{token}-a", "web_service")
    real = plugin_manager.credential_has_actions
    calls = []

    def counting(credential_type, data):
        calls.append((credential_type, data.get("key_type")))
        return real(credential_type, data)

    with patch.object(plugin_manager, "credential_has_actions", side_effect=counting):
        assert _row(token, cred["id"])["has_actions"] is True
        first_calls = len(calls)
        assert first_calls >= 1
        assert _row(token, cred["id"])["has_actions"] is True
        assert len(calls) == first_calls, "相同密文重复列表应命中缓存"

    updated = api.update_credential(
        cred["id"],
        data={"key": AMAP_SECRET, "key_type": "jsapi", "notes": ""},
        auto_verify=False,
    )
    assert "error" not in updated, updated
    assert _row(token, cred["id"])["has_actions"] is False

    updated = api.update_credential(
        cred["id"],
        data={"key": AMAP_SECRET, "key_type": "web_service", "notes": ""},
        auto_verify=False,
    )
    assert "error" not in updated, updated
    assert _row(token, cred["id"])["has_actions"] is True


def test_decorate_credentials_empty_and_warm_cache_skip_plugin_scan():
    with patch.object(api, "_get_key", side_effect=AssertionError("empty list should not unlock")), \
            patch.object(db, "list_plugins", side_effect=AssertionError("empty list should not scan plugins")):
        assert api._decorate_credentials([]) == []
    token = "ha-lazy-schema-token"
    cred = _amap(token, "web_service")
    assert _row(token, cred["id"])["has_actions"] is True  # 预热掩码与 has_actions 缓存
    with patch.object(db, "list_plugins", side_effect=AssertionError("warm cache should not scan plugins")):
        assert _row(token, cred["id"])["has_actions"] is True


def test_plugin_disabled_forces_false_and_recovers():
    token = "ha-disabled-token"
    cred = _amap(f"{token}-a", "web_service")
    assert _row(token, cred["id"])["has_actions"] is True
    try:
        result = plugin_manager.set_plugin_enabled("map_amap", False)
        assert result["ok"] is True, result
        assert _row(token, cred["id"])["has_actions"] is False
    finally:
        result = plugin_manager.set_plugin_enabled("map_amap", True)
        assert result["ok"] is True, result
    assert _row(token, cred["id"])["has_actions"] is True


def test_actions_exception_marks_false_without_breaking_list():
    token = "ha-error-token"
    cred = _amap(f"{token}-a", "web_service")
    broken = SimpleNamespace(__name__="broken_map_amap",
                            actions=lambda data: (_ for _ in ()).throw(RuntimeError("boom")))
    plugin_manager._loaded_modules["map_amap"] = broken
    api._actions_cache.clear()
    try:
        rows = api.list_credentials(search=token)
        row = next(item for item in rows if item["id"] == cred["id"])
        assert row["has_actions"] is False
    finally:
        plugin_manager._loaded_modules.pop("map_amap", None)
        api._actions_cache.clear()


def _make_temp_plugins_dir():
    """在沙箱内搭一个只含 map_amap 的最小 plugins/ 目录（真实插件目录只读复制）。"""
    root = SANDBOX / "fake_plugins"
    shutil.rmtree(root, ignore_errors=True)
    (root / "map").mkdir(parents=True)
    shutil.copy2(
        _ORIGINAL_PATHS["plugins_dir"] / "map" / "category.json",
        root / "map" / "category.json",
    )
    shutil.copytree(
        _ORIGINAL_PATHS["plugins_dir"] / "map" / "amap",
        root / "map" / "amap",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return root


@contextmanager
def _scoped_plugins_dir(tmp_root):
    """把 PLUGINS_DIR / STATE_FILE 临时指向沙箱插件副本；退出时恢复并重新同步真实插件。"""
    orig_dir = plugin_manager.PLUGINS_DIR
    orig_state = plugin_manager.STATE_FILE
    try:
        plugin_manager.PLUGINS_DIR = tmp_root
        plugin_manager.STATE_FILE = SANDBOX / ".state-scoped.json"
        plugin_manager._state_cache = None
        plugin_manager._state_mtime = None
        plugin_manager.sync_plugins()
        yield
    finally:
        plugin_manager.PLUGINS_DIR = orig_dir
        plugin_manager.STATE_FILE = orig_state
        plugin_manager._state_cache = None
        plugin_manager._state_mtime = None
        plugin_manager.sync_plugins()
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_row_has_actions_cache_invalidates_on_plugin_reload():
    """相同密文、相同 enabled，仅插件模块行为改变（等价 sync_plugins 热重载）→ 自动重算。"""
    token = "ha-reload-token"
    cred = _amap(f"{token}-a", "web_service")
    assert _row(token, cred["id"])["has_actions"] is True  # 先填充缓存
    tmp_root = _make_temp_plugins_dir()
    with _scoped_plugins_dir(tmp_root):
        # 热同步一次同行为副本，确认缓存复用后仍为 True
        assert _row(token, cred["id"])["has_actions"] is True
        # 改写副本插件的 actions() 使其返回空列表，再走 sync_plugins 重载
        plugin_py = tmp_root / "map" / "amap" / "plugin.py"
        plugin_py.write_text(
            plugin_py.read_text(encoding="utf-8")
            + "\n\ndef actions(data):\n    return []\n",
            encoding="utf-8",
        )
        plugin_manager.sync_plugins()
        # 不手工清 api._actions_cache：代际变化应使行级判定自动变为 False
        assert _row(token, cred["id"])["has_actions"] is False


def test_row_has_actions_cache_invalidates_on_plugin_removed():
    """插件目录被删除 → sync_plugins 卸载模块并删除插件记录 → has_actions 自动 False。"""
    token = "ha-remove-token"
    cred = _amap(f"{token}-a", "web_service")
    assert _row(token, cred["id"])["has_actions"] is True  # 先填充缓存
    tmp_root = _make_temp_plugins_dir()
    with _scoped_plugins_dir(tmp_root):
        assert _row(token, cred["id"])["has_actions"] is True
        shutil.rmtree(tmp_root / "map" / "amap")
        plugin_manager.sync_plugins()
        assert db.get_plugin_by_type("map_amap") is None
        assert "map_amap" not in plugin_manager._loaded_modules
        # 不手工清 api._actions_cache：卸载 / 删除记录应使缓存自动失效
        assert _row(token, cred["id"])["has_actions"] is False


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
    teardown_module()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
