"""更新构建失败日志：限量读取末尾，读取失败不掩盖退出码。"""
import builtins
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import updater  # noqa: E402


def test_log_tail_reads_limited_tail_only(tmp_path):
    target = tmp_path / "big.log"
    target.write_bytes(b"OLD-HEAD" + b"A" * 10000 + b"BUILD-TAIL")
    reads = []
    real_open = builtins.open

    class TrackingFile:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._fh.close()
            return False

        def seek(self, *args):
            return self._fh.seek(*args)

        def tell(self):
            return self._fh.tell()

        def read(self, size=-1):
            reads.append(size)
            return self._fh.read(size)

    def fake_open(path, mode="r", *args, **kwargs):
        fh = real_open(path, mode, *args, **kwargs)
        if str(path) == str(target) and "b" in mode:
            return TrackingFile(fh)
        return fh

    with patch.object(builtins, "open", fake_open):
        tail = updater._log_tail(target)
    assert reads == [4096]
    assert "BUILD-TAIL" in tail
    assert len(tail) <= 800
    assert "OLD-HEAD" not in tail


def test_log_tail_unreadable_returns_empty(tmp_path):
    assert updater._log_tail(tmp_path) == ""


def test_run_build_failure_keeps_returncode_with_large_log(tmp_path, monkeypatch):
    build = tmp_path / "scripts" / "build.py"
    build.parent.mkdir(parents=True)
    build.write_text("", encoding="utf-8")

    class FakeProc:
        def __init__(self, *args, **kwargs):
            self.path = kwargs["stdout"].name

        def wait(self):
            with open(self.path, "ab") as fh:
                fh.write(b"x" * 20000 + b"BUILD-FAIL-TAIL")
            return 7

    monkeypatch.setattr(updater.subprocess, "Popen", FakeProc)
    result = updater.run_build(root=tmp_path)
    assert result["ok"] is False
    assert result["returncode"] == 7
    assert "构建失败（退出码 7）" in result["message"]
    assert "BUILD-FAIL-TAIL" in result["message"]
    assert len(result["message"]) < 1000


def test_run_build_failure_keeps_returncode_when_log_lookup_fails(tmp_path, monkeypatch):
    build = tmp_path / "scripts" / "build.py"
    build.parent.mkdir(parents=True)
    build.write_text("", encoding="utf-8")

    class FakeProc:
        def __init__(self, *args, **kwargs):
            pass

        def wait(self):
            return 9

    monkeypatch.setattr(updater.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(updater, "_log_tail", lambda *a, **k: (_ for _ in ()).throw(OSError("read fail")))
    result = updater.run_build(root=tmp_path)
    assert result["ok"] is False
    assert result["returncode"] == 9
    assert result["message"] == "构建失败（退出码 9）"
