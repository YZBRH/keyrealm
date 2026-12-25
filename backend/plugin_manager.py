"""
插件管理器：plugins/ 目录两层扫描，自动加载

目录结构（一服务一插件，同类插件可按类别目录归组）：

    plugins/
      .state.json             # 启用/禁用状态（{"disabled": [credential_type, ...]}），缺失=全启用
      llm/                    # 类别目录（对应左侧树的一层）
        category.json         # 可选：{"name": "LLM 模型", "icon": "🤖"}
        llm_common.py         # 可选：子插件共享代码
        deepseek/             # 独立子插件
          manifest.json
          plugin.py
        openai/...
      some_plugin/            # 也支持根级平铺插件（无类别）
        manifest.json
        plugin.py

放入插件目录即自动加载、删除目录即在下次扫描时自动卸载，均无需手动管理；启用/禁用只写在
plugins/.state.json 里（禁用即卸载模块，凭据与插件目录原样保留）。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from . import anonymous
from . import database as db
from . import data_upgrades
from . import icon_ink
from . import logger
from . import proxy_store
from . import redact
from . import tls_store
from .paths import app_dir
from .plugin_base import (
    VerifyResult,
    call_actions,
    call_capabilities,
    call_display_summary,
    call_list_models,
    call_run_action,
    call_stream_action,
    call_validate,
    call_verify,
    load_manifest,
    load_plugin_module,
)

_log = logger.get_logger(__name__)

# 应用根目录：开发时=项目根；冻结后=exe 同级目录。
# plugins/ 是插件的【唯一事实来源】，不打包进 exe，随 exe 同级以外部目录形式提供。
BASE_DIR = app_dir()
PLUGINS_DIR = BASE_DIR / "plugins"
# 启用/禁用状态的**唯一事实来源**：plugins/ 下的一个点文件。
# {"disabled": ["llm_groq", "api_shodan"]}（键是 credential_type）。
# 文件不存在 = 全部启用；文件损坏也退化为全部启用（见 _read_disabled）。
# 插件目录本身仍是唯一事实来源——这里只记「关掉了哪几个」，不记插件清单。
STATE_FILE = PLUGINS_DIR / ".state.json"

# 已禁用的 credential_type 缓存（按 mtime 失效）：批量验证会对每条凭据调一次
# is_plugin_enabled，不缓存的话每个凭据都要 stat + 读一次文件。
_state_cache: Optional[set[str]] = None
_state_mtime: Optional[float] = None

# 内存中的插件模块缓存  credential_type -> module
_loaded_modules: dict[str, Any] = {}

# 插件代际：任何可能改变已加载模块行为或插件记录的变更（加载 / 重载 / 卸载 / 同步）
# 都会递增。外部结果缓存（如 api._actions_cache）把代际纳入键，插件热刷新、卸载或
# 删除后下一次查询会自动重算，无需重启或手工清缓存。
_plugins_generation = 0


def plugins_generation() -> int:
    """当前插件代际（只增不减）；供结果缓存做失效判定。"""
    return _plugins_generation


def _bump_plugins_generation() -> None:
    global _plugins_generation
    _plugins_generation += 1

# 每个凭据类型最近一次加载失败的原因（成功则清除），用于把笼统的
# 「插件未安装或加载失败」补成带真实缘由的提示（见 verify_credential / run_credential_action）。
#
# 键是**外部可传入的 credential_type**（例如未保存表单的 ``list_draft_models`` 会把前端
# 传来的任意类型带到这里），没有天然上限，故限定条目数：超过上限时丢弃最早写入的一半。
# 丢掉的只是「失败详情」，提示会回退成通用文案，不影响功能闸门与验证结果。
_load_errors: dict[str, str] = {}
_LOAD_ERRORS_LIMIT = 256


def _record_load_error(credential_type: str, message: str) -> None:
    if credential_type not in _load_errors and len(_load_errors) >= _LOAD_ERRORS_LIMIT:
        for stale in list(_load_errors)[: _LOAD_ERRORS_LIMIT // 2]:
            _load_errors.pop(stale, None)
    _load_errors[credential_type] = message


# manifest icon 字段支持图片文件名（相对于插件目录），解析为 data URL 后的缓存
_ICON_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".gif": "image/gif",
}
_icon_image_cache: dict[str, Optional[str]] = {}

# 插件 logo 在界面上最大显示约 40px，按 72px（≈2x）下采样足够清晰；原图常见 400KB。
# 位图统一再编码为 WebP（q80）：72px WebP 比同尺寸 PNG 约小 48%，`list_plugins`
# 一次下发的 icon_image base64 从约 253KB 降到约 156KB。
_ICON_MAX_PX = 72
_ICON_WEBP_QUALITY = 80
# 缓存目录带版本号。旧版本把下采样 PNG 缓存在 data/.icon_cache/ 根下；换成 WebP 后
# 必须换目录，否则会读到旧的 .png 缓存，出现「代码改了但图标体积没变」。
# 旧缓存不自动删除（39 张共约 150KB），可安全手删。
_ICON_CACHE_VERSION = "v2"
_RasterIconExt = (".png", ".jpg", ".jpeg", ".webp")

# 深色主题下「这个 logo 要不要垫浅色底」的缓存（credential_type -> bool），
# 与 _icon_image_cache 同生命周期：同一个 logo 只分析一次，清缓存只在扫描插件时。
_icon_lift_cache: dict[str, bool] = {}

# 类别目录 category.json 的 icon 缓存（category_folder -> icon）
_category_icon_cache: dict[str, Optional[str]] = {}

# 插件列表的静态部分缓存（db 行 + category_icon + rel_path）。
# sync=False 的调用方（MCP vault_list_plugins、UI 的 list_plugins）每次都要解析 74 个插件的
# fields_schema 并逐个 resolve 插件路径（实测约 5~7ms）。这些内容只在插件安装/删除/启停/
# 类别元数据变化时变，而**所有**这类入口都汇到 sync_plugins()（set_plugin_enabled /
# set_disabled 也会先调它），所以在 sync_plugins() 里整块失效即可，无需版本号细粒度失效。
_plugin_list_cache: Optional[list[dict]] = None
# 构建与失效共用一把锁：sync_plugins 在另一个线程清缓存时，不能把过期列表重新填回去。
_plugin_list_lock = threading.Lock()

# ── 验证热路径的解析缓存 ───────────────────────────────────
# 批量验证对每条凭据都会走一遍「按凭据解析代理 + 解析 TLS 版本 + 结果净化」。同一
# credential_type、且凭据自身没有覆盖代理/TLS 时，这几步解析的是同一份全局/预设设置，
# 每条要额外查十几次 DB、解析多份 JSON；而一次批量里成百上千条凭据的解析结果完全相同。
#
# 因此在这里按「解析输入」缓存结果：
#   - **全局代理 id 与环境变量参与缓存键**：改了立即失效，不必等 TTL；
#   - 预设默认值的写入口在 ``preset_store``，本模块无法精准失效 → 用短 TTL 兜底；
#   - ``sync_plugins``（插件装卸 / 启停 / 类别变化）整块清空。
#
# 只复用「解析结果」，不碰解析优先级本身，也不缓存解锁密钥。
_SCOPE_CACHE_TTL = 1.0
_scope_cache: dict[tuple, tuple] = {}
_scope_cache_lock = threading.Lock()

# 结果净化用的插件记录（只为拿 fields_schema）。记录只在 sync_plugins 里写入，所以按代际
# 失效即可（sync_plugins 整块清空，语义精确）。value 允许是 {}（插件不存在）。
_redact_record_cache: dict[str, dict] = {}


def _invalidate_plugin_list_cache() -> None:
    global _plugin_list_cache
    with _plugin_list_lock:
        _plugin_list_cache = None


def _invalidate_resolution_caches() -> None:
    """清空验证热路径缓存（插件装卸 / 启停 / 类别变化时调用）。"""
    with _scope_cache_lock:
        _scope_cache.clear()
    _redact_record_cache.clear()


def _read_disabled() -> set[str]:
    """读 .state.json 的 disabled 集合（按 mtime 缓存）。

    **任何异常都退化为空集（= 全部启用）**：一个坏掉的状态文件绝不能让所有插件在界面上
    集体消失——那是最糟的失败模式（用户会以为插件全丢了）。
    """
    global _state_cache, _state_mtime
    try:
        mtime = STATE_FILE.stat().st_mtime
    except OSError:
        # 文件不存在 = 全部启用（出厂默认）
        _state_cache, _state_mtime = set(), None
        return set()
    if _state_cache is not None and _state_mtime == mtime:
        return _state_cache
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        raw = data.get("disabled") if isinstance(data, dict) else None
        # 旧 credential_type 归一：插件改名后旧状态键仍能生效（迁移脚本也会改写文件）
        disabled = ({data_upgrades.canonical_type(x) for x in raw
                     if isinstance(x, str)} if isinstance(raw, list) else set())
        if raw is not None and not isinstance(raw, list):
            _log.warning("插件状态文件的 disabled 不是数组（%s），按全部启用处理", type(raw).__name__)
    except Exception as e:  # noqa: BLE001 - 坏 JSON / 非对象 / 编码错，一律回落全启用
        _log.warning("插件状态文件不可读，按全部启用处理: %s", e)
        disabled = set()
    _state_cache, _state_mtime = disabled, mtime
    return disabled


def _write_disabled(disabled: set[str]) -> None:
    """原子写 .state.json：先写同目录的 .tmp 再 Path.replace，避免读到半截文件。"""
    global _state_cache, _state_mtime
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    tmp.write_text(
        json.dumps({"disabled": sorted(disabled)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(STATE_FILE)
    try:
        _state_mtime = STATE_FILE.stat().st_mtime
    except OSError:
        _state_mtime = None
    _state_cache = set(disabled)


def is_plugin_enabled(credential_type: str) -> bool:
    """该 credential_type 的插件当前是否启用（禁用 = 功能闸门关闭）。"""
    return credential_type not in _read_disabled()


def disabled_types() -> list:
    """当前被禁用的 credential_type 列表（供**全量备份**导出）。"""
    return sorted(_read_disabled())


def set_disabled(types) -> None:
    """整体覆盖禁用集合（供**全量备份**导入；随后 sync 一次即生效）。"""
    _write_disabled({str(x) for x in (types or []) if str(x).strip()})
    sync_plugins()


def batchable_types() -> set[str]:
    """可参与「批量验证」的 credential_type 全集（**唯一的判定处**）。

    只有**同时**满足两条的插件才算数：

    - manifest 未声明 ``batch_verify=false``（那类插件无法自动化验证，或有写副作用）；
    - 当前处于启用状态（`plugins/.state.json`，即 `is_plugin_enabled` 的事实来源）。

    `scheduler.batch_verify` 用它挑要验的凭据、`api.batch_verify` 用它算返回给前端的
    ``total`` —— 两边各写一份筛选逻辑，正是「total 与实际执行数口径不一致」的成因。

    这是**白名单**语义：插件表为空（尚未 `sync_plugins`）时返回空集，等于「一条都不批量
    验证」。失败方向刻意选安全的那个 —— 反向默认会去跑那些「有写副作用、已标注不可批量」
    的插件。
    """
    disabled = _read_disabled()
    return {
        p["credential_type"] for p in db.list_plugins()
        if p.get("batch_verify", 1) and p["credential_type"] not in disabled
    }


def get_category_icon(category: str) -> Optional[str]:
    """类别图标：读取 <类别目录>/category.json 的 icon 字段。

    类别节点与插件节点图标相互独立，避免类别借用某个插件的 icon。
    未配置时返回 None，前端回退到默认文件夹图标。
    """
    if not category:
        return None
    if category in _category_icon_cache:
        return _category_icon_cache[category]
    result: Optional[str] = None
    try:
        cat_file = PLUGINS_DIR / category / "category.json"
        if cat_file.is_file():
            with open(cat_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("icon"):
                result = str(data["icon"])
    except Exception as e:
        _log.warning("类别图标读取失败 %s: %s", category, e)
    _category_icon_cache[category] = result
    return result


def _plugin_rel_path(plugin_path: str) -> str:
    """把插件目录转成**相对 ``plugins/`` 的路径**（如 ``llm/deepseek``）——写库与展示都用它。

    ``plugins.plugin_path`` 一律存相对值：绝对路径会把程序目录钉死，用户换一次目录就全部失效
    （早期版本正是这么存的，``_resolve_plugin_path`` 里还留着兜底重定位）。
    """
    if not plugin_path:
        return ""
    try:
        return (
            Path(plugin_path).resolve()
            .relative_to(PLUGINS_DIR.resolve())
            .as_posix()
        )
    except Exception:
        return Path(plugin_path).name


def _icon_path(record: dict) -> Optional[Path]:
    """manifest 的 icon 指向的插件目录内图片文件；不是图片文件名（如 emoji）则 None。

    防目录穿越：图标文件必须位于插件目录内。
    """
    icon = (record.get("icon") or "").strip()
    if not icon or Path(icon).suffix.lower() not in _ICON_IMAGE_MIME:
        return None
    try:
        plugin_dir = _resolve_plugin_path(record).resolve()
        path = (plugin_dir / icon).resolve()
    except Exception:  # noqa: BLE001 —— 路径不可解析，等同「没有图标」
        return None
    return path if path.is_relative_to(plugin_dir) and path.is_file() else None


def _icon_cache_file(path: Path, suffix: str = ".webp") -> Optional[Path]:
    """下采样图标在数据目录里的缓存文件（按源路径 + mtime + 尺寸命名）。

    目录带 ``_ICON_CACHE_VERSION``：位图编码格式变化时换目录即可整体失效，
    不会读到旧格式的缓存。``suffix`` 用于区分实际编码（.webp / 回退 .png）与
    可见度标记（icon_needs_lift 用同名 .lift）。
    """
    try:
        stat = path.stat()
        digest = hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:12]
        folder = db.DATA_DIR / ".icon_cache" / _ICON_CACHE_VERSION
        return folder / f"{digest}-{stat.st_mtime_ns}-{stat.st_size}-{_ICON_MAX_PX}{suffix}"
    except Exception:  # noqa: BLE001 - 缓存路径算不出来就退回现算
        return None


def _read_icon_bytes(path: Path, ext: str) -> tuple[bytes, str]:
    """读取插件图标；位图按 ``_ICON_MAX_PX`` 下采样并编码为 WebP（带磁盘缓存）。

    矢量图（svg）与不常见的 ico/gif 原样返回，避免 Pillow 转换丢格式。
    WebP 编码不可用时（Pillow 未带 WebP 支持等）自动回退 PNG，缓存扩展名随之变
    为 .png，下次仍能命中；读缓存时先看 .webp 再看 .png。
    """
    mime = _ICON_IMAGE_MIME[ext]
    if ext not in _RasterIconExt:
        return path.read_bytes(), mime
    for suffix, cached_mime in ((".webp", "image/webp"), (".png", "image/png")):
        cache = _icon_cache_file(path, suffix)
        if cache is None:
            break
        try:
            if cache.is_file():
                return cache.read_bytes(), cached_mime
        except OSError:
            pass
    try:
        from PIL import Image
        import io

        with Image.open(path) as image:
            image = image.convert("RGBA")
            image.thumbnail((_ICON_MAX_PX, _ICON_MAX_PX), Image.LANCZOS)
            buffer = io.BytesIO()
            try:
                image.save(buffer, "WEBP", quality=_ICON_WEBP_QUALITY)
                data, out_mime, suffix = buffer.getvalue(), "image/webp", ".webp"
            except Exception as e:  # noqa: BLE001 - 无 WebP 支持时回退 PNG
                _log.warning("插件图标 WebP 编码不可用，回退 PNG %s: %s", path, e)
                buffer = io.BytesIO()
                image.save(buffer, "PNG", optimize=True)
                data, out_mime, suffix = buffer.getvalue(), "image/png", ".png"
    except Exception as e:  # noqa: BLE001 - 转换失败就用原图，不影响展示
        _log.warning("插件图标下采样失败 %s: %s", path, e)
        return path.read_bytes(), mime
    # 极端情况下（源图本来就极小且高度优化）重新编码反而更大：这种情况直接用原图。
    try:
        if len(data) >= path.stat().st_size:
            return path.read_bytes(), mime
    except OSError:
        pass
    cache = _icon_cache_file(path, suffix)
    if cache is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(cache)
        except OSError:
            pass
    return data, out_mime


def get_icon_image(record: dict) -> Optional[str]:
    """插件自定义图标：manifest 的 icon 为插件目录内图片文件时读取为 data URL。

    位图会下采样到 72px（结果缓存到 ``data/.icon_cache``），控制 ``list_plugins``
    的响应体积；icon 不是图片文件名（如 emoji）时返回 None，前端回退到默认展示。
    """
    ext = Path((record.get("icon") or "").strip()).suffix.lower()
    ct = record.get("credential_type", "")
    if ct in _icon_image_cache:
        return _icon_image_cache[ct]
    result: Optional[str] = None
    path = _icon_path(record)
    if path is not None:
        try:
            data, mime = _read_icon_bytes(path, ext)
            result = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        except Exception as e:
            _log.warning("插件图标读取失败 %s: %s", ct, e)
    _icon_image_cache[ct] = result
    return result


def icon_needs_lift(record: dict) -> bool:
    """该插件 logo 在深色主题下要不要垫一层浅色底（判据见 icon_ink 模块）。

    icon 不是图片文件名（emoji 等）时恒为 False —— 那种情况前端根本不走 <img>。
    分析失败时返回 True：垫了只是不好看，不垫就直接看不见。

    分析本身是纯 Python 像素扫描（69 张图片 logo / 74 个插件约 110ms），结果按「源文件 mtime + 尺寸」
    落盘缓存到 ``data/.icon_cache``，同一份图标跨进程只算一次。
    """
    ct = record.get("credential_type", "")
    if ct in _icon_lift_cache:
        return _icon_lift_cache[ct]
    need = False
    path = _icon_path(record)
    if path is not None:
        marker = None
        cache = _icon_cache_file(path)
        if cache is not None:
            marker = cache.with_suffix(".lift")
            try:
                if marker.is_file():
                    need = marker.read_text(encoding="ascii").strip() == "1"
                    _icon_lift_cache[ct] = need
                    return need
            except OSError:
                pass
        try:
            need = icon_ink.needs_lift(path)
        except Exception as e:  # noqa: BLE001
            _log.warning("插件图标可见度分析失败（按需要垫底处理） %s: %s", ct, e)
            need = True
        if marker is not None:
            try:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text("1" if need else "0", encoding="ascii")
            except OSError:
                pass
    _icon_lift_cache[ct] = need
    return need


def _scan_plugin_dirs() -> list[tuple[Path, str, dict]]:
    """扫描 plugins/ 两层结构。

    返回 [(plugin_dir, category_folder, category_meta)]：
    - 根级含 manifest.json 的目录为平铺插件（category 为空）；
    - 否则视为类别目录，其下含 manifest.json 的子目录为子插件，
      category.json 提供类别显示名/图标。
    """
    results: list[tuple[Path, str, dict]] = []
    root = PLUGINS_DIR
    if not root.exists():
        return results
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith(("_", ".")):
            continue
        if (entry / "manifest.json").exists():
            results.append((entry, "", {}))
            continue
        cat_meta: dict = {}
        cat_file = entry / "category.json"
        if cat_file.exists():
            try:
                with open(cat_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    cat_meta = data
            except Exception as e:
                _log.warning("类别元数据读取失败 %s: %s", cat_file, e)
        for sub in sorted(entry.iterdir()):
            if not sub.is_dir() or sub.name.startswith(("_", ".")):
                continue
            if (sub / "manifest.json").exists():
                results.append((sub, entry.name, cat_meta))
    return results


def _category_display(category: str, meta: dict) -> str:
    return str(meta.get("name") or category or "未分类")


# 「像密钥」的字段名提示：只用于启动时的 lint 判断（判不准也不影响任何功能）
_SECRET_HINTS = ("key", "token", "secret", "password", "passwd", "pass", "auth",
                 "credential", "sign", "webhook", "cookie", "session")


def _looks_like_secret_field(field) -> bool:
    """字段看起来是不是「密钥」：``type=password``，或名字里含密钥类词。"""
    if str(getattr(field, "type", "") or "").lower() == "password":
        return True
    key = str(getattr(field, "key", "") or "").lower()
    return any(hint in key for hint in _SECRET_HINTS)


def sync_plugins(*, load_modules: bool = True):
    """扫描 plugins/ 目录，同步插件注册表、DB 的 enabled 镜像与已加载模块。

    - 新目录 → 注册并加载（放入即生效）；
    - 已存在目录 → 更新记录并重载模块（改完重启/刷新即生效）；
    - 被禁用的插件 → 卸载模块（功能闸门随之关闭），记录里 enabled 记 0；
    - 磁盘上已消失的目录 → 移除模块、删除数据库记录、清理状态文件里的残余键
      （删除即卸载，凭据保留）。

    ``load_modules=False`` 只同步注册表、不导入 74 个插件模块——启动时用这个模式：
    锁屏态 / CLI 一次性命令用不到它们，省掉约 80ms 启动时间与十几 MB 常驻内存。
    模块在任何调用 ``get_module`` 时都会懒加载；插件页「刷新」走默认值，仍会重载。

    启用/禁用的唯一事实来源是 plugins/.state.json；DB 的 plugins.enabled 列只是它的
    **只读镜像**，不参与任何功能判定（真正的闸门是 get_module）。
    """
    try:
        _sync_plugins(load_modules=load_modules)
    finally:
        # 即便本轮没有重载任何模块，插件记录（含删除/启用镜像）也可能变化，统一推进代际。
        # 必须在所有模块替换 / 卸载与 DB 写入完成之后推进：若提前推进，并发读取会
        # 把旧模块的结果缓存到递增后的代际下，同步完成后也不会自动失效。
        _bump_plugins_generation()


def _sync_plugins(*, load_modules: bool = True):
    _invalidate_plugin_list_cache()
    _invalidate_resolution_caches()
    _icon_image_cache.clear()
    _icon_lift_cache.clear()
    _category_icon_cache.clear()
    _plugin_source_cache.clear()
    disabled = _read_disabled()
    found: set[str] = set()
    for plugin_dir, category, cat_meta in _scan_plugin_dirs():
        try:
            manifest = load_manifest(plugin_dir / "manifest.json")
        except Exception as e:
            _log.error("插件 manifest 无效 %s: %s", plugin_dir, e)
            continue
        ct = manifest.credential_type
        found.add(ct)
        # lint：声明了字段却一个 sensitive 都没有 → 该插件的密钥完全不参与输出净化。
        # 这是**静默失效**的一种（用户与作者都看不出区别），加载时点出来。
        # **只在确实存在「像密钥」的字段时才报**：像「匿名对象存储」那样全字段都非机密的插件
        # （只有桶地址 / 备注）本来就没有可净化的东西，按旧条件会每次启动都误报。
        if manifest.fields and not any(f.sensitive for f in manifest.fields):
            suspect = [f.key for f in manifest.fields if _looks_like_secret_field(f)]
            if suspect:
                _log.warning(
                    "插件 %s 声明了 %d 个字段，但没有任何 sensitive:true —— "
                    "其密钥（%s）不会被输出净化（错误消息里的密钥会落日志/落库）",
                    ct, len(manifest.fields), "、".join(suspect),
                )
        is_on = ct not in disabled
        try:
            db.upsert_plugin(
                name=manifest.name,
                version=manifest.version,
                credential_type=ct,
                fields_schema=manifest.fields_schema_json(),
                plugin_path=_plugin_rel_path(str(plugin_dir)),
                author=manifest.author,
                description=manifest.description,
                icon=manifest.icon,
                category=category,
                category_name=_category_display(category, cat_meta),
                batch_verify=manifest.batch_verify,
                enabled=is_on,
                commit=False,
            )
            if is_on and load_modules:
                load_plugin(ct)
            elif not is_on:
                # 禁用的插件不该占着内存；顺带清掉加载错误，免得重新启用后还带着旧提示
                _unload_plugin(ct)
                _load_errors.pop(ct, None)
        except Exception as e:
            _log.error("插件加载失败 %s (%s): %s", plugin_dir, ct, e)

    db.commit()          # 批量 upsert 一次提交；逐插件 commit 会让启动多花数百毫秒
    removed = [r["credential_type"] for r in db.list_plugins() if r["credential_type"] not in found]
    db.delete_plugin_records(removed)
    for ct in removed:
        _unload_plugin(ct)
        _log.info("插件已移除（目录不存在）: %s", ct)

    # 目录都没了，状态文件里对应的键也该清掉，否则会无限累积
    stale = disabled - found
    if stale:
        _write_disabled(disabled - stale)
        _log.info("清理状态文件中已失效的插件: %s", ", ".join(sorted(stale)))


def _unload_plugin(credential_type: str):
    _loaded_modules.pop(credential_type, None)
    sys.modules.pop(f"_vault_plugin_{credential_type}", None)
    # 代际在模块移除之后推进，避免并发读取把旧模块结果缓存到新代际下。
    _bump_plugins_generation()


def set_plugin_enabled(credential_type: str, enabled: bool) -> dict:
    """启用/禁用插件。

    只写 .state.json（唯一事实来源），随后交给 sync_plugins() 去镜像 DB 的 enabled 列
    并加载/卸载模块。禁用**不动**插件的任何凭据，也不动插件目录本身——要物理移除插件，
    由用户自己删掉 plugins/<类别>/<服务>/ 目录（下次扫描即卸载，凭据保留）。
    """
    record = db.get_plugin_by_type(credential_type)
    if not record:
        return {"ok": False, "message": "插件不存在"}
    disabled = set(_read_disabled())
    if enabled:
        disabled.discard(credential_type)
    else:
        disabled.add(credential_type)
    _write_disabled(disabled)
    sync_plugins()
    _log.info("插件已%s: %s", "启用" if enabled else "禁用", credential_type)
    return {
        "ok": True,
        "name": record.get("name") or credential_type,
        "credential_type": credential_type,
        "enabled": bool(enabled),
    }


def _module_missing_error(credential_type: str) -> str:
    """插件模块不可用时的用户可见提示；带上最近一次加载失败的真实缘由。

    禁用与「未安装/加载失败」是两回事，提示必须分开——否则用户看到「插件未安装」会去
    翻插件目录，而其实只是被自己关掉了。
    """
    if not is_plugin_enabled(credential_type):
        return f"插件已禁用: {credential_type}"
    reason = _load_errors.get(credential_type)
    base = f"插件未安装或加载失败: {credential_type}"
    return f"{base}（{reason}）" if reason else base


def _resolve_plugin_path(record: dict) -> Path:
    """取插件目录。

    记录里的 ``plugin_path`` 是**相对 ``plugins/`` 的路径**（如 ``llm/deepseek``）——存绝对路径
    会把程序目录钉死，用户把目录搬到别处就全部失效。为兼容**早期写过绝对路径**的老记录，
    这里：相对值直接拼 ``PLUGINS_DIR``；绝对值仍照用，失效时按「类别 / 服务目录名」重定位
    （老库由迁移脚本 ``m_1.1.0__to_1.2.0.py`` 统一改成相对）。
    """
    raw = str(record.get("plugin_path") or "").strip()
    if not raw:
        return PLUGINS_DIR
    path = Path(raw)
    if not path.is_absolute():
        return PLUGINS_DIR / path
    # —— 老记录：绝对值（迁移前遗留）——
    if (path / "plugin.py").exists():
        return path
    service = path.name
    category = record.get("category") or ""
    if service and category:
        candidate = PLUGINS_DIR / category / service
        if (candidate / "plugin.py").exists():
            _log.warning("插件路径已失效，按类别/服务重定位 %s: %s → %s",
                         record.get("credential_type"), path, candidate)
            return candidate
    return path


def load_plugin(credential_type: str) -> Optional[Any]:
    """加载插件模块到内存（被禁用的插件不加载）"""
    try:
        if not is_plugin_enabled(credential_type):
            return None
        record = db.get_plugin_by_type(credential_type)
        if not record:
            _record_load_error(credential_type, "数据库中没有该插件的记录")
            return None
        plugin_path = _resolve_plugin_path(record)
        try:
            module = load_plugin_module(plugin_path, credential_type)
            _loaded_modules[credential_type] = module
            _load_errors.pop(credential_type, None)
            return module
        except Exception as e:
            # 记下具体原因，好让「插件未安装或加载失败」这条前端提示能带上真实缘由，
            # 否则用户只看到一句无从下手的笼统报错。
            _record_load_error(credential_type, f"{type(e).__name__}: {e}")
            _log.error("加载插件失败 %s (%s): %s", credential_type, plugin_path, e)
            return None
    finally:
        # 代际在模块替换 / 失败状态写入之后推进，避免并发读取把旧模块结果缓存到新代际下。
        _bump_plugins_generation()


def get_module(credential_type: str) -> Optional[Any]:
    """获取已加载的插件模块（懒加载）。

    **这是唯一的「功能闸门」**：插件被禁用时恒返回 None。下游无需各自判断——
    has_actions→False、plugin_actions/plugin_models→[]、plugin_capabilities→
    {"available": None, "note": "", "error": True}、run/stream_plugin_action→
    {"ok": False, "error": ...}、get_display_summary→""、plugin_uses_proxy→False、
    verify_credential→status="error"（message 为「插件已禁用: …」）。
    """
    if not is_plugin_enabled(credential_type):
        return None
    if credential_type not in _loaded_modules:
        return load_plugin(credential_type)
    return _loaded_modules[credential_type]


def _log_proxy_outlet(what: str, credential_type: str, resolved, data: dict = None,
                      precomputed: Optional[tuple] = None) -> None:
    """记下本次调用**实际生效的出口**（直连 / 哪个代理）。

    为什么值得专门记一行：凭据里写着「用代理 #1」、实际却直连，这种错配在界面上
    **完全看不出来**（下拉里照样显示着代理名）。排查「配了代理还是不生效」时，
    这行日志是唯一的抓手。``resolved`` 就是 ``credential_proxy_scope`` yield 出来的解析结果。

    引用的代理**已不存在**时升级成 WARNING——那是静默降级成直连的最常见原因。

    ``precomputed`` 是 ``(missing, outlet_text)``：作用域缓存已经算过时直接复用，
    避免每条凭据再查一遍继承链（见 ``_scope_bundle``）。
    """
    try:
        if precomputed is not None:
            missing, outlet_text = precomputed
        else:
            missing = proxy_store.missing_proxy_ref(data or {}, credential_type)
            outlet_text = None
        if missing is not None:
            _log.warning("%s %s：引用的代理 #%s **已不存在**，已回落直连"
                         "（请到「系统设置 → 网络与代理」重新选择，或改预设）",
                         what, credential_type, missing)
            return
        if outlet_text is None:
            outlet_text = proxy_store.describe_outlet(resolved)
        _log.info("%s %s：代理出口 = %s", what, credential_type, outlet_text)
    except Exception:  # noqa: BLE001 - 记日志绝不能影响调用本身
        pass


def _plugin_record_for_redact(credential_type: str) -> dict:
    """取净化要用的插件记录（只为 ``fields_schema``），按代际缓存。

    记录只在 ``sync_plugins`` 里写入/删除，缓存由 ``_invalidate_resolution_caches`` 清空，
    所以不会读到过期字段表；批量验证里省掉每条一次 ``get_plugin_by_type``（SQL + JSON）。
    """
    record = _redact_record_cache.get(credential_type)
    if record is None:
        record = db.get_plugin_by_type(credential_type) or {}
        _redact_record_cache[credential_type] = record
    return record


def _redact_result(credential_type: str, data: dict, result: VerifyResult) -> VerifyResult:
    """净化 verify 结果里回显的敏感字段值（就地改 message / account_info）。

    这是**唯一**的收口点：单条 / 批量 / MCP / 定时四条验证路径都经 ``verify_credential``，
    而下游 ``backend/scheduler.py`` 会把 ``result.message`` **落日志 + 落 DB 的
    ``status_detail``**——不在这里净化，插件经 ``body_snippet`` / ``str(exc)`` 原样带出的
    上游响应（部分服务的密钥就在 URL query 里）就会持久化到磁盘。
    """
    record = _plugin_record_for_redact(credential_type)
    secrets = redact.secrets_of(record.get("fields_schema"), data, credential_type=credential_type)
    if not secrets:
        return result
    result.message = redact.redact_text(result.message, secrets)
    result.account_info = redact.redact_deep(result.account_info, secrets)
    if result.diagnostics is not None:
        result.diagnostics = redact.redact_deep(result.diagnostics, secrets)
    return result


# 无插件字段表时的兜底：按字段名判断哪些值像密钥。与 backend/mcp_audit.py 的口径一致，
# 但不直接 import（mcp_audit 依赖本模块，反向引用会成环）。
_FALLBACK_SENSITIVE_KEY_TOKENS = (
    "password", "passwd", "pwd", "secret", "token", "apikey", "api_key",
    "access_key", "secret_key", "private_key", "passphrase", "corpsecret",
    "webhook_key", "authorization", "cookie", "session_string",
)


def _fallback_secret_values(data: dict) -> list[str]:
    """插件记录缺失 / manifest 未声明 sensitive 时，按字段名挑出疑似密钥的值。

    ``secrets_of`` 依赖 ``fields_schema``；插件已卸载时记录为空，但 capabilities 的
    ``note`` 仍可能回显上游错误正文。这里宁多替换一个正常值，也不让密钥穿过。
    """
    values: list[str] = []
    for key, raw in (data or {}).items():
        text = str(key or "").strip().lower().replace("-", "_")
        if not any(token in text for token in _FALLBACK_SENSITIVE_KEY_TOKENS):
            continue
        if raw is None or raw == "":
            continue
        value = str(raw)
        if len(value) >= redact.MIN_SECRET_LEN:
            values.append(value)
    return values


def redact_capabilities_result(credential_type: str, data: dict, result: dict) -> dict:
    """净化 capabilities 结果里回显的敏感值，``available``（操作 id 列表）原样保留。

    ``plugin_capabilities`` 的 ``note`` 直接来自插件的上游响应（GitHub/Metaso 会把
    401 / 200 错误正文带回来），与 verify 一样必须走 ``secrets_of`` + ``redact_*``。
    插件记录复用 ``_plugin_record_for_redact`` 的代际缓存，不会每调用一次查库。
    """
    if not isinstance(result, dict):
        return result
    record = _plugin_record_for_redact(credential_type)
    secrets = redact.secrets_of(
        record.get("fields_schema"), data, credential_type=credential_type)
    if not secrets:
        secrets = _fallback_secret_values(data)
    if not secrets:
        return result
    safe = dict(result)
    for key, value in safe.items():
        if key == "available":
            continue
        safe[key] = redact.redact_deep(value, secrets)
    return safe


def _log_tls_policy(what: str, credential_type: str, resolved) -> None:
    """记下本次调用显式指定的 TLS 版本（跟随全局默认时不记）。"""
    try:
        if resolved is tls_store.UNSET:
            return
        _log.info("%s %s：TLS 版本 = %s", what, credential_type, resolved)
    except Exception:  # noqa: BLE001 - 记日志绝不能影响调用本身
        pass


def _scope_bundle(credential_type: str, data: dict) -> tuple:
    """解析「本次调用该用的代理 + TLS 版本 + 证书校验」，并顺带拿到出口日志所需的派生值。

    返回 ``(proxy_resolved, tls_resolved, tls_verify_resolved, missing_ref, outlet_text)``。
    结果按解析输入做进程内短 TTL 缓存（见模块顶部 ``_scope_cache`` 的说明）——批量验证里
    同一插件、同样代理/TLS 选择的凭据只真正解析一次。解析优先级仍完全由 ``proxy_store`` /
    ``tls_store`` 决定。

    ``missing_ref`` / ``outlet_text`` 只是给日志用的派生值：这里一并算好并随缓存复用，
    避免 ``_log_proxy_outlet`` 每条又跑一遍继承链。它们解析失败绝不能影响验证本身，故
    两者的异常在此吞掉（与原先 ``_log_proxy_outlet`` 的 try/except 一致）。
    """
    data = data or {}
    mode = str(data.get(proxy_store.KEY_MODE) or "").strip().lower()
    own_id = str(data.get(proxy_store.KEY_ID) or "")
    own_tls = str(data.get(tls_store.KEY) or "")
    own_tls_verify = str(data.get(tls_store.VERIFY_KEY) or "")

    # 全局代理 id 与环境变量参与缓存键：改全局代理 / 换环境变量后立即失效。读一次
    # ``get_setting`` 是这里唯一保留的每条 DB 查询（远少于缓存前那十几次）。
    global_id = db.get_setting(proxy_store.SETTING_GLOBAL_ID, "") or ""
    env_proxy = proxy_store.env_url() or ""

    key = (credential_type, mode, own_id, own_tls, own_tls_verify, global_id, env_proxy)
    now = time.monotonic()
    hit = _scope_cache.get(key)
    if hit is not None and now - hit[0] < _SCOPE_CACHE_TTL:
        return hit[1], hit[2], hit[3], hit[4], hit[5]

    proxy_resolved = proxy_store.resolve_credential_proxy(data, credential_type)
    tls_resolved = tls_store.resolve(data, credential_type)
    tls_verify_resolved = tls_store.resolve_verify(data, credential_type)
    try:
        missing_ref = proxy_store.missing_proxy_ref(data, credential_type)
        outlet_text = proxy_store.describe_outlet(proxy_resolved)
    except Exception:  # noqa: BLE001 - 日志派生值不能影响验证本身
        missing_ref, outlet_text = None, None

    with _scope_cache_lock:
        if len(_scope_cache) >= 2048:     # 容量护栏：异常场景下别无限增长
            _scope_cache.clear()
        _scope_cache[key] = (now, proxy_resolved, tls_resolved, tls_verify_resolved,
                             missing_ref, outlet_text)
    return proxy_resolved, tls_resolved, tls_verify_resolved, missing_ref, outlet_text


@contextlib.contextmanager
def _credential_scopes(credential_type: str, data: dict, what: str):
    """代理 + TLS 版本 + 证书校验三个作用域收在一处并统一记日志。会联网的插件调用都应包在这里。

    作用域的实际进入仍是 ``vault_proxy_ctx.begin/end`` 与 ``vault_tls_ctx.begin/end``
    （与 ``proxy_store.credential_proxy_scope`` 内部做法一致），只是解析结果可能命中
    进程内缓存。
    """
    proxy_resolved, tls_resolved, tls_verify_resolved, missing_ref, outlet_text = \
        _scope_bundle(credential_type, data)
    proxy_token = proxy_store.ctx.begin(proxy_resolved)
    tls_token = tls_store.ctx.begin(tls_resolved)
    verify_token = tls_store.ctx.begin_verify(tls_verify_resolved)
    try:
        _log_proxy_outlet(what, credential_type, proxy_resolved, data,
                          precomputed=(missing_ref, outlet_text))
        _log_tls_policy(what, credential_type, tls_resolved)
        if tls_verify_resolved is not tls_store.UNSET:
            _log.info("%s %s：TLS 证书校验 = %s", what, credential_type,
                      "开启" if str(tls_verify_resolved).lower() == "on" else "关闭")
        yield
    finally:
        tls_store.ctx.end_verify(verify_token)
        tls_store.ctx.end(tls_token)
        proxy_store.ctx.end(proxy_token)


def verify_credential(credential_type: str, data: dict) -> VerifyResult:
    """调用插件验证凭据（含「按凭据解析代理 / TLS 版本」与「欠费探测」）"""
    module = get_module(credential_type)
    if module is None:
        # 取不到模块时无法判断局部性，按「会联网」处理，保持匿名模式的拦截语义。
        reason = anonymous.blocked_reason(data, credential_type)
        if reason:
            return VerifyResult(status="error", message=reason)
        return VerifyResult(status="error", message=_module_missing_error(credential_type))
    # 局部性：整个插件不走代理，或模块声明 verify 纯本地时不拦截（否则匿名模式会误杀本地校验）。
    # 少数插件（telegram api_id/hash）的 verify 是否联网取决于数据：用 local_verify(data) 判定。
    local = (not plugin_uses_proxy(credential_type)
             or bool(getattr(module, "LOCAL_VERIFY", False)))
    if not local:
        probe = getattr(module, "local_verify", None)
        if callable(probe):
            try:
                local = bool(probe(data))
            except Exception:  # noqa: BLE001 - 判定失败按会联网处理
                local = False
    reason = anonymous.blocked_reason(data, credential_type, local=local)
    if reason:
        return VerifyResult(status="error", message=reason)
    # 作用域收口：单条 / 批量 / MCP / 定时 四条路径都经此函数
    with _credential_scopes(credential_type, data, "验证"):
        result = call_verify(module, data)
        _apply_quota_probe(credential_type, module, data, result)
    return _redact_result(credential_type, data, result)


def plugin_uses_proxy(credential_type: str) -> bool:
    """该插件的请求是否走代理（决定前端要不要给它显示「使用代理」）。

    **默认 True**：绝大多数插件经 httpx 发请求（`make_client` 读 `VAULT_PROXY` /
    `vault_proxy_ctx` 注入的出口），「用哪个代理」是每个凭据的通用设置，理应都有。

    不能用「模块里有没有 `make_client`」判定——那会漏掉**间接**发请求的插件：例如经
    `llm_protocols` 的 `probe_openai_chat` / `chat_completion` 发请求的，会被误判为
    「不走代理」而隐藏该选项。同理，走裸 TCP 的邮箱（`smtplib` / `imaplib`）**也仍走代理**：
    它用 `mail_common` 的自建 socket 读 `plugin_sdk.proxy()`、穿 SOCKS / HTTP CONNECT 隧道。

    真正**无出网请求**的插件在**模块级显式**声明 `USES_PROXY = False` 即可排除
    （见 `docs/PLUGIN_GUIDE.md` §2.5；如 `cloudflare_tunnel` 经本机 cloudflared 子进程自行出网、不经过框架 HTTP 代理）。
    **别照着旧版本的注释去给邮箱 / 微信 iLink 加这个声明**，那会把有用的「使用代理」
    选项藏掉。
    """
    module = get_module(credential_type)
    if module is None:
        return False
    return bool(getattr(module, "USES_PROXY", True))


# account_info 里代表「已查到账务信息」的键：余额（balance）、用量（usage_rate /
# usage_label）、套餐 / 额度（plan / 套餐* / *剩余）。命中任意一个就不再发对话探测——
# 账单接口已经给出了结论，再花一发对话既浪费额度，也可能用「实测」结论覆盖套餐展示。
_BILLING_KEYS = frozenset({"balance", "usage_rate", "usage_label", "plan"})


def _has_billing_info(account_info) -> bool:
    """``account_info`` 是否已包含余额 / 用量 / 套餐等账务结论。"""
    if not isinstance(account_info, dict):
        return False
    for key in account_info:
        text = str(key)
        if text in _BILLING_KEYS or text.startswith("套餐") or text.endswith("剩余"):
            return True
    return False


def _apply_quota_probe(credential_type: str, module, data: dict, result: VerifyResult) -> None:
    """验证通过后的「实测可用」后置检查（原地修改 result）。

    插件接入了 ``quota_probe`` 才调用；是否真的发请求由凭据字段 ``probe_chat`` 决定
    （未开启时 probe 直接返回 ``None``）。**已查到余额 / 用量 / 套餐时不调用**：
    账务接口已经给出结论，不再多花一发对话请求（见 ``_has_billing_info``）。
    只有账务信息缺失时才用实测补「账户是否真的可用」。
    probe 可以返回 ``status``（``invalid`` / ``error``）把「认证通过但实际不可用」升级为
    相应状态；不返回则保持 ``valid``。
    """
    if result.status != "valid":
        return
    if _has_billing_info(result.account_info):
        return
    probe = getattr(module, "quota_probe", None)
    if not callable(probe):
        return
    try:
        extra = probe(data)
    except Exception as e:  # noqa: BLE001 - 后置检查绝不能影响验证结果
        _log.warning("欠费探测异常 %s: %s", credential_type, type(e).__name__)
        return
    if not isinstance(extra, dict):
        return
    info = result.account_info or {}
    extra_info = extra.get("account_info")
    if isinstance(extra_info, dict) and extra_info:
        result.account_info = {**info, **extra_info}
    if extra.get("message"):
        result.message = str(extra["message"])
    probe_status = str(extra.get("status") or "").strip()
    if probe_status in ("invalid", "error") and result.status == "valid":
        result.status = probe_status
        if not extra.get("message"):
            result.message = "对话接口实测失败，未能确认凭据可用"


def field_visible(field: dict, data: dict) -> bool:
    """套用 manifest 的 show_if（与前端 / 备份导入同一判据）。"""
    cond = field.get("show_if")
    if not isinstance(cond, dict) or not cond:
        return True
    for key, want in cond.items():
        allowed = want if isinstance(want, list) else [want]
        if not any(str((data or {}).get(key, "") or "") == str(value) for value in allowed):
            return False
    return True


def with_defaults(schema: list, data: dict) -> dict:
    """按字段表补上未提供的 manifest 默认值，仅用于判断显隐与去重身份。

    API / CLI / MCP 创建凭据时不一定经过表单，像 ``auth_mode`` 这种控制 ``show_if`` 的
    字段可能缺省；若直接判显隐，``api_key`` 会被误判为隐藏，导致重复检测失效。
    这里只在内存里补默认值，**不**改变最终落库的数据。
    """
    effective = dict(data or {})
    for field in schema:
        if not isinstance(field, dict):
            continue
        key = field.get("key")
        if key and effective.get(key) is None and field.get("default") is not None:
            effective[key] = field["default"]
    return effective


# 去重 / 重复提示用的「目标」字段：同一条密钥指向不同主机、端点或项目时不是重复凭据。
# 白名单按字段语义挑选（只看非敏感字段）；插件可在字段上写 `"identity": true` 显式声明，
# 显式声明存在时优先使用。
_TARGET_FIELD_KEYS = frozenset({
    "host", "port", "username",
    "base_url", "url", "endpoint", "webhook_url", "domain",
    "project_id", "region", "region_id", "account_id",
    "app_id", "appid", "app_key", "corpid", "client_email",
    "uid", "enterprise_id", "api_id", "dp_id", "vendor",
})
# 主机 / 域名不区分大小写；URL 类去掉末尾斜杠，避免同一地址写法不同被判成两条。
_TARGET_LOWER_KEYS = frozenset({"host", "domain", "client_email"})
_TARGET_URL_KEYS = frozenset({"base_url", "url", "endpoint", "webhook_url"})


def _target_schema(schema: list) -> list[dict]:
    explicit = [f for f in schema if isinstance(f, dict) and f.get("identity")]
    if explicit:
        return explicit
    return [
        f for f in schema
        if isinstance(f, dict)
        and not f.get("sensitive")
        and str(f.get("key") or "").lower() in _TARGET_FIELD_KEYS
    ]


def _normalize_target_value(key: str, value) -> str:
    text = str(value).strip()
    if key in _TARGET_LOWER_KEYS:
        text = text.lower()
    if key in _TARGET_URL_KEYS:
        text = text.rstrip("/")
    return text


def target_fields(credential_type: str, data: dict, schema: Optional[list] = None) -> list[tuple[str, str]]:
    """该凭据的目标标识（字段 key, 规范化后的值），按 manifest 顺序。"""
    if schema is None:
        record = db.get_plugin_by_type(credential_type) or {}
        schema = record.get("fields_schema") or []
    data = with_defaults(schema, data)
    result: list[tuple[str, str]] = []
    for field in _target_schema(schema):
        key = field.get("key")
        if not key or not field_visible(field, data):
            continue
        value = data.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        text = _normalize_target_value(str(key).lower(), value)
        if text:
            result.append((str(key), text))
    return result


def identity_key(credential_type: str, data: dict, schema: Optional[list] = None) -> tuple:
    """去重身份：凭据类型 + 目标字段 + 全部非空敏感字段。

    目标不同（例如同一密码用于不同主机）时不会判为重复；目标相同时仍按敏感值组合判断。
    """
    if schema is None:
        record = db.get_plugin_by_type(credential_type) or {}
        schema = record.get("fields_schema") or []
    data = with_defaults(schema, data)
    sensitive: list[tuple[str, str]] = []
    for field in schema:
        if not isinstance(field, dict) or not field.get("sensitive"):
            continue
        key = field.get("key")
        if not key or not field_visible(field, data):
            continue
        value = data.get(key)
        if value is None or isinstance(value, (dict, list)):
            continue
        text = str(value).strip()
        if text:
            sensitive.append((str(key), text))
    return (
        credential_type,
        tuple(target_fields(credential_type, data, schema)),
        tuple(sorted(sensitive)),
    )


def _select_option_values(field: dict):
    """select 字段的合法值（options 支持字符串数组或 {value,label} 数组）。"""
    options = field.get("options")
    if not isinstance(options, list):
        return None
    values = []
    for option in options:
        value = option.get("value") if isinstance(option, dict) else option
        if value is None:
            continue
        values.append(str(value))
    return values or None


def validate_field_values(credential_type: str, data: dict, *, check_unknown: bool = True) -> list[str]:
    """按 manifest 做**取值层面**的兜底校验（插件 validate 之外的通用约束）。

    插件自己的 ``validate()`` 负责业务规则；这里拦的是所有写入路径（表单 / MCP / CLI /
    备份导入）都可能遇到的形状错误：select 写了不存在的选项、number 不是数字、
    标量字段塞了对象、以及（可选）未声明的字段键。保留键以 ``_`` 开头，一律放行。
    """
    record = db.get_plugin_by_type(credential_type) or {}
    schema = record.get("fields_schema") or []
    data = data if isinstance(data, dict) else {}
    errors: list[str] = []

    keys = {
        field.get("key") for field in schema
        if isinstance(field, dict) and field.get("key")
    }
    if check_unknown:
        for key in data:
            if key in keys or str(key).startswith("_"):
                continue
            errors.append(f"凭据数据包含未声明字段：{key}")

    for field in schema:
        if not isinstance(field, dict):
            continue
        key = field.get("key")
        if not key or key not in data or not field_visible(field, data):
            continue
        raw = data.get(key)
        empty = raw is None or (isinstance(raw, str) and not raw.strip())
        field_type = str(field.get("type") or "").lower()
        label = field.get("label") or key
        if field_type == "select":
            allowed = _select_option_values(field)
            if allowed is not None and not empty and str(raw) not in allowed:
                shown = " / ".join(allowed[:8]) + (" …" if len(allowed) > 8 else "")
                errors.append(f"{label}的取值不合法：{raw}（可选：{shown}）")
        elif field_type == "number":
            if not empty and not isinstance(raw, bool):
                try:
                    float(raw)
                except (TypeError, ValueError):
                    errors.append(f"{label}必须是数字")
        elif field_type in ("text", "url", "password", "textarea", "model"):
            if raw is not None and isinstance(raw, (dict, list)):
                errors.append(f"{label}的值类型不合法")

    # 保留键不是 manifest 字段，但它们同样会落进凭据数据：代理引用必须指向真实存在的代理，
    # 否则解析时会静默降级成直连。创建 / 修改 / MCP / 备份导入都汇到这里。
    errors.extend(proxy_store.validate_credential_proxy(data))
    return errors


def validate_credential(credential_type: str, data: dict, *, require_module: bool = True) -> list[str]:
    """校验凭据字段：通用取值约束 + 插件自己的 ``validate()``。

    ``require_module=False`` 用于**更新已有凭据**：插件被禁用 / 加载失败时仍允许编辑，
    此时只跑通用约束，不因「模块不存在」拒绝保存（禁用≠删除，凭据照常可改）。
    """
    errors = validate_field_values(credential_type, data)
    module = get_module(credential_type)
    if module is None:
        if require_module:
            errors.append(_module_missing_error(credential_type))
        return errors
    errors.extend(call_validate(module, data))
    return errors


def get_display_summary(credential_type: str, data: dict) -> str:
    """调用插件获取显示摘要。

    **预留接口，当前未接线**：列表「附加信息」列渲染的是 ``status_detail.account_info``
    （见 frontend/src/views/Credentials.vue 的 ``extraInfo()``），没有任何生产路径调用本函数；
    调用者仅 tests/test_plugin_state.py（验证「插件未实现该可选方法时返回空串」）。
    保留是因为它属插件可选契约（见 backend/plugin_sdk.py 的接口表），删掉会破坏契约面。
    """
    module = get_module(credential_type)
    if module is None:
        return ""
    return call_display_summary(module, data)


def has_actions(credential_type: str) -> bool:
    """该插件是否声明了「简易操作」（可选能力）。

    已加载模块时直接看属性（最准）；否则只**静态解析** plugin.py 的顶层定义，
    不导入模块——插件列表页会给 74 个插件各查一次，导入全部模块会多花 ~80ms
    与十几 MB 内存。真正的 ``actions()`` 仍在打开操作菜单时按需加载。
    """
    if not is_plugin_enabled(credential_type):
        return False
    module = _loaded_modules.get(credential_type)
    if module is not None:
        return hasattr(module, "actions")
    if credential_type in _load_errors:
        return False
    return "actions" in _plugin_source_names(credential_type)


# plugin.py 顶层定义名缓存：credential_type -> ((mtime_ns, size), names)
_plugin_source_cache: dict[str, tuple[tuple[int, int], frozenset[str]]] = {}


def _plugin_source_names(credential_type: str) -> frozenset[str]:
    """静态判断 plugin.py 顶层是否定义了 ``actions``（按 mtime+size 缓存）。

    用行首正则而不是 ``ast.parse``：插件文件有的两千多行，AST 解析 74 个要 180ms，
    比导入模块还慢；顶层定义一定从第 0 列开始，正则只认行首，又快又不会被缩进的
    内部函数误命中。
    """
    record = db.get_plugin_by_type(credential_type)
    if not record:
        return frozenset()
    path = _resolve_plugin_path(record) / "plugin.py"
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        cached = _plugin_source_cache.get(credential_type)
        if cached and cached[0] == stamp:
            return cached[1]
        text = path.read_text(encoding="utf-8", errors="replace")
        names: frozenset[str] = frozenset()
        if _TOP_LEVEL_ACTIONS_RE.search(text):
            names = frozenset({"actions"})
        _plugin_source_cache[credential_type] = (stamp, names)
        return names
    except Exception:  # noqa: BLE001 - 读取失败按「没有操作」处理（与加载失败一致）
        return frozenset()


# 顶层定义：行首（第 0 列）的 `def actions(` / `async def actions(` / `actions =`
_TOP_LEVEL_ACTIONS_RE = re.compile(
    r"^(?:async\s+)?def\s+actions\s*\(|^actions\s*=", re.MULTILINE)


def plugin_actions(credential_type: str, data: dict) -> list:
    """该插件对给定凭据可用的操作列表。"""
    module = get_module(credential_type)
    return call_actions(module, data) if module else []


def credential_has_actions(credential_type: str, data: dict) -> bool:
    """按某条凭据的数据判断插件 ``actions(data)`` 是否非空（列表行置灰用）。

    - 插件被禁用 / 未声明 ``actions`` → False（先走 ``has_actions`` 静态检查，避免为
      没有操作的插件加载模块）；
    - 真正调用 ``actions(data)`` 由 ``call_actions`` 兜住异常并返回 []，这里即 False；
      调用方列表装饰不需要再包 try（外层仍会按 false 兜底）；
    - ``actions`` 约定为纯声明、不联网、无副作用（见 PLUGIN_GUIDE），但列表行会按
      凭据数据区分（如 amap 的 key_type、openai 的认证方式），所以必须解密后调用。
    """
    if not is_plugin_enabled(credential_type):
        return False
    if not has_actions(credential_type):
        return False
    module = get_module(credential_type)
    if module is None:
        return False
    return bool(call_actions(module, data))


def plugin_capabilities(credential_type: str, data: dict) -> dict:
    """该凭据当前真正能用的操作（可选能力）。

    **会联网**（插件要拿凭据去打上游接口探权限），所以包在代理作用域里，与 `plugin_models` 同理。
    """
    module = get_module(credential_type)
    if module is None:
        # 无法判断局部性时按「会联网」处理。
        reason = anonymous.blocked_reason(data, credential_type)
        if reason:
            return {"available": [], "note": reason, "error": True}
        return {"available": None, "note": "", "error": True}
    # 能力探测会联网；只有整个插件声明不走代理（USES_PROXY=False）时才是本地操作。
    reason = anonymous.blocked_reason(
        data, credential_type, local=not plugin_uses_proxy(credential_type))
    if reason:
        # mixed 插件（本地操作 + 联网操作）：匿名模式只放行本地操作，
        # capabilities 不能返回空列表，否则界面会把本地操作（如 session_info）一起藏掉。
        # 必须与 actions() 求交：同一插件在不同模式下可用的操作不同（如 OpenAI 的
        # api_key 模式没有 token_info），不能把 LOCAL_ACTIONS 原样报出去。
        local_actions = getattr(module, "LOCAL_ACTIONS", ()) or ()
        if local_actions:
            try:
                declared = {a.get("id") for a in (call_actions(module, data) or [])
                            if isinstance(a, dict)}
            except Exception:  # noqa: BLE001 - 取不到就按空处理
                declared = set()
            available = sorted(aid for aid in local_actions if aid in declared)
            if available:
                return {"available": available,
                        "note": "匿名模式已开启：仅显示本地操作", "error": False}
        return {"available": [], "note": reason, "error": True}
    with _credential_scopes(credential_type, data, "权限探测"):
        return call_capabilities(module, data)


def run_plugin_action(credential_type: str, action_id: str, params: dict, data: dict) -> dict:
    """执行插件的某个操作。"""
    module = get_module(credential_type)
    if module is None:
        # 无法判断局部性时按「会联网」处理。
        reason = anonymous.blocked_reason(data, credential_type)
        if reason:
            return {"ok": False, "error": reason}
        return {"ok": False, "error": _module_missing_error(credential_type)}
    # 局部性：整个插件不走代理，或该操作在模块的 LOCAL_ACTIONS 里时不拦截。
    local = (not plugin_uses_proxy(credential_type)
             or action_id in (getattr(module, "LOCAL_ACTIONS", ()) or ()))
    reason = anonymous.blocked_reason(data, credential_type, local=local)
    if reason:
        return {"ok": False, "error": reason}
    with _credential_scopes(credential_type, data, "操作"):
        return call_run_action(module, action_id, params, data)


def plugin_models(credential_type: str, data: dict, force: bool = False) -> list:
    """该插件对给定凭据可用的模型列表（可选能力）。

    ``force=True`` 表示**用户手动刷新**，透传给插件的 ``list_models``（穿透 24h 模型清单缓存）。
    """
    module = get_module(credential_type)
    if module is None:
        # 无法判断局部性时按「会联网」处理。
        reason = anonymous.blocked_reason(data, credential_type)
        if reason:
            _log.warning("匿名模式拦截模型列表请求：%s", reason)
        return []
    # 模型列表会联网；只有整个插件声明不走代理（USES_PROXY=False）时才是本地操作。
    reason = anonymous.blocked_reason(
        data, credential_type, local=not plugin_uses_proxy(credential_type))
    if reason:
        _log.warning("匿名模式拦截模型列表请求：%s", reason)
        return []
    with _credential_scopes(credential_type, data, "模型列表"):
        return call_list_models(module, data, force)


def stream_plugin_action(credential_type: str, action_id: str, params: dict, data: dict,
                         on_delta, on_progress=None, should_cancel=None) -> dict:
    """流式执行插件操作；插件未实现时回退为普通执行。

    注意：调用方（``api.stream_credential_action``）是在**新线程**里跑这个函数的，
    所以代理作用域必须在这里建立——设在调用线程里子线程读不到。

    两个可选回调：``on_progress(current, total, text)`` 进度、
    ``should_cancel()`` 取消查询（见 ``plugin_base.call_stream_action``）。
    """
    module = get_module(credential_type)
    if module is None:
        # 无法判断局部性时按「会联网」处理。
        reason = anonymous.blocked_reason(data, credential_type)
        if reason:
            return {"ok": False, "error": reason}
        return {"ok": False, "error": _module_missing_error(credential_type)}
    # 局部性：整个插件不走代理，或该操作在模块的 LOCAL_ACTIONS 里时不拦截。
    local = (not plugin_uses_proxy(credential_type)
             or action_id in (getattr(module, "LOCAL_ACTIONS", ()) or ()))
    reason = anonymous.blocked_reason(data, credential_type, local=local)
    if reason:
        return {"ok": False, "error": reason}
    with _credential_scopes(credential_type, data, "流式操作"):
        return call_stream_action(module, action_id, params, data, on_delta,
                                  on_progress, should_cancel)


def _build_plugin_list() -> list[dict]:
    """构造插件列表的静态部分（不含 credential_count，见 list_installed_plugins）。"""
    plugins = db.list_plugins()
    for p in plugins:
        p["category_icon"] = get_category_icon(p.get("category") or "")
        p["rel_path"] = _plugin_rel_path(p.get("plugin_path") or "")
    return plugins


def list_installed_plugins(*, sync: bool = True) -> list[dict]:
    """列出所有插件（含凭据数量）；默认先做一次目录扫描同步，使新放入的插件即时可见。

    ``sync=False`` 供已经同步过的调用方（如 CLI ``status``、MCP ``vault_list_plugins``）避免
    重复扫描与重复写库：复用 ``sync_plugins()`` 之后建立的列表缓存，每次返回逐条浅拷贝，
    调用方可以安全地就地补字段（``api.list_plugins`` 会加 icon_image / 把标记转 bool）。

    ``credential_count`` **不进缓存**：新增/删除凭据不经过 sync_plugins，缓存住会长期显示旧
    数字；它只是一条 GROUP BY（实测 ~0.01ms），每次现算。
    """
    global _plugin_list_cache
    if sync:
        sync_plugins()          # 内部已让列表缓存失效
    cache = _plugin_list_cache
    if cache is None:
        with _plugin_list_lock:
            if _plugin_list_cache is None:
                _plugin_list_cache = _build_plugin_list()
            cache = _plugin_list_cache
    counts = db.count_credentials_by_type()
    result = []
    for p in cache:
        record = dict(p)        # 浅拷贝：别把调用方补的字段写回缓存
        record["credential_count"] = counts.get(p["credential_type"], 0)
        result.append(record)
    return result
