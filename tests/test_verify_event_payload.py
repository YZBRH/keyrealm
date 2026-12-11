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

from backend import database as db  # noqa: E402

db.DATA_DIR = SANDBOX
db.DB_PATH = SANDBOX / "credentials.db"
db.init_db()

from backend import api, crypto, plugin_manager, scheduler  # noqa: E402
from backend.plugin_base import VerifyResult  # noqa: E402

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
