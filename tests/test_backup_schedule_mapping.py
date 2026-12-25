"""整库备份在隔离数据库间恢复定时计划。"""
import pytest

from backend import backup, database as db

KEY = b"k" * 32


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_conn", None)
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "source.db")
    monkeypatch.setattr(backup, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(db, "get_plugin_by_type", lambda ct: {"fields_schema": [{"key": "label"}]})
    monkeypatch.setattr(backup.plugin_manager, "is_plugin_enabled", lambda ct: True)
    monkeypatch.setattr(backup.plugin_manager, "validate_field_values", lambda *a, **kw: [])
    monkeypatch.setattr(backup.plugin_manager, "disabled_types", lambda: [])
    monkeypatch.setattr(backup.plugin_manager, "set_disabled", lambda types: None)
    db.init_db()
    try:
        yield tmp_path
    finally:
        db.get_conn().close()


def add(label, gid=None):
    data = {"label": label}
    return db.create_credential(label, "fixture", backup.encrypt_dict(KEY, data), data, gid)["id"]


def export(vault):
    db.create_group("unused")
    gid = db.create_group("chosen")["id"]
    add("unused")
    cid = add("chosen", gid)
    db.create_schedule("group", "interval", {}, "group", gid)
    db.create_schedule("selection", "interval", {}, "credentials", credential_ids=[cid])
    db.create_schedule("type", "interval", {}, "type", "fixture")
    doc = backup.build_backup(KEY, credential_ids=[cid])
    doc["groups"] = [g for g in doc["groups"] if g["name"] == "chosen"]
    assert all(s["source_id"] for s in doc["schedules"])
    db.get_conn().close()
    db._conn = None
    db.DB_PATH = vault / "target.db"
    db.init_db()
    return doc


def test_empty_restore(vault):
    result = backup.import_backup(KEY, export(vault))
    assert result["restored"]["schedules"] == 3
    plans = {s["name"]: s for s in db.list_schedules()}
    assert plans["group"]["target_id"] == db.list_groups()[0]["id"]
    assert plans["selection"]["credential_ids"] == [db.list_credentials()[0]["id"]]
    assert plans["type"]["target_id"] == "fixture"


def test_existing_and_pending_duplicates(vault):
    doc = export(vault)
    gid = db.create_group("chosen")["id"]
    cid = add("chosen", gid)
    doc["credentials"].extend(dict(doc["credentials"][0], source_id=i,
                                   data_encrypted=backup.encrypt_dict(KEY, {"label": "new"}))
                              for i in (8, 9))
    selection = next(s for s in doc["schedules"] if s["name"] == "selection")
    selection["credential_ids"].extend([8, 9])
    result = backup.import_backup(KEY, doc)
    assert result["skipped_duplicate"] == 2
    plans = {s["name"]: s for s in db.list_schedules()}
    assert plans["group"]["target_id"] == gid
    assert plans["selection"]["credential_ids"] == [cid, cid + 1]


def test_partial_mapping_skips_whole_plan(vault):
    doc = export(vault)
    next(s for s in doc["schedules"] if s["name"] == "selection")["credential_ids"].append(99)
    doc["groups"][0].pop("source_id")
    result = backup.import_backup(KEY, doc)
    assert result["skipped_schedules"] == 2
    assert any("selection" in w and "99" in w for w in result["schedule_warnings"])
    assert [s["name"] for s in db.list_schedules()] == ["type"]
