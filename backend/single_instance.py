"""单实例闸门：同一台机器只允许跑一套 Keyrealm。

第二套进程**不创建界面**，而是把已在运行的那套窗口拉到前台，然后自己退出——
用户感知上就是「双击 exe 就出来了」，而不是莫名其妙多出一个托盘图标。

实现分平台：

- **Windows**：命名互斥体（``CreateMutexW``）。互斥体由内核在进程退出时自动释放，
  不会像锁文件那样在崩溃/被强杀后留下陈旧状态——这正是选它而不是 pid 文件的理由。
- **其它平台**：``data/.instance.lock`` 上 ``fcntl.flock``（同样随进程退出释放）。

第二套进程的「把已有窗口拉到前台」也分平台：Windows 用 ``SetForegroundWindow``；macOS
的窗口属于**无 .app bundle 的普通进程**，``NSRunningApplication`` 这类按进程激活对它会
静默失效，因此改由第一实例监听一条本机分布式通知，第二实例发通知，第一实例在自己
的 GUI 主线程里把窗口显示出来（见 :func:`install_focus_listener`）。

拿不到锁/句柄时一律**放行**（宁可多开一个实例，也不能让应用起不来）。
"""
from __future__ import annotations

import errno
import os
import sys
from typing import Callable, Optional

from .paths import app_dir

# 不加 "Global\" 前缀：那是内核对象命名空间，创建需要额外权限；
# 不带前缀落在当前会话命名空间，正好对应「用户双击 exe」的语义。
MUTEX_NAME = "Keyrealm_SingleInstance"
# pywebview 窗口标题（main.py 里 create_window(title=...) 用的就是这个字面量）
WINDOW_TITLE = "Keyrealm"
# macOS：第二实例 → 第一实例的唤醒通道。用分布式通知而不是按 PID 激活，理由见文件头。
MACOS_FOCUS_NOTIFICATION = "com.keyrealm.app.focus"

ERROR_ALREADY_EXISTS = 183

_mutex_handle: Optional[int] = None   # Windows：进程存活期间必须一直持有
_lock_file = None                     # 非 Windows：文件对象不能关，关了 flock 就释放
_focus_observer = None                # macOS：必须持有 observer，否则通知收不到


def _acquire_windows() -> bool:
    import ctypes
    from ctypes import wintypes

    global _mutex_handle
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]

    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return True  # 创建失败不拦
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False
    _mutex_handle = handle
    return True


def _acquire_posix() -> bool:
    import fcntl

    global _lock_file
    # 单实例锁按**程序目录**而不是数据目录：同一份程序同时只应有一个实例；
    # 否则用 --data-dir 指定另一个目录就能绕过单实例闸门（更新时尤其危险）。
    lock_dir = app_dir() / "data"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return True  # 目录不可写（只读安装位置等）：按「拿不到锁」放行，不能拦启动
    try:
        # "a+" 不清空已有内容：万一另一个实例正持有这把锁，先把它记录的 pid 留着。
        handle = open(lock_dir / ".instance.lock", "a+", encoding="utf-8")
    except OSError:
        return True  # 同上：锁文件建不出来不是「已有实例」
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        # 只有「锁被占用」才算已有实例；权限 / 文件系统不支持等其它错误一律放行。
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return False
        return True
    except Exception:
        handle.close()
        return True
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
    except OSError:
        # 写 pid 只是诊断信息；写不进去不影响这把锁本身。
        pass
    _lock_file = handle
    return True


def acquire() -> bool:
    """尝试成为唯一实例。True = 可以继续启动；False = 已有实例在跑。"""
    if sys.platform == "win32":
        return _acquire_windows()
    return _acquire_posix()


def install_focus_listener(callback: Callable[[], None]) -> bool:
    """macOS：让**第一实例**监听第二实例发来的「显示窗口」通知。

    必须在 GUI 主循环启动前、窗口创建后调用；回调由 ``NSOperationQueue.mainQueue``
    派发到主线程，所以可以安全地操作 pywebview / AppKit 窗口。

    返回是否挂上；其它平台或拿不到 AppKit 时返回 ``False``（不影响启动）。
    """
    global _focus_observer
    if sys.platform != "darwin" or _focus_observer is not None:
        return False
    try:
        import AppKit
    except Exception:  # noqa: BLE001 - 没有 pyobjc 时静默降级
        return False
    try:
        center = AppKit.NSDistributedNotificationCenter.defaultCenter()

        def _on_focus(_notification) -> None:
            try:
                callback()
            except Exception:  # noqa: BLE001 - 唤醒失败不能影响主循环
                pass

        _focus_observer = center.addObserverForName_object_queue_usingBlock_(
            MACOS_FOCUS_NOTIFICATION, None, AppKit.NSOperationQueue.mainQueue(), _on_focus
        )
        return True
    except Exception:  # noqa: BLE001
        _focus_observer = None
        return False


def focus_existing() -> bool:
    """把已运行实例的主窗口拉到前台（Windows / macOS 有效，失败返回 False）。

    Windows 的 ``SetForegroundWindow`` 有前台进程限制，可能被系统拒绝；此时至少已
    ``ShowWindow`` 取消最小化，用户能在任务栏看到它。

    macOS 不走按 PID 激活：本程序是**没有 .app bundle 的普通可执行文件**，系统不为它
    注册可激活的应用身份，``NSRunningApplication.activateWithOptions_`` 会返回成功却
    什么也不做（实测）。改为向第一实例的分布式通知监听器发一条通知，由它自己显示窗口。
    """
    if sys.platform == "darwin":
        try:
            import AppKit
            AppKit.NSDistributedNotificationCenter.defaultCenter().postNotificationName_object_(
                MACOS_FOCUS_NOTIFICATION, None
            )
            return True
        except Exception:  # noqa: BLE001
            return False
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.restype = wintypes.HWND
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        hwnd = user32.FindWindowW(None, WINDOW_TITLE)
        if not hwnd:
            return False
        # SW_RESTORE 会取消最大化（窗口缩回普通尺寸）；只在确实最小化时用它，
        # 否则用 SW_SHOW 保持原有窗口状态（最大化 / 全屏不被改变）。
        SW_SHOW = 5
        SW_RESTORE = 9
        user32.ShowWindow(hwnd, SW_RESTORE if user32.IsIconic(hwnd) else SW_SHOW)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def release() -> None:
    """主动释放已持有的单实例锁（**仅供更新器**在重启应用前调用）。

    正常进程存活期间靠内核/文件锁自动释放，不需要手动调；但更新器会先 `acquire()` 占住锁
    （保证更新期间没人能启动应用），到重启新应用之前必须**先释放**，否则新应用会把自己当成
    「第二实例」而退出。
    """
    global _mutex_handle, _lock_file
    if sys.platform == "win32":
        if _mutex_handle:
            try:
                import ctypes

                ctypes.WinDLL("kernel32").CloseHandle(_mutex_handle)
            except Exception:  # noqa: BLE001 - 释放失败也不该打断更新
                pass
            _mutex_handle = None
        return
    if _lock_file is not None:
        try:
            import fcntl

            fcntl.flock(_lock_file, fcntl.LOCK_UN)
        except Exception:  # noqa: BLE001
            pass
        try:
            _lock_file.close()
        except Exception:  # noqa: BLE001
            pass
        _lock_file = None
