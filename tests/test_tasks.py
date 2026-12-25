"""任务历史与进度回调：每例独立存储，不读写应用数据。"""
import json

import pytest

from backend import tasks


@pytest.fixture(autouse=True)
def isolated_tasks(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "_STORE", tmp_path / "tasks.json")
    monkeypatch.setattr(tasks, "_tasks", {})
    monkeypatch.setattr(tasks, "_cancel_events", {})
    monkeypatch.setattr(tasks, "_loaded", False)
    monkeypatch.setattr(tasks, "_last_save", 0.0)
    monkeypatch.setattr(tasks, "_notifier", None)


def test_load_skips_bad_records_and_prunes(monkeypatch):
    monkeypatch.setattr(tasks, "_MAX_FINISHED", 2)
    old = dict(id="old", status="done", created_at="2020-01-01T00:00:00+00:00",
               finished_at="2020-01-02T00:00:00+00:00")
    records = [old, {"id": "a"}, None, dict(old, id="b", status=[]),
               dict(old, id="c", created_at="bad"), dict(old, id="d", finished_at=42),
               dict(old, id="e", status="unknown"),
               dict(old, id="recent", finished_at="2021-01-01T00:00:00+00:00"),
               dict(old, id="active", status="running", finished_at=None)]
    tasks._STORE.write_text(json.dumps(records), encoding="utf-8")
    assert tasks.load() == 3
    assert tasks.load() == 0
    assert {t["id"] for t in tasks.list_tasks()} == {"recent", "active"}
    assert tasks.get("active")["status"] == tasks.INTERRUPTED
    assert tasks.running_count() == 0
    assert tasks.clear_finished() == 2
    assert json.loads(tasks._STORE.read_text(encoding="utf-8")) == []


def test_invalid_progress_is_zero_per_field():
    tid = tasks.create("test", "进度")["id"]
    for value in (float("inf"), float("-inf"), float("nan"), {}, "bad"):
        tasks.progress(tid, value, 7)
        assert (tasks.get(tid)["current"], tasks.get(tid)["total"]) == (0, 7)
        tasks.progress(tid, 3, value)
        assert (tasks.get(tid)["current"], tasks.get(tid)["total"]) == (3, 0)
