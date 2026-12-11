"""启动器路径落盘：改名后更新 / 自启仍能找到入口。

运行：.venv/bin/python tests/test_launcher_hint.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import launcher  # noqa: E402
from backend import autostart, paths, updater  # noqa: E402


def _fixture(base: Path) -> tuple[Path, Path, Path]:
    root = base / "app"
    (root / "runtime").mkdir(parents=True)
    (root / "runtime" / "Keyrealm").write_text("runtime", encoding="utf-8")
    launcher_path = root / "MyKeyrealm"
    launcher_path.write_text("#!/bin/sh\n", encoding="utf-8")
    data = root / "data"
    data.mkdir()
    return root, launcher_path, data


def test_hint_written_and_used_by_update_and_autostart():
    old_app_dir = paths.app_dir
    old_override = paths._data_dir_override
    old_self = launcher._self_launcher_path
    old_frozen = autostart.is_frozen
    old_env = os.environ.pop("KEYREALM_LAUNCHER", None)
    try:
        with tempfile.TemporaryDirectory(prefix="kr-hint-") as tmp:
            root, launcher_path, data = _fixture(Path(tmp))
            paths.app_dir = lambda: root
            paths._data_dir_override = data
            launcher._self_launcher_path = lambda _root: launcher_path

            launcher._remember_launcher(root, [])
            hint = (data / ".launcher-path").read_text(encoding="utf-8").strip()
            assert hint == str(launcher_path)
            assert not (data / ".launcher-path.tmp").exists()

            assert updater._launcher_path(root) == launcher_path
            autostart.is_frozen = lambda: True
            assert autostart.launch_argv() == [str(launcher_path), "--autostart"]
    finally:
        paths.app_dir = old_app_dir
        paths._data_dir_override = old_override
        launcher._self_launcher_path = old_self
        autostart.is_frozen = old_frozen
        if old_env is not None:
            os.environ["KEYREALM_LAUNCHER"] = old_env


def test_hint_honours_data_dir_argument_and_rejects_foreign_paths():
    old_app_dir = paths.app_dir
    old_override = paths._data_dir_override
    old_self = launcher._self_launcher_path
    try:
        with tempfile.TemporaryDirectory(prefix="kr-hint-") as tmp:
            base = Path(tmp)
            root, launcher_path, _data = _fixture(base)
            other = base / "custom-data"
            paths.app_dir = lambda: root
            paths._data_dir_override = None
            launcher._self_launcher_path = lambda _root: launcher_path

            launcher._remember_launcher(root, ["--data-dir", str(other)])
            assert (other / ".launcher-path").read_text(encoding="utf-8").strip() == str(launcher_path)

            # 指向入口目录之外（或已不存在）的提示一律不采信
            (other / ".launcher-path").write_text(str(base / "outside"), encoding="utf-8")
            paths._data_dir_override = other
            assert paths.read_launcher_hint() is None
            (other / ".launcher-path").write_text(str(launcher_path), encoding="utf-8")
            assert paths.read_launcher_hint() == launcher_path
            launcher_path.unlink()
            assert paths.read_launcher_hint() is None
    finally:
        paths.app_dir = old_app_dir
        paths._data_dir_override = old_override
        launcher._self_launcher_path = old_self


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {type(exc).__name__}: {exc}")
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
