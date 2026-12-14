"""CLI ``action`` 人类可读输出对结构化 columns 的渲染契约。

插件（S3 / 匿名桶 / APNs 等）的 ``list`` 操作返回的 ``columns`` 是对象数组
``[{"key": ..., "label": ...}]``，而纯字符串 columns 的既有插件仍沿用行字典键名。
这里直接调用 ``cli.cmd_action`` 并打桩 API 层，覆盖两种形态与 ``--json`` 不变式。

运行：python -m pytest tests/test_cli_action_columns.py -q
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import cli  # noqa: E402

_STRUCTURED = {
    "ok": True,
    "rows": [
        {"name": "bucket-a", "creationDate": "2026-01-01", "region": "cn-beijing"},
        {"name": "bucket-b", "creationDate": "2026-02-02", "region": "us-east-1"},
    ],
    "columns": [
        {"key": "name", "label": "桶名", "mono": True},
        {"key": "creationDate", "label": "创建时间"},
        {"key": "region", "label": "区域"},
    ],
    "total": 2,
}

_PLAIN = {
    "ok": True,
    "rows": [{"item": "曲线", "value": "P-256"}],
    "columns": ["item", "value"],
    "total": 1,
}


def _patch(monkeypatch, result):
    monkeypatch.setattr(cli, "_unlock", lambda args: None)
    monkeypatch.setattr(cli, "_resolve_credential", lambda value: {"id": 1})
    monkeypatch.setattr(cli.api, "list_credential_actions", lambda credential_id: [])
    monkeypatch.setattr(
        cli.api, "run_credential_action", lambda credential_id, action, params: result)


def _args(*, as_json=False):
    return argparse.Namespace(
        credential="1", action="list_objects", param=[], json=as_json)


def test_structured_columns_render_human_table(monkeypatch, capsys):
    _patch(monkeypatch, _STRUCTURED)
    rc = cli.cmd_action(_args())
    out = capsys.readouterr().out
    assert rc == 0
    # 表头用 label，而不是 dict 的 str()
    assert "桶名" in out and "创建时间" in out and "区域" in out
    assert "{'key'" not in out and "TypeError" not in out
    # 行按 key 取值
    assert "bucket-a" in out and "cn-beijing" in out
    assert "bucket-b" in out and "us-east-1" in out


def test_structured_columns_json_output_unchanged(monkeypatch, capsys):
    _patch(monkeypatch, _STRUCTURED)
    rc = cli.cmd_action(_args(as_json=True))
    out = capsys.readouterr().out
    assert rc == 0
    assert json.loads(out) == _STRUCTURED


def test_plain_string_columns_still_work(monkeypatch, capsys):
    _patch(monkeypatch, _PLAIN)
    rc = cli.cmd_action(_args())
    out = capsys.readouterr().out
    assert rc == 0
    assert "item" in out and "value" in out
    assert "曲线" in out and "P-256" in out


def test_columns_missing_falls_back_to_row_keys(monkeypatch, capsys):
    result = {"ok": True, "rows": [{"alpha": "1", "beta": "2"}]}
    _patch(monkeypatch, result)
    rc = cli.cmd_action(_args())
    out = capsys.readouterr().out
    assert rc == 0
    assert "alpha" in out and "beta" in out
    assert "1" in out and "2" in out
