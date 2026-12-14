"""Telnet 凭据：TCP 连通性 + 尽力而为的登录验证。

Telnet 没有统一认证协议，提示符与成功标志因设备而异。本插件只在填写了用户名 / 密码时
尝试一次文本登录：匹配常见的 login / password 提示，检测明确的失败关键字；结果仅为
「尽力而为」，不保证覆盖所有网络设备。

可选操作 ``banner``（只读）：连接后发送一次回车并读取初始 banner，**不尝试登录**。
"""
from __future__ import annotations

import re
import socket

from backend.plugin_sdk import VerifyResult, guarded, log, mask_secret
from remote_common import (open_socket, port, printable, readable_text, recv_idle,
                           recv_until, text, timeout)

NAME = "Telnet"
DEFAULT_PORT = 23
DEFAULT_TIMEOUT = 10.0

_LOGIN_RE = re.compile(r"(?i)(?:login|username|user\s*name|账号|用户名)\s*[:：]\s*")
_PASSWORD_RE = re.compile(r"(?i)(?:password|passwd|口令|密码)\s*[:：]\s*")
_FAIL_RE = re.compile(
    r"(?i)(incorrect|invalid|failed|denied|bad password|authentication failed|"
    r"登录失败|密码错误|认证失败|拒绝)"
)
_PROMPT_RE = re.compile(r"(?m)[$#>%]\s*$")
_WELCOME_RE = re.compile(r"(?i)(welcome|last login|success|登录成功)")


def validate(data):
    errors = []
    if not text(data, "host"):
        errors.append("主机不能为空")
    if not port(data, DEFAULT_PORT):
        errors.append("端口必须是 1–65535 的整数")
    if not text(data, "username"):
        errors.append("用户名不能为空")
    if not str((data or {}).get("password") or ""):
        errors.append("密码不能为空")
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
    username = text(data, "username")
    password = str(data.get("password") or "")
    timeout_seconds = timeout(data, DEFAULT_TIMEOUT)
    sock = None
    try:
        sock = open_socket(host, port_number, timeout_seconds)
        sock.settimeout(timeout_seconds)
        initial, login_prompted = recv_until(
            sock, _LOGIN_RE, min(3.0, timeout_seconds),
        )
        banner = printable(initial)

        if not login_prompted:
            # 部分设备先要求按回车（Press any key）才显示登录提示。
            try:
                sock.sendall(b"\r\n")
            except OSError:
                pass
            extra, login_prompted = recv_until(sock, _LOGIN_RE, timeout_seconds)
            initial += extra
            banner = printable(initial)
        if not login_prompted:
            return VerifyResult(
                status="error",
                message="已连接，但未检测到登录提示，无法验证凭据",
                account_info={"user": username, "server": banner or "Telnet"},
            )

        sock.sendall((username + "\r\n").encode("utf-8", "replace"))
        pwd_raw, pwd_prompted = recv_until(sock, _PASSWORD_RE, timeout_seconds)
        if not pwd_prompted:
            shown = printable(pwd_raw)
            if _FAIL_RE.search(shown):
                return VerifyResult(status="invalid", message="Telnet 登录失败")
            return VerifyResult(
                status="error",
                message="已提交用户名，但未检测到密码提示，无法判断登录结果",
                account_info={"user": username, "server": banner or "Telnet"},
            )

        sock.sendall((password + "\r\n").encode("utf-8", "replace"))
        after = recv_idle(sock, min(1.0, timeout_seconds))
        shown = printable(after)
        if _FAIL_RE.search(shown):
            log(f"Telnet 登录失败 user={mask_secret(username)} host={host}:{port_number}")
            return VerifyResult(status="invalid", message="Telnet 登录失败（服务端拒绝凭据）")
        if _PROMPT_RE.search(shown) or _WELCOME_RE.search(shown):
            return VerifyResult(
                status="valid",
                message="Telnet 登录成功",
                account_info={"user": username, "server": banner or "Telnet"},
            )
        return VerifyResult(
            status="error",
            message="已提交凭据，但服务端未返回可判定的登录结果",
            account_info={"user": username, "server": banner or "Telnet"},
        )
    except socket.timeout:
        return VerifyResult(status="error", message="连接超时")
    except (OSError, ValueError) as exc:
        return VerifyResult(status="error", message=f"连接失败：{exc or type(exc).__name__}")
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def get_display_summary(data):
    data = data or {}
    host = text(data, "host")
    if not host:
        return ""
    user = text(data, "username")
    prefix = f"{user}@" if user else ""
    return f"{prefix}{host}:{port(data, DEFAULT_PORT) or DEFAULT_PORT}"


# ── 可选操作：读取初始 Banner（只读，不登录）────────────────

def actions(data: dict) -> list[dict]:
    """声明操作；只有填了主机才值得连一次。"""
    data = data or {}
    if not text(data, "host"):
        return []
    return [
        {
            "id": "banner",
            "name": "Banner",
            "kind": "form",
            "group": "查看",
            "order": 10,
            "description": "连接后发送一次回车并读取初始 banner，不尝试登录。",
            "submit": "读取",
            "fields": [],
        },
    ]


def _banner_text(raw: bytes) -> str:
    """去掉 Telnet / ANSI 控制序列，保留可读的多行文本。"""
    value = readable_text(raw)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in value)
    lines = [line.rstrip() for line in value.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip()


def _run_banner(data: dict) -> dict:
    host = text(data, "host")
    if not host:
        return {"ok": False, "error": "主机不能为空"}
    port_number = port(data, DEFAULT_PORT)
    if not port_number:
        return {"ok": False, "error": "端口必须是 1–65535 的整数"}
    timeout_seconds = timeout(data, DEFAULT_TIMEOUT)
    sock = None
    try:
        sock = open_socket(host, port_number, timeout_seconds)
        sock.settimeout(timeout_seconds)
        # 部分设备要收到回车才吐出欢迎语；只发这一行，不提交任何凭据。
        try:
            sock.sendall(b"\r\n")
        except OSError:
            pass
        raw = recv_idle(sock, min(2.0, timeout_seconds))
        shown = _banner_text(raw)
        if not shown:
            return {"ok": True, "output": "已连接，但未收到任何 banner 数据"}
        if len(shown) > 2000:
            shown = shown[:2000] + "\n…（已截断）"
        return {"ok": True, "output": shown}
    except socket.timeout:
        return {"ok": False, "error": f"连接超时（{int(timeout_seconds)} 秒）"}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"连接失败：{exc or type(exc).__name__}"}
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作；未知 id 返回统一错误。"""
    if action_id == "banner":
        return _run_banner(data or {})
    return {"ok": False, "error": "未知操作"}
