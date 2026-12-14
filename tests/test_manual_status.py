"""手动设置凭据状态：API 契约、事件、失败分支（独立沙箱）。"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-manual-status-"))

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


_activate_sandbox()

from backend import api, plugin_manager  # noqa: E402


def _prepare_data():
    plugin_manager.sync_plugins()
    assert api.setup_master_password("TestPass!123")["ok"] is True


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


# 直接运行（python tests/test_manual_status.py）时 main() 不调 setup_module，
# 导入期先准备好沙箱数据；pytest 下 setup_module 会 reset 后重新准备。
_prepare_data()


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接（并清掉可能被其它模块用过的库）。
    _activate_sandbox(reset=True)
    _prepare_data()


def teardown_module():
    api.lock_vault()
    _restore_repo_defaults()
    shutil.rmtree(SANDBOX, ignore_errors=True)


def _cred():
    return api.create_credential(
        "manual-status", "api_fofa", {"api_key": "fofa-test-key"}, auto_verify=False,
    )


def test_set_status_writes_manual_detail():
    cred = _cred()
    events = []
    old_push = api.push_event
    api.push_event = lambda name, detail=None: events.append((name, detail))
    try:
        result = api.set_credential_status(cred["id"], "invalid", "已人工确认失效")
    finally:
        api.push_event = old_push

    assert result["ok"] is True
    row = result["credential"]
    assert row["status"] == "invalid"
    detail = row["status_detail"]
    assert detail["manual"] is True
    assert detail["message"] == "已人工确认失效"
    assert detail["manual_at"]
    assert "fofa-test-key" not in str(detail)
    assert any(name == "vault:credential_updated" for name, _ in events)
    # 事件载荷不含前端从不读取的密文列（数据库读取/返回值不变）
    assert "data_encrypted" not in dict(events)["vault:credential_updated"]
    assert db.get_credential(cred["id"])["status"] == "invalid"


def test_default_message_and_unknown_status():
    cred = _cred()
    assert api.set_credential_status(cred["id"], "unknown")["credential"]["status_detail"][
        "message"] == "手动标记为未验证"
    assert api.set_credential_status(cred["id"], "bogus")["ok"] is False
    assert api.set_credential_status(999999, "valid")["ok"] is False


def test_status_does_not_touch_verification_timestamps():
    cred = _cred()
    before = db.get_credential(cred["id"])
    api.set_credential_status(cred["id"], "valid", "人工放行")
    after = db.get_credential(cred["id"])
    assert after["last_verified_at"] == before["last_verified_at"]
    assert after["last_valid_at"] == before["last_valid_at"]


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
