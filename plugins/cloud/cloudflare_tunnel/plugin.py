"""Cloudflare Tunnel 凭据离线格式校验插件（plugins/cloud/ 类别下的独立子插件）。

Tunnel Secret **不是**普通 HTTP API Key：真实可用性需要 ``cloudflared tunnel run``
使用该 Secret 注册并维持一条隧道连接，这会产生真实的隧道连接副作用。本插件因此
**不发起任何网络请求、不调用 cloudflared**，只做本地格式校验：

- ``account_tag``：32 位十六进制；
- ``tunnel_id``：标准 UUID（8-4-4-4-12 十六进制）；
- ``tunnel_secret``：标准 Base64（44 字符，以 ``=`` 结尾）且解码后恰为 32 字节；
- ``zone_id``（可选）：填写时为 32 位十六进制。

格式不合法判 ``invalid``；格式合法时如实返回 ``unknown``（界面显示「未验证」），
明确说明「离线校验、未连接 Cloudflare」，绝不声称密钥已通过服务端验证。

本插件完全离线：声明 ``USES_PROXY = False`` 与 ``LOCAL_VERIFY = True``。
仅从框架层 backend.plugin_sdk 复用通用工具。
"""
from __future__ import annotations

import base64
import binascii
import re

from backend.plugin_sdk import VerifyResult, guarded

NAME = "Cloudflare Tunnel"
USES_PROXY = False
LOCAL_VERIFY = True

_ACCOUNT_TAG_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_TUNNEL_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TUNNEL_SECRET_RE = re.compile(r"^[A-Za-z0-9+/]{43}=$")
_SECRET_BYTES = 32

_OFFLINE_MESSAGE = (
    "格式校验通过（离线校验，未连接 Cloudflare，未验证 Tunnel Secret 真实性；"
    "真实可用性需 cloudflared tunnel run 才能确认）"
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

    return errors


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    return _validate_fields(data)


@guarded
def verify(data) -> VerifyResult:
    """本地格式校验：格式错误判 invalid；格式通过如实返回 unknown（未联网验证）。"""
    errors = _validate_fields(data)
    if errors:
        return VerifyResult(
            status="invalid",
            message="凭据格式无效：" + "；".join(errors),
        )
    return VerifyResult(status="unknown", message=_OFFLINE_MESSAGE)


def get_display_summary(data) -> str:
    return NAME
