"""验证事件载荷：推送的 credential 不含 data_encrypted（前端从不读取该列）。

覆盖两个 push 点：
  · scheduler._verify_single_credential（验证完成后推送更新后的整行）
  · api.set_credential_status（手动改状态）

用 mock 事件 sink 捕获实际推送的 payload；数据库里仍保留密文（读取/存储不变）。

运行：.venv/bin/python tests/test_verify_event_payload.py
"""
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-evt-"))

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

from backend import api, crypto, plugin_manager, scheduler  # noqa: E402
from backend.plugin_base import VerifyResult  # noqa: E402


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


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接（并清掉可能被其它模块用过的库）。
    _activate_sandbox(reset=True)

CT = "evt_fake"
KEY = crypto.derive_key("TestPass!123", b"0123456789abcdef")
FIELDS = [{"key": "api_key", "type": "password", "sensitive": True}]


def _fake_verify(data):
    return VerifyResult(status="valid", message="凭证有效", account_info={"balance": "100"})


def _make_cred():
    db.upsert_plugin(name="Evt Fake", version="1.0.0", credential_type=CT,
                     fields_schema=FIELDS, plugin_path="evt_fake", category="evt",
                     category_name="Evt", enabled=True)
    db.commit()
    plugin_manager._loaded_modules[CT] = SimpleNamespace(
        verify=_fake_verify, quota_probe=None, USES_PROXY=True)
    return db.create_credential(
        "evt-1", CT, crypto.encrypt_dict(KEY, {"api_key": "sk-evt-secret"}), {})["id"]


def teardown_module():
    scheduler.set_callbacks(None, None)
    _restore_repo_defaults()
    shutil.rmtree(SANDBOX, ignore_errors=True)


def test_scheduler_event_payload_omits_encrypted_blob():
    events = []
    scheduler.set_callbacks(lambda name, detail: events.append((name, detail)), lambda: KEY)
    cid = _make_cred()

    detail = scheduler._verify_single_credential(cid, "test")

    assert detail["status"] == "valid"
    name, payload = events[-1]
    assert name == "vault:credential_updated"
    assert "data_encrypted" not in payload
    assert payload["id"] == cid
    assert payload["status"] == "valid"
    assert payload["status_detail"]["status"] == "valid"
    # 事件仍是「完整行」：只摘掉密文，其余字段照常下发
    assert payload["name"] == "evt-1"
    assert "data_plain" in payload
    assert "updated_at" in payload
    # 数据库里的密文未被改动（读取/存储路径不变）
    assert db.get_credential(cid)["data_encrypted"]


def test_api_status_event_payload_omits_encrypted_blob():
    cid = _make_cred()
    captured = []
    old_push = api.push_event
    api.push_event = lambda name, detail=None: captured.append((name, detail))
    try:
        result = api.set_credential_status(cid, "invalid", "人工确认失效")
    finally:
        api.push_event = old_push

    assert result["ok"] is True
    # 返回给调用方的那份保持原有契约（状态已更新）
    assert result["credential"]["status"] == "invalid"
    pushed = dict(captured)["vault:credential_updated"]
    assert "data_encrypted" not in pushed
    assert pushed["id"] == cid
    assert pushed["status"] == "invalid"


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
