"""Round 77 回归：插件代际必须在模块替换 / 卸载完成之后推进。

覆盖缺陷：``load_plugin`` / ``_unload_plugin`` / ``sync_plugins`` 过去在替换或移除
``_loaded_modules`` 之前就递增插件代际。并发 ``list_credentials()`` 会捕获递增后的
代际、却读到旧模块，把旧模块的 ``has_actions`` 结果写进 ``api._actions_cache``；
重载 / 卸载完成后代际不再变化，陈旧缓存持续命中。

运行：.venv/bin/python tests/test_round77_fixes.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-r77-"))
FAKE_PLUGINS = SANDBOX / "plugins"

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

from backend import api, logger, plugin_manager  # noqa: E402

_ORIGINAL_PATHS["loaded_modules"] = dict(plugin_manager._loaded_modules)
_ORIGINAL_PATHS["plugins_dir"] = plugin_manager.PLUGINS_DIR
_ORIGINAL_PATHS["state_file"] = plugin_manager.STATE_FILE
_ORIGINAL_PATHS["state_cache"] = plugin_manager._state_cache
_ORIGINAL_PATHS["state_mtime"] = plugin_manager._state_mtime
_ORIGINAL_PATHS["plugin_source_cache"] = dict(plugin_manager._plugin_source_cache)
_ORIGINAL_PATHS["log_dir"] = logger.LOG_DIR
_ORIGINAL_PATHS["log_file"] = logger.LOG_FILE

PASSWORD = "TestPass!123"
AMAP_SECRET = "fake-r77-amap-secret-0123456789"


def _prepare():
    """重建只含 map_amap 的临时插件副本并同步到沙箱库。"""
    _activate_sandbox()
    plugin_manager.PLUGINS_DIR = FAKE_PLUGINS
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None
    logger.LOG_DIR = SANDBOX / "logs"
    logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"

    shutil.rmtree(FAKE_PLUGINS, ignore_errors=True)
    (SANDBOX / ".state.json").unlink(missing_ok=True)
    (FAKE_PLUGINS / "map").mkdir(parents=True)
    shutil.copy2(
        ROOT / "plugins" / "map" / "category.json",
        FAKE_PLUGINS / "map" / "category.json",
    )
    shutil.copytree(
        ROOT / "plugins" / "map" / "amap",
        FAKE_PLUGINS / "map" / "amap",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    plugin_manager._loaded_modules.clear()
    plugin_manager._plugin_source_cache.clear()
    plugin_manager.sync_plugins()
    api._mask_cache.clear()
    api._actions_cache.clear()
    if not db.get_setting("verify_token"):
        result = api.setup_master_password(PASSWORD)
        assert result["ok"], result
    else:
        salt = bytes.fromhex(db.get_setting("salt"))
        api._set_key(api.derive_key(PASSWORD, salt))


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
        _ORIGINAL_PATHS["plugins_dir"], ROOT / "plugins")
    plugin_manager.STATE_FILE = _repo_default(
        _ORIGINAL_PATHS["state_file"], plugin_manager.PLUGINS_DIR / ".state.json")
    plugin_manager._state_cache = _ORIGINAL_PATHS["state_cache"]
    plugin_manager._state_mtime = _ORIGINAL_PATHS["state_mtime"]
    plugin_manager._plugin_source_cache.clear()
    plugin_manager._plugin_source_cache.update(
        _ORIGINAL_PATHS["plugin_source_cache"])
    logger.LOG_DIR = _repo_default(_ORIGINAL_PATHS["log_dir"], default_dir / "logs")
    logger.LOG_FILE = _repo_default(
        _ORIGINAL_PATHS["log_file"], logger.LOG_DIR / "keyrealm.log")
    plugin_manager._loaded_modules.clear()
    plugin_manager._loaded_modules.update(_ORIGINAL_PATHS["loaded_modules"])
    shutil.rmtree(SANDBOX, ignore_errors=True)


def _make_amap(token):
    result = api.create_credential(
        name=f"{token}-a",
        credential_type="map_amap",
        data={"key": AMAP_SECRET, "key_type": "web_service", "notes": ""},
        auto_verify=False,
    )
    assert "error" not in result, result
    return result


def _row(token, cred_id):
    rows = api.list_credentials(search=token)
    return next(row for row in rows if row["id"] == cred_id)


def _append_empty_actions(plugin_py: Path):
    plugin_py.write_text(
        plugin_py.read_text(encoding="utf-8")
        + "\n\ndef actions(data):\n    return []\n",
        encoding="utf-8",
    )


def test_reload_race_does_not_cache_stale_has_actions():
    """缓存已填充时，重载期间并发列表不得把旧模块的 True 缓存到新代际。"""
    _prepare()
    token = "r77-reload-race"
    cred = _make_amap(token)
    assert _row(token, cred["id"])["has_actions"] is True

    _append_empty_actions(FAKE_PLUGINS / "map" / "amap" / "plugin.py")
    entered = threading.Event()
    release = threading.Event()
    real_loader = plugin_manager.load_plugin_module
    errors = []

    def blocking_load(path, credential_type):
        entered.set()
        assert release.wait(10), "重载未在超时内放行"
        return real_loader(path, credential_type)

    def reload_worker():
        try:
            plugin_manager.sync_plugins()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    gen_before = plugin_manager.plugins_generation()
    with patch.object(plugin_manager, "load_plugin_module",
                      side_effect=blocking_load):
        worker = threading.Thread(target=reload_worker, daemon=True)
        worker.start()
        try:
            assert entered.wait(10), "未进入 load_plugin_module"
            gen_during = plugin_manager.plugins_generation()
            # 模块尚未替换时不得提前推进代际
            assert gen_during == gen_before, (gen_before, gen_during)
            assert _row(token, cred["id"])["has_actions"] is True
        finally:
            release.set()
            worker.join(10)
        assert not worker.is_alive(), "重载线程未结束"
    assert not errors, errors
    assert plugin_manager.plugins_generation() > gen_before

    assert plugin_manager.plugin_actions(
        "map_amap", {"key": AMAP_SECRET, "key_type": "web_service"}) == []
    # 不手工清 api._actions_cache：重载完成后必须自动失效
    assert _row(token, cred["id"])["has_actions"] is False


def test_reload_race_with_empty_cache_does_not_poison_new_generation():
    """缓存为空时，重载期间并发列表写下的旧结果也必须随代际推进失效。"""
    _prepare()
    token = "r77-reload-empty-cache"
    cred = _make_amap(token)
    assert _row(token, cred["id"])["has_actions"] is True
    api._actions_cache.clear()

    _append_empty_actions(FAKE_PLUGINS / "map" / "amap" / "plugin.py")
    entered = threading.Event()
    release = threading.Event()
    real_loader = plugin_manager.load_plugin_module
    errors = []

    def blocking_load(path, credential_type):
        entered.set()
        assert release.wait(10), "重载未在超时内放行"
        return real_loader(path, credential_type)

    def reload_worker():
        try:
            plugin_manager.sync_plugins()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    gen_before = plugin_manager.plugins_generation()
    with patch.object(plugin_manager, "load_plugin_module",
                      side_effect=blocking_load):
        worker = threading.Thread(target=reload_worker, daemon=True)
        worker.start()
        try:
            assert entered.wait(10), "未进入 load_plugin_module"
            assert plugin_manager.plugins_generation() == gen_before
            assert _row(token, cred["id"])["has_actions"] is True
        finally:
            release.set()
            worker.join(10)
        assert not worker.is_alive(), "重载线程未结束"
    assert not errors, errors
    assert plugin_manager.plugins_generation() > gen_before
    assert _row(token, cred["id"])["has_actions"] is False


def test_plugin_removal_race_does_not_cache_stale_has_actions():
    """插件删除 / 卸载时，并发列表不得把旧模块的 True 缓存到新代际。"""
    _prepare()
    token = "r77-remove-race"
    cred = _make_amap(token)
    assert _row(token, cred["id"])["has_actions"] is True

    entered = threading.Event()
    release = threading.Event()
    block_once = [True]
    original_modules = plugin_manager._loaded_modules

    class BlockingPopDict(dict):
        def pop(self, key, default=None):
            if key == "map_amap" and block_once[0]:
                block_once[0] = False
                entered.set()
                assert release.wait(10), "卸载未在超时内放行"
            return super().pop(key, default)

    plugin_manager._loaded_modules = BlockingPopDict(original_modules)
    shutil.rmtree(FAKE_PLUGINS / "map" / "amap")
    gen_before = plugin_manager.plugins_generation()
    worker = threading.Thread(target=plugin_manager.sync_plugins, daemon=True)
    try:
        worker.start()
        try:
            assert entered.wait(10), "未进入模块卸载"
            gen_during = plugin_manager.plugins_generation()
            # 模块尚未移除时不得提前推进代际
            assert gen_during == gen_before, (gen_before, gen_during)
            assert _row(token, cred["id"])["has_actions"] is True
        finally:
            release.set()
            worker.join(10)
        assert not worker.is_alive(), "卸载线程未结束"
    finally:
        plugin_manager._loaded_modules = original_modules
        original_modules.clear()

    assert plugin_manager.plugins_generation() > gen_before
    assert db.get_plugin_by_type("map_amap") is None
    assert "map_amap" not in plugin_manager._loaded_modules
    # 不手工清 api._actions_cache：删除 / 卸载完成后必须自动失效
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
