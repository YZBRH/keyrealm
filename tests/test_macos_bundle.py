"""macOS .app 布局：路径解析、启动器安装、更新器安装与备份成员。

运行：.venv/bin/python tests/test_macos_bundle.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import launcher  # noqa: E402
from backend import updater  # noqa: E402

NAME = "Keyrealm"


def _bundle(base: Path, tag: str) -> Path:
    """造一个 source 发行目录：Keyrealm.app + 外部启动器 + plugins。"""
    src = base / f"src-{tag}"
    bundle = src / "Keyrealm.app"
    runtime = bundle / "Contents" / "Resources" / "runtime"
    (bundle / "Contents" / "MacOS").mkdir(parents=True)
    runtime.mkdir(parents=True)
    (runtime / NAME).write_text(f"runtime-{tag}", encoding="utf-8")
    (runtime / "_internal").mkdir()
    (runtime / "_internal" / "x").write_text(tag, encoding="utf-8")
    (bundle / "Contents" / "MacOS" / NAME).write_text(
        f"#!/bin/sh\n# wrapper-{tag}\n", encoding="utf-8")
    (bundle / "Contents" / "Info.plist").write_text(f"<plist>{tag}</plist>", encoding="utf-8")
    (bundle / "Contents" / "PkgInfo").write_text("APPL????", encoding="ascii")
    (bundle / "Contents" / "Resources" / "Keyrealm.icns").write_text(f"icon-{tag}", encoding="utf-8")
    (src / NAME).write_text(f"launcher-{tag}", encoding="utf-8")
    (src / "plugins" / "demo").mkdir(parents=True)
    (src / "plugins" / "demo" / "plugin.py").write_text(tag, encoding="utf-8")
    return src


def _root_with_old_bundle(base: Path) -> Path:
    root = base / "app"
    root.mkdir()
    old = _bundle(base, "old")
    shutil.copytree(old / "Keyrealm.app", root / "Keyrealm.app")
    (root / NAME).write_text("launcher-old", encoding="utf-8")
    return root


def test_bundle_paths_resolve_runtime_and_launcher():
    with tempfile.TemporaryDirectory(prefix="kr-bundle-paths-") as tmp:
        root = _root_with_old_bundle(Path(tmp))
        assert launcher._bundle_path(root) == root / "Keyrealm.app"
        assert launcher._runtime_dir(root) == root / "Keyrealm.app/Contents/Resources/runtime"
        assert launcher._launcher_path(root) == root / "Keyrealm.app/Contents/MacOS/Keyrealm"
        assert launcher.app_exe(root) == root / "Keyrealm.app/Contents/Resources/runtime/Keyrealm"
        assert updater._runtime_dir(root) == root / "Keyrealm.app/Contents/Resources/runtime"
        assert updater._launcher_path(root) == root / NAME


def test_launcher_installs_bundle_and_keeps_rollback_copies():
    with tempfile.TemporaryDirectory(prefix="kr-bundle-install-") as tmp:
        base = Path(tmp)
        root = _root_with_old_bundle(base)
        src = _bundle(base, "new")
        launcher.install_bundle(src, root, running_exe=root / NAME)

        assert (root / "Keyrealm.app/Contents/Resources/runtime/Keyrealm").read_text(
            encoding="utf-8") == "runtime-new"
        assert "wrapper-new" in (root / "Keyrealm.app/Contents/MacOS/Keyrealm").read_text(
            encoding="utf-8")
        assert (root / NAME).read_text(encoding="utf-8") == "launcher-new"
        # 回滚副本等新应用正常启动后再由 _cleanup_old_after_start 删除
        assert (root / "Keyrealm.app/Contents/Resources/runtime.old/Keyrealm").read_text(
            encoding="utf-8") == "runtime-old"
        assert (root / "Keyrealm.app/Contents/MacOS/Keyrealm.old").is_file()
        assert (root / (NAME + ".old")).is_file()


def test_updater_installs_bundle_and_backup_contains_shell():
    with tempfile.TemporaryDirectory(prefix="kr-bundle-updater-") as tmp:
        base = Path(tmp)
        root = _root_with_old_bundle(base)
        src = _bundle(base, "new")
        result = updater.install_bundle(src, root)
        assert result.get("ok"), result
        assert (root / "Keyrealm.app/Contents/Resources/runtime/Keyrealm").read_text(
            encoding="utf-8") == "runtime-new"
        assert (root / "Keyrealm.app/Contents/Info.plist").read_text(encoding="utf-8") == \
            "<plist>new</plist>"
        assert (root / NAME).read_text(encoding="utf-8") == "launcher-new"

        backup = updater.make_backup(root=root, kind="formal")
        assert backup.get("ok"), backup
        with zipfile.ZipFile(backup["path"]) as zf:
            names = set(zf.namelist())
        assert NAME in names
        assert "Keyrealm.app/Contents/MacOS/Keyrealm" in names
        assert "Keyrealm.app/Contents/Info.plist" in names
        assert not any("runtime/Keyrealm" in n for n in names), "备份不应裹入体积巨大的 runtime"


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
