"""Cloudflare Tunnel 凭据真实注册校验插件（plugins/cloud/ 类别下的独立子插件）。

Tunnel Secret 不是普通 HTTP API Key：先做本地格式校验（``account_tag`` 32 位十六进制、
``tunnel_id`` 标准 UUID、``tunnel_secret`` 为 Base64 编码的 32 字节密钥、可选 ``zone_id``
32 位十六进制），通过后临时生成 credentials JSON 与最小 ``config.yml``（仅 catch-all
``http_status:404`` ingress），调用本机 ``cloudflared`` 执行一次短时注册探测：

    cloudflared tunnel --no-autoupdate --config <config> --metrics 127.0.0.1:0 \
        run --credentials-file <creds> <tunnel_id>

判定口径（读取子进程 stdout/stderr 日志）：
- 出现 ``Registered tunnel connection`` → ``valid``（真实注册成功）；
- 出现明确的凭据 / 认证错误（``Invalid tunnel secret`` / ``Unauthorized`` /
  ``Failed to get tunnel`` / ``tunnel not found`` / 401 / 403 等）→ ``invalid``；
- 超时未出现结论、进程提前退出、启动失败、日志无明确结论 → ``error``；
- 成功后或超时 / 失败后立即终止子进程，并删除临时目录（含 credentials 文件）。

可执行文件：优先取凭据字段 ``cloudflared_path``（可选），留空从 ``PATH`` 查找
``cloudflared``；找不到时返回明确 ``error``，绝不静默判 ``valid``。

本插件通过本机 ``cloudflared`` 自行联网（不经过 Python HTTP 代理），故声明
``USES_PROXY = False``；它**不是离线校验插件**，且 manifest 声明 ``batch_verify=false``
（仅支持手动单条验证，避免批量验证自动建立隧道连接）。
仅从框架层 backend.plugin_sdk 复用通用工具。
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from backend.plugin_sdk import VerifyResult, guarded, mask_secret

NAME = "Cloudflare Tunnel"
USES_PROXY = False

# 短时探测窗口：cloudflared 启动 + 建立首条边缘连接通常数秒内完成；
# 未在窗口内看到成功 / 明确失败日志则按 error（无法确认）处理。
PROBE_TIMEOUT = 12.0
_MAX_LOG_LINES = 8

_ACCOUNT_TAG_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_TUNNEL_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TUNNEL_SECRET_RE = re.compile(r"^[A-Za-z0-9+/]{43}=$")
_SECRET_BYTES = 32

_SUCCESS_MARKER = "registered tunnel connection"
_INVALID_MARKERS = (
    "invalid tunnel secret",
    "unauthorized",
    "failed to get tunnel",
    "tunnel not found",
    "invalid tunnel credentials",
    "invalid credentials",
    "authentication error",
    "authentication failed",
    "invalid access token",
    "invalid token",
)
_HTTP_AUTH_RE = re.compile(
    r"(?:http|status(?:\s+code)?)\s*[:=]?\s*(?:401|403)\b"
    r"|\b(?:401|403)\s+(?:unauthorized|forbidden)\b",
    re.IGNORECASE,
)


def _field(data: dict, key: str) -> str:
    value = (data or {}).get(key)
    return "" if value is None else str(value).strip()


def _valid_tunnel_secret(secret: str) -> bool:
    if not _TUNNEL_SECRET_RE.fullmatch(secret):
        return False
    try:
        decoded = base64.b64decode(secret, validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(decoded) == _SECRET_BYTES


def _validate_fields(data) -> list[str]:
    if not data:
        return ["配置数据为空"]

    errors: list[str] = []
    account_tag = _field(data, "account_tag")
    if not account_tag:
        errors.append("Account Tag 不能为空")
    elif not _ACCOUNT_TAG_RE.fullmatch(account_tag):
        errors.append("Account Tag 应为 32 位十六进制字符")

    tunnel_id = _field(data, "tunnel_id")
    if not tunnel_id:
        errors.append("Tunnel ID 不能为空")
    elif not _TUNNEL_ID_RE.fullmatch(tunnel_id):
        errors.append("Tunnel ID 应为标准 UUID（8-4-4-4-12 位十六进制）")

    tunnel_secret = _field(data, "tunnel_secret")
    if not tunnel_secret:
        errors.append("Tunnel Secret 不能为空")
    elif not _valid_tunnel_secret(tunnel_secret):
        errors.append("Tunnel Secret 应为 Base64 编码的 32 字节密钥（通常为 44 个字符）")

    zone_id = _field(data, "zone_id")
    if zone_id and not _ACCOUNT_TAG_RE.fullmatch(zone_id):
        errors.append("Zone ID 应为 32 位十六进制字符")

    cloudflared_path = _field(data, "cloudflared_path")
    if cloudflared_path and any(ch in cloudflared_path for ch in ("\r", "\n", "\x00")):
        errors.append("cloudflared_path 不能包含换行或空字符")

    return errors


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    return _validate_fields(data)


def _resolve_executable(data: dict) -> tuple[str | None, str]:
    """返回 ``(可执行文件路径, 错误消息)``；找不到 / 不可执行时路径为 None。"""
    raw = _field(data, "cloudflared_path")
    if raw:
        path = os.path.expanduser(raw)
        if not os.path.isfile(path):
            return None, (
                f"未找到 cloudflared 可执行文件：{raw}（请检查 cloudflared_path 或安装 cloudflared）"
            )
        if os.name != "nt" and not os.access(path, os.X_OK):
            return None, f"未找到可执行的 cloudflared：{raw}（请检查文件可执行权限）"
        return path, ""
    found = shutil.which("cloudflared")
    if not found:
        return None, "未找到 cloudflared，请安装并加入 PATH，或配置 cloudflared_path"
    return found, ""


def _sanitize_line(line: str, secret: str) -> str:
    """单行化 + 截断，并把可能回显的 Tunnel Secret 脱敏。"""
    text = " ".join((line or "").split())
    if secret:
        text = text.replace(secret, mask_secret(secret))
    return text[:240]


def _tail(logs: list[str], secret: str) -> str:
    if not logs:
        return ""
    return _sanitize_line(" | ".join(logs[-2:]), secret)[:240]


def _looks_invalid(line: str) -> bool:
    lowered = (line or "").lower()
    if any(marker in lowered for marker in _INVALID_MARKERS):
        return True
    return bool(_HTTP_AUTH_RE.search(line or ""))


def _write_probe_files(tmpdir: str, account_tag: str, tunnel_id: str,
                       tunnel_secret: str) -> tuple[str, str]:
    """写 credentials JSON 与最小 ingress 配置（权限 600），返回 (creds, config)。"""
    creds_path = os.path.join(tmpdir, "credentials.json")
    config_path = os.path.join(tmpdir, "config.yml")
    creds = {
        "AccountTag": account_tag,
        "TunnelID": tunnel_id,
        "TunnelSecret": tunnel_secret,
    }
    with open(creds_path, "w", encoding="utf-8") as handle:
        json.dump(creds, handle)
    try:
        os.chmod(creds_path, 0o600)
    except OSError:
        pass
    config = (
        f"tunnel: {tunnel_id}\n"
        f"credentials-file: {json.dumps(creds_path)}\n"
        "ingress:\n"
        "  - service: http_status:404\n"
    )
    with open(config_path, "w", encoding="utf-8") as handle:
        handle.write(config)
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass
    return creds_path, config_path


def _build_command(exe: str, config_path: str, creds_path: str, tunnel_id: str) -> list[str]:
    return [
        exe,
        "tunnel",
        "--no-autoupdate",
        "--config",
        config_path,
        "--metrics",
        "127.0.0.1:0",
        "run",
        "--credentials-file",
        creds_path,
        tunnel_id,
    ]


def _spawn(cmd: list[str], cwd: str):
    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "cwd": cwd,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def _stop_process(proc) -> None:
    """先礼后兵地终止子进程（POSIX 杀进程组），最多等待数秒。"""
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except Exception:  # noqa: BLE001 - 进程可能已退出
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=3)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=2)
    except Exception:  # noqa: BLE001
        pass


def _probe_tunnel(exe: str, account_tag: str, tunnel_id: str, tunnel_secret: str) -> VerifyResult:
    tmpdir = tempfile.mkdtemp(prefix="keyrealm-cf-tunnel-")
    proc = None
    reader = None
    try:
        creds_path, config_path = _write_probe_files(
            tmpdir, account_tag, tunnel_id, tunnel_secret)
        cmd = _build_command(exe, config_path, creds_path, tunnel_id)
        try:
            proc = _spawn(cmd, tmpdir)
        except OSError as exc:
            return VerifyResult(
                status="error",
                message=f"无法启动 cloudflared：{type(exc).__name__}",
            )

        lines: queue.Queue = queue.Queue()
        logs: list[str] = []

        def _reader() -> None:
            try:
                stream = proc.stdout
                if stream is not None:
                    for line in stream:
                        lines.put(line.rstrip("\r\n"))
            except Exception:  # noqa: BLE001 - 管道关闭时静默结束
                pass
            finally:
                lines.put(None)

        reader = threading.Thread(target=_reader, name="cf-tunnel-probe", daemon=True)
        reader.start()

        timeout_s = max(0.1, float(PROBE_TIMEOUT))
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                tail = _tail(logs, tunnel_secret)
                message = (
                    f"无法确认 Tunnel 凭据：cloudflared 在 {timeout_s:g} 秒内未完成注册"
                    "（未看到 Registered tunnel connection 或明确认证错误）"
                )
                if tail:
                    message = f"{message}；最后日志：{tail}"
                return VerifyResult(status="error", message=message)
            try:
                line = lines.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                if proc.poll() is not None:
                    try:
                        line = lines.get(timeout=0.1)
                    except queue.Empty:
                        tail = _tail(logs, tunnel_secret)
                        message = (
                            f"无法确认 Tunnel 凭据：cloudflared 提前退出"
                            f"（退出码 {proc.returncode}），日志未给出明确结论"
                        )
                        if tail:
                            message = f"{message}；最后日志：{tail}"
                        return VerifyResult(status="error", message=message)
                else:
                    continue
            if line is None:
                try:
                    proc.wait(timeout=0.5)
                except Exception:  # noqa: BLE001
                    pass
                tail = _tail(logs, tunnel_secret)
                message = (
                    f"无法确认 Tunnel 凭据：cloudflared 已退出"
                    f"（退出码 {proc.poll()}），日志未给出明确结论"
                )
                if tail:
                    message = f"{message}；最后日志：{tail}"
                return VerifyResult(status="error", message=message)

            cleaned = _sanitize_line(line, tunnel_secret)
            if cleaned:
                logs.append(cleaned)
                if len(logs) > _MAX_LOG_LINES:
                    logs.pop(0)
            lowered = cleaned.lower()
            if _SUCCESS_MARKER in lowered:
                return VerifyResult(
                    status="valid",
                    message="Tunnel 凭据有效：cloudflared 已成功注册隧道连接",
                    account_info={"tunnel_id": tunnel_id},
                )
            if _looks_invalid(cleaned):
                message = "Tunnel 凭据无效：cloudflared 报告认证或凭据错误"
                if cleaned:
                    message = f"{message}（{cleaned[:180]}）"
                return VerifyResult(status="invalid", message=message)
    finally:
        if proc is not None:
            _stop_process(proc)
        if reader is not None:
            reader.join(timeout=2)
        if proc is not None and proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)


@guarded
def verify(data) -> VerifyResult:
    """真实注册校验：先校验格式，再用本机 cloudflared 做短时注册探测。"""
    data = data or {}
    errors = _validate_fields(data)
    if errors:
        return VerifyResult(
            status="invalid",
            message="凭据格式无效：" + "；".join(errors),
        )
    exe, error = _resolve_executable(data)
    if error:
        return VerifyResult(status="error", message=error)
    return _probe_tunnel(
        exe,
        _field(data, "account_tag"),
        _field(data, "tunnel_id"),
        _field(data, "tunnel_secret"),
    )


def get_display_summary(data) -> str:
    return NAME


# ── 可选操作：注册探测（真实调用 cloudflared，只做短时连接验证） ──

def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据包含三个必需字段时才提供）。"""
    data = data or {}
    if not all(_field(data, key) for key in ("account_tag", "tunnel_id", "tunnel_secret")):
        return []
    return [
        {
            "id": "probe",
            "name": "注册探测",
            "kind": "list",
            "group": "验证",
            "order": 10,
            "submit": "开始探测",
            "description": (
                "调用本机 cloudflared 短暂连接 Cloudflare 边缘并读取注册日志"
                "（真实联网校验，不会修改隧道配置或服务真实流量）"
            ),
            "columns": [
                {"key": "item", "label": "项目", "width": 160},
                {"key": "value", "label": "值"},
            ],
            "empty_text": "未获取到探测结果",
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作：注册探测（结果与 verify 同口径，不回显任何密钥）。"""
    if action_id != "probe":
        return {"ok": False, "error": "未知操作"}
    data = data or {}
    started = time.monotonic()
    try:
        result = verify(data)
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}
    elapsed = time.monotonic() - started
    labels = {
        "valid": "有效（已注册连接）",
        "invalid": "无效",
        "restricted": "受限",
        "error": "无法确认",
        "unknown": "未验证",
    }
    rows = [
        {"item": "结果", "value": labels.get(result.status, result.status)},
        {"item": "说明", "value": result.message},
        {"item": "Tunnel ID", "value": _field(data, "tunnel_id")},
        {"item": "耗时", "value": f"{elapsed:.1f} 秒"},
    ]
    return {"ok": True, "rows": rows, "total": len(rows)}
