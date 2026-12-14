"""Round 49 回归：字段后来才标 sensitive 时，清理存量 data_plain 明文（独立沙箱）。

覆盖：
- 旧格式 GoDaddy 凭据（data_plain 含 api_key + notes + 保留键）→ 解锁升级后
  data_plain 只剩非敏感字段与保留键，密文数据完整；
- 重复运行 idempotent（upgraded=0、scrubbed=0）；
- 非敏感字段 / 保留键 ``_proxy_mode`` / ``_proxy_id`` / ``_tls_version`` 不被误删；
- 插件缺失的凭据跳过（不猜 schema）；
- **禁用**插件仍按 DB 中最新 schema 清理（sync_plugins 对禁用插件也写 schema）；
- backend 列表层不再从 data_plain 返回 api_key 明文。

运行：.venv/bin/python tests/test_sensitive_plain_migration.py
（亦兼容 .venv/bin/python -m pytest tests/test_sensitive_plain_migration.py -q）
"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-sensitive-plain-"))

from backend import paths as _paths  # noqa: E402

_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

from backend import database as db  # noqa: E402

_ORIGINAL_PATHS["data_dir"] = db.DATA_DIR
_ORIGINAL_PATHS["db_path"] = db.DB_PATH


def _activate_sandbox(reset=False):
    """把 db 全局路径指回本模块沙箱并重建连接（避免复用其它模块 / 仓库真实库）。"""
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

from backend import api  # noqa: E402
from backend.crypto import decrypt_dict, encrypt_dict  # noqa: E402

GODADDY_FIELDS = [
    {"key": "api_key", "label": "API Key", "type": "text", "required": True, "sensitive": True},
    {"key": "api_secret", "label": "API Secret", "type": "password", "required": True,
     "sensitive": True},
    {"key": "notes", "label": "备注", "type": "textarea", "required": False},
]


def setup_module():
    _activate_sandbox(reset=True)
    assert api.setup_master_password("TestPass!123")["ok"] is True
    db.upsert_plugin(
        name="GoDaddy", version="1.0.3", credential_type="dns_godaddy",
        fields_schema=GODADDY_FIELDS,
        plugin_path="plugins/dns/godaddy/plugin.py",
        enabled=True,
    )


def teardown_module():
    api._set_key(None)
    api._data_upgrades_done = False
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = None
    db.DATA_DIR = default_dir
    db.DB_PATH = default_dir / "credentials.db"
    assert _paths._data_dir_override is None, _paths._data_dir_override
    assert db.DATA_DIR == default_dir, db.DATA_DIR
    shutil.rmtree(SANDBOX, ignore_errors=True)


def _reset_upgrade_once():
    """本进程的升级只跑一次；测试里每次手动复位以单独验证一个场景。"""
    api._data_upgrades_done = False


def _make_legacy(name, full, plain, credential_type="dns_godaddy"):
    key = api._get_key()
    assert key is not None
    return db.create_credential(
        name=name,
        credential_type=credential_type,
        data_encrypted=encrypt_dict(key, full),
        data_plain=plain,
    )


def test_01_sensitive_key_removed_from_data_plain():
    full = {
        "api_key": "godaddy-key-123456",
        "api_secret": "godaddy-secret-123456",
        "notes": "keep-me",
        "_proxy_mode": "direct",
        "_proxy_id": "p1",
        "_tls_version": "1.2",
    }
    plain = {
        "api_key": "godaddy-key-123456",
        "notes": "keep-me",
        "_proxy_mode": "direct",
        "_proxy_id": "p1",
        "_tls_version": "1.2",
    }
    before = _make_legacy("legacy-godaddy", full, dict(plain))

    _reset_upgrade_once()
    res = api.run_data_upgrades()
    assert res["ok"] is True, res
    assert res.get("scrubbed", 0) >= 1, res

    after = db.get_credential(before["id"])
    assert after["data_plain"] == {
        "notes": "keep-me",
        "_proxy_mode": "direct",
        "_proxy_id": "p1",
        "_tls_version": "1.2",
    }, after["data_plain"]
    # 密文数据完整：验证 / 编辑仍能取到 api_key / api_secret。
    assert decrypt_dict(api._get_key(), after["data_encrypted"]) == full


def test_02_rerun_is_idempotent():
    _reset_upgrade_once()
    res = api.run_data_upgrades()
    assert res["ok"] is True, res
    assert res["upgraded"] == 0, res
    assert res["scrubbed"] == 0, res


def test_03_missing_plugin_entry_is_skipped():
    full = {"api_key": "unknown-key-123456", "notes": "keep"}
    plain = {"api_key": "unknown-key-123456", "notes": "keep"}
    before = _make_legacy(
        "unknown-plugin", full, dict(plain), credential_type="dns_not_installed")

    _reset_upgrade_once()
    api.run_data_upgrades()

    after = db.get_credential(before["id"])
    # 没有可信 schema 时不猜字段，原样保留。
    assert after["data_plain"] == plain, after["data_plain"]


def test_03b_disabled_plugin_is_still_scrubbed():
    """禁用只卸载模块，sync_plugins 仍写入最新 schema → 存量明文照样清理。

    缺陷复现：旧实现看到 ``enabled=0`` 就跳过，api_key 继续留在 data_plain，
    list / MCP 直接回显明文。
    """
    db.upsert_plugin(
        name="GoDaddy (disabled)", version="1.0.4",
        credential_type="dns_godaddy_disabled",
        fields_schema=GODADDY_FIELDS,
        plugin_path="plugins/dns/godaddy/plugin.py",
        enabled=False,
    )
    full = {"api_key": "disabled-key-123456", "api_secret": "disabled-secret-123456",
            "notes": "keep-disabled"}
    plain = {"api_key": "disabled-key-123456", "notes": "keep-disabled",
             "_proxy_mode": "direct", "_tls_version": "1.2"}
    before = _make_legacy(
        "disabled-plugin", full, dict(plain), credential_type="dns_godaddy_disabled")

    _reset_upgrade_once()
    res = api.run_data_upgrades()
    assert res["ok"] is True, res
    assert res.get("scrubbed", 0) >= 1, res

    after = db.get_credential(before["id"])
    assert after["data_plain"] == {
        "notes": "keep-disabled",
        "_proxy_mode": "direct",
        "_tls_version": "1.2",
    }, after["data_plain"]
    # 密文完整：api_key / api_secret 仍可取回。
    assert decrypt_dict(api._get_key(), after["data_encrypted"]) == full

    # 列表层（含 MCP 走的 db.list_credentials）不再含 api_key 明文。
    rows = api.list_credentials(credential_type="dns_godaddy_disabled")
    assert rows, rows
    assert [r for r in rows if "api_key" in (r.get("data_plain") or {})] == [], rows
    raw = db.list_credentials(credential_type="dns_godaddy_disabled",
                              include_encrypted=False)
    assert [r for r in raw if "api_key" in (r.get("data_plain") or {})] == [], raw


def test_04_backend_list_does_not_return_api_key():
    _reset_upgrade_once()
    api.run_data_upgrades()
    rows = api.list_credentials(credential_type="dns_godaddy")
    assert rows, rows
    leaked = [r for r in rows if "api_key" in (r.get("data_plain") or {})]
    assert leaked == [], leaked
    # MCP 列表走 db.list_credentials(include_encrypted=False)，同样只读 data_plain。
    raw = db.list_credentials(credential_type="dns_godaddy", include_encrypted=False)
    assert [r for r in raw if "api_key" in (r.get("data_plain") or {})] == [], raw


def test_05_enabled_plugin_with_no_sensitive_hit_is_not_rewritten():
    # data_plain 本就没有敏感字段时不应触发写库（updated_at 不变）。
    full = {"api_key": "k2-123456", "api_secret": "s2-123456", "notes": "n2"}
    before = _make_legacy("already-clean", full, {"notes": "n2"})
    updated_before = db.get_credential(before["id"])["updated_at"]

    _reset_upgrade_once()
    res = api.run_data_upgrades()
    assert res["scrubbed"] == 0, res
    assert db.get_credential(before["id"])["updated_at"] == updated_before


def test_06_unlock_upgrade_log_has_no_none():
    """Round 53：解锁时的数据升级日志不再出现 ``None``。

    复现：旧实现固定打「凭据数据升级完成：N 条（vNone → vNone）」——``run_data_upgrades``
    根本不返回 from/to。这里触发一次真实升级，捕获日志断言文案干净。
    """
    import logging

    key = api._get_key()
    assert key is not None
    full = {"allow_legacy_tls": True, "notes": "legacy-mail"}
    before = db.create_credential(
        name="legacy-mail",
        credential_type="mail_smtp",
        data_encrypted=encrypt_dict(key, full),
        data_plain={"notes": "legacy-mail", "allow_legacy_tls": True},
    )

    messages: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    log = logging.getLogger("backend.api")
    old_level = log.level
    handler = _Capture()
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    _reset_upgrade_once()
    try:
        api._after_unlock(auto_check=False)
    finally:
        log.removeHandler(handler)
        log.setLevel(old_level)

    upgrades = [m for m in messages if "凭据数据升级完成" in m]
    assert upgrades, messages
    assert all("None" not in m for m in upgrades), upgrades
    assert "1 条" in upgrades[-1], upgrades
    after = db.get_credential(before["id"])
    assert "allow_legacy_tls" not in decrypt_dict(key, after["data_encrypted"])


def main():
    setup_module()
    try:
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
        if failed == 0:
            print("ALL PASSED")
        return 0 if failed == 0 else 1
    finally:
        teardown_module()


if __name__ == "__main__":
    sys.exit(main())
