"""FTP / FTPS 凭据：登录验证、目录浏览与文件下载。

支持普通 FTP、显式 FTPS（AUTH TLS）与隐式 FTPS（通常端口 990）。用户名留空时按匿名登录
（anonymous）；连接可走框架的全局代理 / 代理链。

操作（均为只读；仅在本地写入用户选择的目标文件）：
  - ``list_dir``  (list) 目录浏览：优先 MLSD（含类型 / 大小 / 修改时间），
    服务器不支持时回退 LIST（含类型 / 大小），再不行回退 NLST（逐条探测类型，
    有上限）。列表最多返回 500 行并下发 has_more。目录行不提供「下载」入口。
  - ``download`` (form) 下载单个文件：RETR 流式写入用户选择的路径
    （先写 ``.part`` 再原子替换，不把整文件读进内存）；``progress`` 类操作，
    按 256KB 或 0.2 秒节流上报进度，并支持协作式取消（取消 / 失败会清理 ``.part``）。

参考文档：https://docs.python.org/3/library/ftplib.html
"""
from __future__ import annotations

import ftplib
import os
import re
import socket
import ssl
import time

from backend.plugin_sdk import VerifyResult, guarded, log, mask_secret
from remote_common import ftp_client, port, text, timeout, truthy

NAME = "FTP"
DEFAULT_PORT = 21
DEFAULT_TIMEOUT = 15.0

# 下载进度节流：攒够 256 KiB 或过了 0.2 秒才回调一次，避免逐 64KB 块推送。
_PROGRESS_STEP = 256 * 1024
_PROGRESS_INTERVAL = 0.2

# 文件名 / 目录名里出现这些字符会被拒绝：FTP 命令按行分隔，允许 CR/LF 会变成命令注入。
_BAD_PATH_CHARS = ("\r", "\n", "\x00")


def _tls_mode(data: dict) -> str:
    value = text(data, "tls").lower()
    return value if value in ("none", "explicit", "implicit") else "none"


def _clean_path(raw, default: str = "/") -> str:
    """取用户给的远端路径；含换行等控制字符时直接拒绝。"""
    value = str(raw or "").strip() or default
    if any(ch in value for ch in _BAD_PATH_CHARS):
        raise ValueError("路径包含非法字符")
    return value


def _join_path(base: str, name: str) -> str:
    if name.startswith("/"):
        return name
    if base in ("", "/"):
        return "/" + name
    return base.rstrip("/") + "/" + name


def _format_modify(raw) -> str:
    """MLSD 的 modify 是 UTC 的 YYYYMMDDHHMMSS，转成可读时间。"""
    value = str(raw or "").strip()
    if len(value) >= 14 and value[:14].isdigit():
        return (f"{value[0:4]}-{value[4:6]}-{value[6:8]} "
                f"{value[8:10]}:{value[10:12]}:{value[12:14]}")
    return value


def _open_ftp(data: dict):
    """连接并登录 FTP，返回已登录的客户端；失败时抛出原始异常。"""
    host = text(data, "host")
    port_number = port(data, DEFAULT_PORT)
    username = text(data, "username") or "anonymous"
    password = str(data.get("password") or "")
    tls_mode = _tls_mode(data)
    timeout_seconds = timeout(data, DEFAULT_TIMEOUT)

    ftp = ftp_client(tls_mode, timeout_seconds)
    try:
        ftp.connect(host, port_number)
        ftp.set_pasv(truthy(data.get("passive", True)))
        ftp.login(username, password)
        if tls_mode != "none":
            # 强制数据通道也走 TLS（PROT P）；否则 FTPS 只加密控制连接，目录/下载会明文或被拒。
            ftp.prot_p()
    except Exception:
        _close_ftp(ftp)
        raise
    return ftp


def _close_ftp(ftp) -> None:
    try:
        ftp.quit()
        return
    except Exception:  # noqa: BLE001 - 关闭阶段无需细分异常
        pass
    try:
        ftp.close()
    except Exception:  # noqa: BLE001
        pass


