"""分组 updated_at：新库 / 旧库迁移 / 新建与更新语义 / 列表 / 旧备份导入兼容。

运行：.venv/bin/python tests/test_group_updated_at.py
（亦兼容 .venv/bin/python -m pytest tests/test_group_updated_at.py -q）
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-group-updated-"))

from backend import paths as _paths  # noqa: E402

_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

_paths._data_dir_override = SANDBOX

from backend import database as db  # noqa: E402
from backend.version import SCHEMA_VERSION  # noqa: E402

_ORIGINAL_PATHS["data_dir"] = db.DATA_DIR
_ORIGINAL_PATHS["db_path"] = db.DB_PATH

from backend import api  # noqa: E402

MIG_PATH = ROOT / "scripts" / "migrations" / "m_1.2.6__to_1.2.7.py"
_MIG_SPEC = importlib.util.spec_from_file_location("mig_group_updated_at_test", MIG_PATH)
mig = importlib.util.module_from_spec(_MIG_SPEC)
_MIG_SPEC.loader.exec_module(mig)


def _activate_sandbox(reset: bool = False) -> None:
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


def setup_module():
    _activate_sandbox(reset=True)


def teardown_module():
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
    shutil.rmtree(SANDBOX, ignore_errors=True)


def test_01_new_database_has_group_updated_at_and_schema_version():
    _activate_sandbox(reset=True)
    cols = {row[1] for row in db.get_conn().execute("PRAGMA table_info(groups)")}
    assert "updated_at" in cols, cols
    assert SCHEMA_VERSION == "1.2.7"
    assert db.get_setting("schema_version") == SCHEMA_VERSION


def test_02_migration_adds_column_and_backfills_created_at():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE groups (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL UNIQUE,
            description TEXT DEFAULT '',
            color       TEXT DEFAULT '#409EFF',
            sort_order  INTEGER DEFAULT 0,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO groups (name, description, created_at)
        VALUES ('旧组A', 'a', '2025-01-01T00:00:00+00:00'),
               ('旧组B', 'b', '2025-02-02T00:00:00+00:00');
    """)
    assert mig.FROM_VERSION == "1.2.6"
    assert mig.TO_VERSION == SCHEMA_VERSION

    before = mig.preview(conn)
    json.dumps(before, ensure_ascii=False)
    assert before["has_updated_at"] is False
    assert before["groups"] == 2 and before["missing_updated_at"] == 2

    mig.apply(conn)
    mig.apply(conn)  # 幂等
    conn.commit()

    rows = conn.execute(
        "SELECT name, created_at, updated_at FROM groups ORDER BY id"
    ).fetchall()
    assert [r["updated_at"] for r in rows] == [r["created_at"] for r in rows]
    assert rows[0]["created_at"] == "2025-01-01T00:00:00+00:00"
    after = mig.preview(conn)
    assert after["has_updated_at"] is True and after["missing_updated_at"] == 0


def test_03_create_group_returns_created_and_updated_at():
    _activate_sandbox(reset=True)
    t0 = "2026-01-01T00:00:00+00:00"
    with patch.object(db, "_now", return_value=t0):
        group = db.create_group("新建组", "说明", "#123456")
    assert group["created_at"] == t0
    assert group["updated_at"] == t0

    listed = api.list_groups()
    row = next(g for g in listed if g["id"] == group["id"])
    assert row["updated_at"] == t0
    assert row["credential_count"] == 0


def test_04_update_group_refreshes_updated_at_for_any_update():
    _activate_sandbox(reset=True)
    with patch.object(db, "_now", return_value="2026-01-01T00:00:00+00:00"):
        group = db.create_group("待更新组")

    with patch.object(db, "_now", return_value="2026-01-02T00:00:00+00:00"):
        updated = db.update_group(group["id"], description="修改描述")
    assert updated["created_at"] == "2026-01-01T00:00:00+00:00"
    assert updated["updated_at"] == "2026-01-02T00:00:00+00:00"

    # 只调整 sort_order 也属于分组记录更新
    with patch.object(db, "_now", return_value="2026-01-03T00:00:00+00:00"):
        reordered = db.update_group(group["id"], sort_order=5)
    assert reordered["updated_at"] == "2026-01-03T00:00:00+00:00"

    # API 路径同样返回刷新后的 updated_at
    with patch.object(db, "_now", return_value="2026-01-04T00:00:00+00:00"):
        via_api = api.update_group(group["id"], name="待更新组改名")
    assert via_api["updated_at"] == "2026-01-04T00:00:00+00:00"
    assert via_api["name"] == "待更新组改名"

    # 没有任何字段时是 no-op，不刷新时间
    assert db.update_group(group["id"]) is None


def test_05_list_groups_includes_updated_at_and_credential_count():
    _activate_sandbox(reset=True)
    group = db.create_group("统计组")
    empty = db.create_group("空组")
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO credentials (name, credential_type, group_id, data_encrypted) "
        "VALUES (?,?,?,?)",
        ("凭据1", "api_tavily", group["id"], "x"),
    )
    conn.commit()

    rows = {row["id"]: row for row in api.list_groups()}
    assert rows[group["id"]]["credential_count"] == 1
    assert rows[group["id"]]["updated_at"]
    assert rows[empty["id"]]["credential_count"] == 0
    assert rows[empty["id"]]["updated_at"]


def test_06_legacy_backup_import_without_updated_at():
    _activate_sandbox(reset=True)
    from backend import backup

    old_log_dir = backup.LOG_DIR
    backup.LOG_DIR = SANDBOX / "logs"
    try:
        doc = {
            "format": backup.FORMAT,
            "version": 3,
            "encrypted": False,
            "scope": "credentials",
            "credentials": [],
            "groups": [
                {"name": "旧备份组", "description": "旧格式", "color": "#abcdef"},
            ],
        }
        res = backup.import_backup(b"k" * 32, doc)
    finally:
        backup.LOG_DIR = old_log_dir

    assert res["ok"] is True
    assert res["created_groups"] == 1
    row = next(g for g in db.list_groups() if g["name"] == "旧备份组")
    assert row["description"] == "旧格式" and row["color"] == "#abcdef"
    assert row["created_at"] and row["updated_at"]


def test_07_groups_page_sort_controls_and_mock_timestamps():
    vue = (ROOT / "frontend" / "src" / "views" / "Groups.vue").read_text(encoding="utf-8")
    for label in ("按创建时间", "按更新时间", "按分组名称", "按凭据数"):
        assert f"label: '{label}'" in vue, label
    assert "vault.groups.sortField" in vue
    assert "vault.groups.sortDir" in vue
    assert 'label="更新时间"' in vue
    assert ':data="sortedGroups"' in vue
    assert "groupNameCollator" in vue

    mock = (ROOT / "frontend" / "src" / "api" / "mock.js").read_text(encoding="utf-8")
    assert "updated_at: daysAgo" in mock
    assert "target.updated_at = iso()" in mock


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    setup_module()
    passed = failed = 0
    try:
        for test in tests:
            try:
                test()
                print(f"  PASS  {test.__name__}")
                passed += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  FAIL  {test.__name__}: {exc}")
                failed += 1
    finally:
        teardown_module()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
