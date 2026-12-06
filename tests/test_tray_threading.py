"""macOS 托盘刷新必须回到主线程（backend/tray.py）。

pywebview 的 JS API 在工作线程里执行；解锁/锁定会从那里调 `tray.update_tray()`。
macOS 的 AppKit 要求 UI 操作在主线程，这里验证工作线程只投递、不直接改 NSStatusItem。

运行：.venv/bin/python tests/test_tray_threading.py
"""
from __future__ import annotations

import sys
import threading
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_update_tray_from_worker_is_marshaled_on_macos():
    if sys.platform != "darwin":
        return
    from backend import tray

    calls: list[str] = []
    scheduled: list = []
    fake = types.ModuleType("PyObjCTools")
    fake.AppHelper = types.SimpleNamespace(callAfter=lambda fn: scheduled.append(fn))
    old_module = sys.modules.get("PyObjCTools")
    old_update = tray._update_icon
    sys.modules["PyObjCTools"] = fake
    tray._update_icon = lambda: calls.append(threading.current_thread().name)
    try:
        worker = threading.Thread(target=tray.update_tray, name="js-api-worker")
        worker.start()
        worker.join(timeout=5)
        assert calls == [], "工作线程不能直接改托盘"
        assert len(scheduled) == 1, "工作线程必须把刷新投递到主线程"
        scheduled[0]()
        assert calls == [threading.main_thread().name], "投递后在主线程执行"
    finally:
        tray._update_icon = old_update
        if old_module is None:
            sys.modules.pop("PyObjCTools", None)
        else:
            sys.modules["PyObjCTools"] = old_module


def main() -> int:
    test_update_tray_from_worker_is_marshaled_on_macos()
    print("1 passed, 0 failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