def _error_text(exc: Exception, timeout_seconds: float) -> str:
    """把连接 / 命令异常翻成可操作的中文提示（绝不回显密码）。"""
    if isinstance(exc, ftplib.error_perm):
        message = str(exc)
        if message.startswith("530"):
            return "FTP 登录失败：用户名或密码错误"
        return f"FTP 命令被拒绝：{message}"
    if isinstance(exc, socket.timeout):
        return f"连接超时（{int(timeout_seconds)} 秒）"
    if isinstance(exc, ssl.SSLError):
        return f"TLS 握手失败：{exc}"
    if isinstance(exc, ValueError):
        return str(exc)
    if isinstance(exc, (ftplib.Error, OSError)):
        return f"连接失败：{exc or type(exc).__name__}"
    return f"操作失败：{type(exc).__name__}"


def validate(data):
    errors = []
    if not text(data, "host"):
        errors.append("主机不能为空")
    if not port(data, DEFAULT_PORT):
        errors.append("端口必须是 1–65535 的整数")
    if text(data, "tls") and _tls_mode(data) != text(data, "tls").lower():
        errors.append("TLS 方式只能是 none / explicit / implicit")
    raw_timeout = text(data, "timeout")
    if raw_timeout:
        try:
            value = float(raw_timeout)
        except ValueError:
            errors.append("超时必须是数字")
        else:
            if not (1 <= value <= 300):
                errors.append("超时需在 1–300 秒之间")
    return errors


@guarded
def verify(data):
    data = data or {}
    errors = validate(data)
    if errors:
        return VerifyResult(status="invalid", message="；".join(errors))

    host = text(data, "host")
    port_number = port(data, DEFAULT_PORT)
    username = text(data, "username") or "anonymous"
    password = str(data.get("password") or "")
    tls_mode = _tls_mode(data)
    tls_label = {"explicit": "FTPS（显式）", "implicit": "FTPS（隐式）"}.get(tls_mode, "FTP")
    timeout_seconds = timeout(data, DEFAULT_TIMEOUT)

    ftp = ftp_client(tls_mode, timeout_seconds)
    welcome = ""
    try:
        welcome = ftp.connect(host, port_number)
        ftp.set_pasv(truthy(data.get("passive", True)))
        ftp.login(username, password)
        server = (welcome or "").splitlines()[0][:200] if welcome else "FTP"
        log(f"FTP 登录成功 user={mask_secret(username)} host={host}:{port_number} tls={tls_mode}")
        return VerifyResult(
            status="valid",
            message=f"{tls_label} 登录成功",
            account_info={"user": username, "server": server},
        )
    except ftplib.error_perm as exc:
        message = str(exc)
        log(f"FTP 登录被拒绝 user={mask_secret(username)} host={host}:{port_number}")
        if message.startswith("530"):
            return VerifyResult(status="invalid", message="FTP 登录失败：用户名或密码错误")
        return VerifyResult(status="error", message=f"FTP 命令被拒绝：{message}")
    except ssl.SSLError as exc:
        return VerifyResult(status="error", message=f"TLS 握手失败：{exc}")
    except socket.timeout:
        return VerifyResult(status="error", message="连接超时")
    except (ftplib.Error, OSError, ValueError) as exc:
        return VerifyResult(status="error", message=f"连接失败：{exc or type(exc).__name__}")
    finally:
        _close_ftp(ftp)


def get_display_summary(data):
    data = data or {}
    host = text(data, "host")
    if not host:
        return ""
    user = text(data, "username") or "anonymous"
    return f"{user}@{host}:{port(data, DEFAULT_PORT) or DEFAULT_PORT}"


# ── 可选操作：目录浏览 / 下载（只读）─────────────────────

