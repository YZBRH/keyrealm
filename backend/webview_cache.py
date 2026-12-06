"""更新后清理 WebView 缓存（保留界面偏好）。

pywebview 用内置 HTTP 服务托管前端，WebView2 / WebEngine 会缓存 ``index.html``。
测试版更新替换了 runtime 里的前端资源，但旧页面仍可能从缓存加载，表现为
「版本号已是新 commit，界面却没有新功能」。

这里在**构建版本变化时**只删除浏览器缓存目录（Cache / Code Cache / GPUCache 等），
不动 Local Storage / IndexedDB / Cookies，因此主题、列顺序等偏好保留。

macOS 例外：pywebview 的 Cocoa 后端**忽略 ``storage_path``**，WKWebView 永远使用系统
默认数据仓库（``~/Library/WebKit/<进程名>``），磁盘缓存不在 ``data/webview`` 下。因此
macOS 还要通过 WebKit 自己删 ``DiskCache`` / ``MemoryCache``（仍不碰 localStorage）。
"""
from __future__ import annotations

import hashlib
import shutil
import sys
import time
from pathlib import Path
from typing import Optional

from . import database as db
from . import logger
from . import version
from .paths import resource_dir

_log = logger.get_logger(__name__)

MARKER = ".last-build"
# 各内核的磁盘缓存目录名；不包含 Local Storage / IndexedDB / Cookies / Network。
_CACHE_DIRS = {
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnCache",
    "GrShaderCache",
    "ShaderCache",
}


def _marker_path(webview_dir: Path) -> Path:
    return Path(webview_dir) / MARKER


def _frontend_fingerprint() -> str:
    """前端构建指纹：index.html 里带资源哈希，同一 commit 重新构建前端也能识别。"""
    index = Path(resource_dir()) / "frontend" / "dist" / "index.html"
    try:
        return hashlib.sha256(index.read_bytes()).hexdigest()[:16]
    except OSError:
        return "no-frontend"


def _stamp() -> str:
    return f"{version.APP_VERSION}|{version.build_id()}|{_frontend_fingerprint()}"


# macOS WebKit 的「可再生的缓存」类型。故意不包含 LocalStorage / Cookies /
# IndexedDB / SessionStorage / WebSQL——它们对应界面偏好与数据，必须保留。
_COCOA_CACHE_TYPES = (
    "WKWebsiteDataTypeDiskCache",
    "WKWebsiteDataTypeMemoryCache",
    "WKWebsiteDataTypeOfflineWebApplicationCache",
)


def _clear_cocoa_caches() -> int:
    """删除 WKWebView 默认数据仓库里的缓存。

    返回删掉的类型数（0 = 无可清；-1 = 清理失败/超时，调用方应保留标记以便下次重试）。
    只在主线程、任何 WKWebView 创建之前调用。completion handler 派发到主队列，
    所以等待时主动泵一会儿当前 RunLoop，避免在启动阶段死等。
    """
    if sys.platform != "darwin":
        return 0
    try:
        import WebKit
        from Foundation import NSDate, NSDefaultRunLoopMode, NSRunLoop
    except Exception:  # noqa: BLE001 - 没有 pyobjc / 非 Cocoa 环境
        return 0
    try:
        types = [getattr(WebKit, name) for name in _COCOA_CACHE_TYPES
                 if hasattr(WebKit, name)]
        if not types:
            return 0
        done: list[bool] = []

        def _finished() -> None:
            done.append(True)

        store = WebKit.WKWebsiteDataStore.defaultDataStore()
        store.removeDataOfTypes_modifiedSince_completionHandler_(
            types, NSDate.dateWithTimeIntervalSince1970_(0), _finished
        )
        deadline = time.monotonic() + 5.0
        while not done and time.monotonic() < deadline:
            NSRunLoop.currentRunLoop().runMode_beforeDate_(
                NSDefaultRunLoopMode, NSDate.dateWithTimeIntervalSinceNow_(0.05)
            )
        if not done:
            _log.warning("清理 macOS WebKit 缓存超时（下次启动会再试）")
            return -1
        return len(types)
    except Exception as exc:  # noqa: BLE001 - 缓存清理失败不影响启动
        _log.warning("清理 macOS WebKit 缓存失败：%s", exc)
        return -1


def clear_if_build_changed(webview_dir: Optional[Path] = None,
                           stamp: Optional[str] = None, *,
                           cocoa: Optional[bool] = None) -> bool:
    """构建版本变化时清理缓存目录；返回是否执行了清理。

    ``stamp`` 仅供测试覆盖；生产环境用 ``APP_VERSION + build_id``。
    ``cocoa`` 控制是否顺带清 macOS WKWebView 缓存；默认只在调用方没显式给
    ``webview_dir``（即生产默认数据目录）时开启——测试传入临时目录时不会去动
    开发机系统里的 WebKit 缓存。
    """
    explicit_dir = webview_dir is not None
    root = Path(webview_dir) if explicit_dir else (Path(db.DATA_DIR) / "webview")
    do_cocoa = (not explicit_dir) if cocoa is None else bool(cocoa)
    current = stamp or _stamp()
    marker = _marker_path(root)
    try:
        previous = marker.read_text(encoding="utf-8").strip()
    except OSError:
        previous = ""
    if previous == current:
        return False

    removed: list[str] = []
    failed = 0
    if root.is_dir():
        try:
            targets = [
                path for path in root.rglob("*")
                if path.is_dir() and path.name in _CACHE_DIRS
            ]
        except OSError as exc:
            _log.warning("枚举 WebView 缓存失败：%s", exc)
            targets = []
        # 浅层优先：父缓存删掉后，子目录已不存在，不再重复处理。
        targets.sort(key=lambda p: len(p.parts))
        for path in targets:
            if not path.exists():
                continue
            try:
                shutil.rmtree(path)
                removed.append(str(path.relative_to(root)))
            except OSError as exc:
                failed += 1
                _log.warning("清理 WebView 缓存失败（%s）：%s", path, exc)

    cocoa_cleared = 0
    if do_cocoa:
        # macOS 的 WKWebView 数据仓库是**按进程名全局共享**的（进程名 Keyrealm / python），
        # 不随 data_dir 走；首次用新数据目录也可能读到旧副本的 index.html。缓存不含用户
        # 偏好，直接每次启动清一次，保证加载的是当前 runtime 里的前端。
        result = _clear_cocoa_caches()
        if result < 0:
            failed += 1          # 不推进标记：下次启动继续尝试
        else:
            cocoa_cleared = result

    # 有删除失败就不推进标记：下次启动继续尝试，避免一次占用导致永远清不掉。
    if not failed:
        try:
            root.mkdir(parents=True, exist_ok=True)
            marker.write_text(current, encoding="utf-8")
        except OSError as exc:
            _log.warning("写入 WebView 缓存标记失败：%s", exc)

    if removed or (cocoa_cleared and previous):
        _log.info("构建版本已变化，已清理 WebView 缓存 %d 项（保留界面偏好）",
                  len(removed) + (1 if cocoa_cleared else 0))
    elif cocoa_cleared:
        _log.debug("已清理 macOS WKWebView 缓存（保留界面偏好）")
    elif previous:
        _log.info("构建版本已变化，未发现可清理的 WebView 缓存目录")
    return bool(removed) or bool(cocoa_cleared)
