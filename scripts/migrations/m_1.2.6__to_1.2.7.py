"""1.2.6 → 1.2.7：groups 新增 updated_at 列，并用 created_at 回填存量行。"""
from __future__ import annotations

FROM_VERSION = "1.2.6"
TO_VERSION = "1.2.7"


def _columns(conn) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(groups)")}


def _count(conn, sql: str, params=()) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0] or 0) if row else 0


def preview(conn) -> dict:
    cols = _columns(conn)
    if not cols:
        return {"note": "groups 表不存在，跳过", "has_updated_at": False,
                "groups": 0, "missing_updated_at": 0}
    has_col = "updated_at" in cols
    return {
        "note": "groups 新增 updated_at 列，存量行回填 created_at",
        "has_updated_at": has_col,
        "groups": _count(conn, "SELECT COUNT(*) FROM groups"),
        "missing_updated_at": _count(
            conn, "SELECT COUNT(*) FROM groups WHERE updated_at IS NULL OR updated_at = ''"
        ) if has_col else _count(conn, "SELECT COUNT(*) FROM groups"),
    }


def apply(conn) -> None:
    cols = _columns(conn)
    if not cols:
        return
    if "updated_at" not in cols:
        conn.execute("ALTER TABLE groups ADD COLUMN updated_at TIMESTAMP")
    conn.execute(
        "UPDATE groups SET updated_at = COALESCE(NULLIF(created_at, ''), CURRENT_TIMESTAMP) "
        "WHERE updated_at IS NULL OR updated_at = ''"
    )