def actions(data: dict) -> list[dict]:
    """声明操作；没有主机时无操作可做。"""
    data = data or {}
    if not text(data, "host"):
        return []
    return [
        {
            "id": "list_dir",
            "name": "目录浏览",
            "kind": "list",
            "group": "文件",
            "order": 10,
            "description": "优先用 MLSD 列出类型 / 大小 / 修改时间；不支持时回退 LIST / NLST。",
            "submit": "浏览",
            "columns": [
                {"key": "name", "label": "名称"},
                {"key": "type", "label": "类型", "width": 80, "type": "tag"},
                {"key": "size", "label": "大小", "width": 100, "type": "number"},
                {"key": "modified", "label": "修改时间", "width": 160},
            ],
            "row_actions": [
                {"id": "download", "label": "下载", "params": {"path": "$row.path"}},
            ],
            "empty_text": "该目录是空的",
            "fields": [
                {"key": "path", "label": "目录", "type": "text", "default": "/",
                 "placeholder": "/ 或 /pub"},
            ],
        },
        {
            "id": "download",
            "name": "下载文件",
            "kind": "form",
            "group": "文件",
            "order": 20,
            "description": "从 FTP 服务器下载单个文件（弹「另存为」；从目录列表右键「下载」进入会自动填好）",
            "submit": "下载",
            "progress": True,
            "fields": [
                {"key": "path", "label": "文件路径", "type": "text", "required": True,
                 "placeholder": "/pub/file.txt"},
            ],
            "save_to": {"key": "save_path", "default_name": "$row.name"},
        },
    ]


def _mlsd_rows(ftp, path: str) -> tuple[list[dict], bool]:
    rows: list[dict] = []
    truncated = False
    for name, facts in ftp.mlsd(path):
        if name in (".", ".."):
            continue
        if len(rows) >= _LIST_MAX_ROWS:
            truncated = True
            break
        kind = str(facts.get("type") or "").lower()
        if kind in ("cdir", "pdir"):
            continue
        full = _join_path(path, name)
        if kind == "dir":
            rows.append({"name": name, "type": "文件夹", "size": "", "modified": ""})
            continue
        size = facts.get("size") or ""
        rows.append({
            "name": name,
            "type": "文件" if kind in ("", "file") else "其他",
            "size": int(size) if str(size).isdigit() else size,
            "modified": _format_modify(facts.get("modify")),
            # path 只给文件行：目录行没有下载动作
            "path": full,
        })
    return rows, truncated


_LIST_MAX_ROWS = 500
_NLST_MAX_ROWS = 500
_NLST_SIZE_PROBES = 50

_UNIX_LIST_RE = re.compile(
    r"^(?P<perm>[-dl])[rwxStTs-]{9}\s+\S+\s+\S+\s+\S+\s+"
    r"(?P<size>\d+)\s+\S+\s+\d+\s+[\d:]+\s+(?P<name>.+)$")
_DOS_LIST_RE = re.compile(
    r"^\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}(?:AM|PM)?\s+"
    r"(?P<size><DIR>|\d+)\s+(?P<name>.+)$", re.IGNORECASE)


def _list_rows(ftp, path: str) -> tuple[list[dict], bool]:
    """LIST 回退：一次拿全类型 / 大小，避免 NLST 逐条 SIZE 在大目录上卡几十秒。"""
    lines: list[str] = []
    ftp.retrlines(f"LIST {_clean_path(path, '/')}", lines.append)
    rows: list[dict] = []
    for line in lines[:_LIST_MAX_ROWS]:
        raw = str(line or "").rstrip()
        match = _UNIX_LIST_RE.match(raw)
        if match:
            name = match.group("name")
            if " -> " in name:
                name = name.split(" -> ", 1)[0]
            if name in (".", ".."):
                continue
            is_dir = match.group("perm") == "d"
            size = match.group("size")
        else:
            match = _DOS_LIST_RE.match(raw)
            if not match:
                continue
            name = match.group("name").strip()
            if name in (".", ".."):
                continue
            is_dir = match.group("size").upper() == "<DIR>"
            size = match.group("size")
        if not name:
            continue
        if is_dir:
            rows.append({"name": name, "type": "文件夹", "size": "", "modified": ""})
        else:
            rows.append({"name": name, "type": "文件",
                         "size": int(size) if str(size).isdigit() else "",
                         "modified": "", "path": _join_path(path, name)})
    if not rows and lines:
        raise ftplib.error_temp("LIST 无法解析")
    return rows, len(lines) > _LIST_MAX_ROWS


def _nlst_entry_kind(ftp, full: str, base: str) -> tuple[str, object]:
    """在只有 NLST 的服务器上判定一项是文件还是目录。

    ``SIZE`` 对普通文件返回字节数、对目录通常回 550。SIZE 不被支持或结果拿不准时
    返回 ``("unknown", "")``——调用方据此**不提供下载入口**，避免对目录发 RETR 拿到 550。
    """
    try:
        size = ftp.size(full)
    except ftplib.error_perm as exc:
        if str(exc).startswith("550"):
            try:
                ftp.cwd(full)
            except ftplib.Error:
                return "unknown", ""
            try:
                ftp.cwd(base or "/")
            except ftplib.Error:
                pass
            return "dir", ""
        return "unknown", ""
    except (ftplib.Error, OSError):
        return "unknown", ""
    if isinstance(size, int) and size >= 0:
        return "file", size
    return "unknown", ""


