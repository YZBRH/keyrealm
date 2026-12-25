"""日志故障不能改变已完成的导入。"""
from backend import backup, database as db


def test_import_log_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_conn", None)
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "target.db")
    monkeypatch.setattr(db, "get_plugin_by_type", lambda ct: {"fields_schema": []})
    monkeypatch.setattr(backup.plugin_manager, "is_plugin_enabled", lambda ct: True)
    monkeypatch.setattr(backup.plugin_manager, "validate_field_values", lambda *a, **kw: [])

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(backup, "_write_import_logs", fail)
    db.init_db()
    try:
        doc = {"format": backup.FORMAT, "credentials": [{"credential_type": "fixture"}]}
        result = backup.import_backup(b"k" * 32, doc)
        assert result["ok"] and result["imported"] == len(db.list_credentials()) == 1
        assert result["failed_count"] == 0 and "disk full" in result["log_error"]
        assert result["log_file"] == result["failed_log_file"] == ""
    finally:
        db.get_conn().close()
