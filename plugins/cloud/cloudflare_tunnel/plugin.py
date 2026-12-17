"""Cloudflare Tunnel 凭据原生边缘注册握手校验插件（plugins/cloud/ 类别下的独立子插件）。

Tunnel Secret 不是普通 HTTP API Key：先做本地格式校验（``account_tag`` 32 位十六进制、
``tunnel_id`` 标准 UUID、``tunnel_secret`` 为 Base64 编码的 32 字节密钥、可选 ``zone_id``
32 位十六进制），通过后**不依赖任何外部二进制**，由本插件直接对 Cloudflare 边缘做一次
短时注册握手（协议复现见同目录 ``cloudflared_protocol.py``）：

1. TLS 直连 ``region1/2.argotunnel.com:7844``（SNI ``h2.cftunnel.com``）；
2. 扮演 HTTP/2 服务端，等边缘打开 control-stream；
3. 在控制流上以 Cap'n Proto RPC 调 ``registerConnection``（带上 TunnelAuth）；
4. 边缘应答 ``ConnectionResponse{error | connectionDetails}``：
   - ``connectionDetails``（含机房代码）→ ``valid``（等价 cloudflared 日志里的
     ``Registered tunnel connection``）；
   - ``error`` / RPC 异常（如 ``Failed to get tunnel`` / ``Invalid tunnel secret``）
     → ``invalid``；
   - 连不上、超时、协议解析失败 → ``error``（不把网络问题当成凭据无效）。

握手成功 / 失败后立即断开（发 GOAWAY 并关闭连接），不建立任何真实隧道流量；
探测全程约 1-2 秒。密钥只出现在注册报文里，日志与错误信息统一脱敏。

出网经框架代理设置（``plugin_sdk.proxy()``，SOCKS/HTTP 均支持）；manifest 声明
``batch_verify=false``（仅支持手动单条验证，避免批量验证自动建立边缘连接）。
仅从框架层 backend.plugin_sdk 复用通用工具。
"""
from __future__ import annotations

import re
import time

from backend.plugin_sdk import VerifyResult, guarded, mask_secret

import cloudflared_protocol  # 同目录协议模块（框架会把插件目录插进 sys.path）

NAME = "Cloudflare Tunnel"

# 单次探测窗口：TLS + HTTP/2 握手 + 注册 RPC 实测约 1-2 秒，留足余量。
PROBE_TIMEOUT = 20.0

_ACCOUNT_TAG_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_TUNNEL_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TUNNEL_SECRET_RE = re.compile(r"^[A-Za-z0-9+/]{43}=$")
_SECRET_BYTES = 32

# 边缘拒绝原因里明确指向「凭据无效」的片段（其余拒绝原因同样按 invalid 处理：
# 边缘只有在 auth 通过校验后才可能返回 connectionDetails，任何拒绝都意味着这组
# account_tag / tunnel_id / tunnel_secret 组合无法注册）。
_REJECTED_HINT = "边缘拒绝注册"


def _field(data: dict, key: str) -> str:
    value = (data or {}).get(key)
    return "" if value is None else str(value).strip()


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

    return errors


def _valid_tunnel_secret(secret: str) -> bool:
    if not _TUNNEL_SECRET_RE.fullmatch(secret):
        return False
    import base64
    import binascii

    try:
        decoded = base64.b64decode(secret, validate=True)
    except (binascii.Error, ValueError):
        return False
    return len(decoded) == _SECRET_BYTES


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    return _validate_fields(data)


def _mask_detail(detail: str, tunnel_secret: str) -> str:
    """边缘返回的拒绝原因里可能回显凭据片段，统一脱敏。"""
    text = detail or ""
    if tunnel_secret:
        masked = mask_secret(tunnel_secret)
        for needle in (tunnel_secret, tunnel_secret.rstrip("=")):
            if needle:
                text = text.replace(needle, masked)
    return text[:240]


def _map_outcome(outcome: dict, tunnel_id: str, tunnel_secret: str) -> VerifyResult:
    kind = outcome.get("kind")
    if kind == "registered":
        location = str(outcome.get("location") or "")
        info = {"tunnel_id": tunnel_id}
        if location:
            info["edge_location"] = location
        message = "Tunnel 凭据有效：已在 Cloudflare 边缘完成注册握手"
        if location:
            message += f"（接入点 {location}）"
        return VerifyResult(status="valid", message=message, account_info=info)
    if kind == "rejected":
        detail = _mask_detail(outcome.get("detail") or _REJECTED_HINT, tunnel_secret)
        return VerifyResult(
            status="invalid",
            message=f"Tunnel 凭据无效：{detail}" if detail else "Tunnel 凭据无效：边缘拒绝注册",
        )
    detail = _mask_detail(outcome.get("detail") or "未知原因", tunnel_secret)
    return VerifyResult(
        status="error",
        message=f"无法确认 Tunnel 凭据：{detail}",
    )


def _probe(data: dict) -> VerifyResult:
    from backend.plugin_sdk import proxy as sdk_proxy

    tunnel_secret = _field(data, "tunnel_secret")
    outcome = cloudflared_protocol.probe_registration(
        _field(data, "account_tag"),
        _field(data, "tunnel_id"),
        tunnel_secret,
        timeout_s=PROBE_TIMEOUT,
        proxy_url=sdk_proxy(),
        verify_tls=True,
    )
    return _map_outcome(outcome, _field(data, "tunnel_id"), tunnel_secret)


@guarded
def verify(data) -> VerifyResult:
    """真实注册握手校验：先校验格式，再直连 Cloudflare 边缘完成一次注册探测。"""
    data = data or {}
    errors = _validate_fields(data)
    if errors:
        return VerifyResult(
            status="invalid",
            message="凭据格式无效：" + "；".join(errors),
        )
    try:
        return _probe(data)
    except Exception as exc:  # noqa: BLE001 - 探测边界兜底（guarded 外再保险）
        return VerifyResult(
            status="error",
            message=f"无法确认 Tunnel 凭据：探测异常（{type(exc).__name__}）",
        )


def get_display_summary(data) -> str:
    return NAME


# ── 可选操作：注册探测（与 verify 同口径，短时边缘握手） ──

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
                "直连 Cloudflare 边缘完成一次短时注册握手并读取结果"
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
        "valid": "有效（边缘已接受注册）",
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