def _nlst_rows(ftp, path: str) -> tuple[list[dict], bool]:
    rows: list[dict] = []
    all_entries = list(ftp.nlst(path))
    truncated = len(all_entries) > _NLST_MAX_ROWS
    entries = all_entries[:_NLST_MAX_ROWS]
    probe_count = 0
    for raw in entries:
        entry = str(raw or "").strip()
        if not entry:
            continue
        trailing_slash = entry.endswith("/")
        name = entry.rstrip("/").rsplit("/", 1)[-1]
        if not name or name in (".", ".."):
            continue
        if trailing_slash:
            rows.append({"name": name, "type": "文件夹", "size": "", "modified": ""})
            continue
        full = entry if entry.startswith("/") else _join_path(path, entry)
        if probe_count >= _NLST_SIZE_PROBES:
            rows.append({"name": name, "type": "未知", "size": "", "modified": ""})
            continue
        probe_count += 1
        kind, size = _nlst_entry_kind(ftp, full, path)
        if kind == "file":
            rows.append({"name": name, "type": "文件", "size": size,
                         "modified": "", "path": full})
        elif kind == "dir":
            # 目录行不带 path：前端据此不渲染「下载」row_action，双击也不会下载。
            rows.append({"name": name, "type": "文件夹", "size": "", "modified": ""})
        else:
            # 无法确认是文件：不提供下载，避免对目录误发 RETR。
            rows.append({"name": name, "type": "未知", "size": "", "modified": ""})
    return rows, truncated


def _run_list_dir(params: dict, data: dict) -> dict:
    path = _clean_path(params.get("path"), "/")
    timeout_seconds = timeout(data, DEFAULT_TIMEOUT)
    try:
        ftp = _open_ftp(data)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _error_text(exc, timeout_seconds)}
    try:
        truncated = False
        try:
            rows, truncated = _mlsd_rows(ftp, path)
        except (ftplib.Error, OSError):
            # 老服务器不实现 MLSD（常见 500/502）。先试 LIST（一次拿全类型/大小），
            # 再不行才回退 NLST（逐条 SIZE 有探测上限）。
            try:
                rows, truncated = _list_rows(ftp, path)
            except (ftplib.Error, OSError, ValueError):
                try:
                    rows, truncated = _nlst_rows(ftp, path)
                except Exception as exc:  # noqa: BLE001
                    return {"ok": False, "error": _error_text(exc, timeout_seconds)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": _error_text(exc, timeout_seconds)}
        rows.sort(key=lambda row: (0 if row.get("type") == "文件夹" else 1,
                                   str(row.get("name", "")).lower()))
        return {"ok": True, "rows": rows, "total": len(rows), "has_more": truncated}
    finally:
        _close_ftp(ftp)


class _DownloadCancelled(Exception):
    """用户触发了协作式取消。"""


class _LocalWriteError(Exception):
    """本地磁盘写入 / 替换失败；与网络错误分开提示。"""


def _close_quietly(handle) -> None:
    if handle is None:
        return
    try:
        handle.close()
    except Exception:  # noqa: BLE001 - 关闭阶段无需细分异常
        pass


def _remove_part(tmp: str) -> None:
    try:
        os.remove(tmp)
    except OSError:
        pass


def _local_error(exc) -> str:
    detail = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
    return f"本地写入失败：{detail}"


def _run_download(params: dict, data: dict, on_progress=None, should_cancel=None) -> dict:
    remote = _clean_path(params.get("path"), "")
    if not remote:
        return {"ok": False, "error": "未指定要下载的文件路径"}
    if remote.endswith("/"):
        return {"ok": False, "error": "该路径是目录，请选择具体文件"}
    target = str(params.get("save_path") or "").strip()
    if not target:
        return {"ok": False, "error": "未选择保存路径"}

    timeout_seconds = timeout(data, DEFAULT_TIMEOUT)
    try:
        ftp = _open_ftp(data)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _error_text(exc, timeout_seconds)}

    tmp = target + ".part"
    handle = None
    try:
        try:
            handle = open(tmp, "wb")
        except ValueError:
            # 路径里含 NUL 等非法字符时 open 抛 ValueError（不是 OSError）。
            return {"ok": False, "error": "本地写入失败：保存路径包含非法字符"}
        except OSError as exc:
            detail = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
            return {"ok": False, "error": f"本地写入失败：无法创建 {tmp}（{detail}）"}

        # SIZE 只是为了让进度条有总量；服务器不支持时 total=0（前端只显示已完成量）。
        total = 0
        try:
            size = ftp.size(remote)
        except Exception:  # noqa: BLE001
            size = None
        if isinstance(size, int) and size >= 0:
            total = size

        written = 0
        reported = 0
        last = time.monotonic()

        def _report() -> None:
            if on_progress is None:
                return
            try:
                on_progress(written, total, "下载中")
            except Exception:  # noqa: BLE001 - 进度是尽力而为，推送失败不影响下载
                pass

        def _write(chunk: bytes) -> None:
            nonlocal written, reported, last
            if should_cancel and should_cancel():
                raise _DownloadCancelled()
            try:
                handle.write(chunk)
            except (OSError, ValueError) as exc:
                raise _LocalWriteError(_local_error(exc)) from exc
            written += len(chunk)
            now = time.monotonic()
            # 节流：攒够 256 KiB 或过了 0.2 秒才回调一次（不按 64KB 块逐次推送）
            if written - reported >= _PROGRESS_STEP or now - last >= _PROGRESS_INTERVAL:
                reported, last = written, now
                _report()

        try:
            # retrbinary 以 TYPE I 逐块回调，文件不会整份读进内存。
            ftp.retrbinary(f"RETR {remote}", _write, blocksize=65536)
        except _DownloadCancelled:
            _close_quietly(handle)
            handle = None
            _remove_part(tmp)
            return {"ok": False, "error": "下载已取消"}
        except _LocalWriteError as exc:
            _close_quietly(handle)
            handle = None
            _remove_part(tmp)
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 远端命令 / 连接错误
            _close_quietly(handle)
            handle = None
            _remove_part(tmp)
            return {"ok": False, "error": _error_text(exc, timeout_seconds)}

        if written != reported:
            # 不足一个节流阈值的小文件也补报终值，别让进度条停在 0。
            _report()

        try:
            handle.close()
            handle = None
        except OSError as exc:
            handle = None
            _remove_part(tmp)
            return {"ok": False, "error": _local_error(exc)}

        try:
            os.replace(tmp, target)          # 同目录替换是原子的
        except OSError as exc:
            # 已完成的数据保留在 .part，绝不因为替换失败就删掉用户的下载结果。
            return {
                "ok": False,
                "error": (f"{_local_error(exc)}；无法替换目标文件 {target}，"
                          f"已完成的临时文件保留在 {tmp}"),
            }
        log(f"FTP 下载完成 host={text(data, 'host')} file={remote}")
        return {"ok": True, "output": f"已保存到 {target}"}
    finally:
        _close_quietly(handle)
        _close_ftp(ftp)


def _safe_download(params: dict, data: dict, on_progress=None, should_cancel=None) -> dict:
    """下载边界兜底：把本地校验 / 未预期异常翻成 ``ok: False``。"""
    try:
        return _run_download(params, data, on_progress=on_progress,
                             should_cancel=should_cancel)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def stream_action(action_id: str, params: dict, data: dict, on_delta,
                  on_progress=None, should_cancel=None) -> dict:
    """``progress`` 类操作的流式入口：下载时透传进度 / 取消钩子。"""
    if action_id == "download":
        return _safe_download(params or {}, data or {},
                              on_progress=on_progress, should_cancel=should_cancel)
    return run_action(action_id, params, data)


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读文件操作；任何异常都在边界内转成 ``ok: False``。"""
    params = params or {}
    data = data or {}
    try:
        if action_id == "list_dir":
            return _run_list_dir(params, data)
        if action_id == "download":
            return _safe_download(params, data)
        return {"ok": False, "error": "未知操作"}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}
