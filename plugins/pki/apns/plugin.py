"""Apple APNs 令牌鉴权 AuthKey（.p8）本地校验插件（plugins/pki/ 类别下的独立子插件）。

参考文档：https://developer.apple.com/documentation/usernotifications/establishing-a-token-based-connection-to-apns

APNs 的令牌鉴权（token-based authentication）用 Apple 开发者后台生成的 `.p8` 私钥
（``AuthKey_<KEYID>.p8``）本地签发 ES256 JWT：JWT 头带 ``alg=ES256`` 与 ``kid=<Key ID>``，
负载带 ``iss=<Team ID>``、``iat=<签发时间>``。本插件**全程本地、不联网**：

  1. 解析 PEM 私钥（SEC1 ``BEGIN EC PRIVATE KEY`` 或 PKCS8 ``BEGIN PRIVATE KEY``）；
  2. 要求曲线为 P-256 / prime256v1（APNs 只接受 ES256）；
  3. 用该私钥本地试签一次 ES256（ECDSA over SHA-256）并验签，证明密钥确实可用。

任何一步失败都不会向 APNs 发请求，更不会发送推送。单行密码框会把 PEM 换行压掉，
``_normalize_pem`` 负责把「原样多行 / 压成一行 / 字面 \\n / CRLF」四种粘贴形态还原成合法 PEM。

仅从框架层 backend.plugin_sdk 复用通用工具。
"""
from __future__ import annotations

import base64
import json
import re
import time

from backend.plugin_sdk import VerifyResult, guarded, log, mask_secret

NAME = "Apple APNs"
USES_PROXY = False  # 全程本地，无任何网络请求

_FIELD_KEY_ID = "key_id"
_FIELD_TEAM_ID = "team_id"
_FIELD_BUNDLE_ID = "bundle_id"
_FIELD_P8 = "auth_key_p8"
_FIELD_ENV = "environment"

_ENV_PRODUCTION = "production"
_ENV_DEVELOPMENT = "development"
_ENV_LABELS = {
    _ENV_PRODUCTION: "生产（production）",
    _ENV_DEVELOPMENT: "开发（development）",
}

# APNs 只接受 P-256；cryptography 的规范名是 secp256r1，prime256v1 是同一曲线的别名。
_P256_CURVE_NAMES = {"secp256r1", "prime256v1"}
_PROBE_MESSAGE = b"keyrealm-apns-es256-probe"

_KV_COLUMNS = [
    {"key": "item", "label": "项目", "width": 170},
    {"key": "value", "label": "值"},
]

# 去掉全部空白后匹配 PEM 块：BEGIN[EC|RSA]PRIVATEKEY ... END[EC|RSA]PRIVATEKEY
_PEM_BLOCK = re.compile(
    r"-{5}BEGIN(EC|RSA|ENCRYPTED)?PRIVATEKEY-{5}(.+?)-{5}END(?:EC|RSA|ENCRYPTED)?PRIVATEKEY-{5}"
)


class ApnsError(Exception):
    """本地校验错误，``str(exc)`` 可直接展示（不含私钥内容）。"""


class ApnsDependencyError(ApnsError):
    """缺少 cryptography 依赖（属环境问题，判定为 error 而不是 invalid）。"""


# ── PEM 归一化与私钥解析 ────────────────────────────────

def _normalize_pem(raw) -> str:
    """把单行框里被压扁的 .p8 还原成合法 PEM。

    四种粘贴形态（原样多行 / 换行被压成空格 / 换行被完全吃掉 / 字面 ``\\n``）统一收敛：
    先还原字面转义，再抹掉全部空白，按 64 列折行重建。
    """
    text = str(raw or "")
    text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    flat = "".join(text.split())
    if not flat:
        raise ApnsError("私钥内容为空")

    match = _PEM_BLOCK.search(flat)
    if not match:
        if text.strip().startswith("{"):
            raise ApnsError(
                "内容看起来是整段 JSON——这里只填 AuthKey_<KEYID>.p8 的 PEM 全文"
            )
        if "PRIVATEKEY" in flat.upper() and "BEGIN" in flat.upper():
            raise ApnsError("PEM 结构不完整（找不到配对的 BEGIN / END 行）")
        raise ApnsError(
            "内容不是 PEM 私钥（应以 -----BEGIN PRIVATE KEY----- 或 "
            "-----BEGIN EC PRIVATE KEY----- 开头）"
        )

    # 私钥只占这一栏：除空白外前后不该再有别的东西。
    if match.span() != (0, len(flat)):
        raise ApnsError("私钥前后多了内容——这里只填 .p8 文件里的 PEM 全文")

    label = f"{match.group(1) or ''} PRIVATE KEY".strip()
    body = match.group(2)
    if not body:
        raise ApnsError("PEM 私钥主体为空")
    wrapped = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{wrapped}\n-----END {label}-----\n"


def _crypto():
    """延迟导入 cryptography，缺失时抬 ``ApnsDependencyError`` 而不是 ImportError。"""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
    except ImportError as exc:  # pragma: no cover - requirements.txt 已声明
        raise ApnsDependencyError("缺少 cryptography 依赖，无法解析 .p8 私钥") from exc
    return hashes, serialization, ec, utils


def _load_ec_key(raw):
    """解析并校验 .p8：必须是 P-256 EC 私钥，且能本地完成一次 ES256 签名。"""
    hashes, serialization, ec, utils = _crypto()
    pem = _normalize_pem(raw)
    try:
        key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    except Exception as exc:  # noqa: BLE001 - 各种 PEM 解析失败统一提示
        raise ApnsError(f"私钥无法解析（{type(exc).__name__}）") from exc

    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ApnsError("不是 EC 私钥；APNs AuthKey 必须是 P-256 的 EC 私钥")

    curve_name = str(getattr(key.curve, "name", "") or "")
    key_size = int(getattr(key, "key_size", 0) or 0)
    if curve_name not in _P256_CURVE_NAMES or key_size != 256:
        raise ApnsError(
            f"私钥曲线不是 P-256 / prime256v1（实际 {curve_name or '未知'}，{key_size or '?'} 位）"
        )

    # 试签一次并验签：证明这把私钥确实可用于 ES256（APNs 唯一的签名算法）。
    try:
        signature = key.sign(_PROBE_MESSAGE, ec.ECDSA(hashes.SHA256()))
        key.public_key().verify(signature, _PROBE_MESSAGE, ec.ECDSA(hashes.SHA256()))
        utils.decode_dss_signature(signature)
    except Exception as exc:  # noqa: BLE001
        raise ApnsError(f"密钥无法用于 ES256 签名（{type(exc).__name__}）") from exc
    return key


# ── JWT 组装（本地，不联网）─────────────────────────────

def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _build_jwt(key, key_id: str, team_id: str, now=None):
    """本地签发一枚 APNs ES256 JWT，返回 ``(token, header, payload, 原始签名)``。

    ES256 的 JWT 签名是 JOSE 规定的 64 字节 R||S，而 cryptography 返回 DER，
    所以必须 ``decode_dss_signature`` 后按 32+32 字节拼回。
    """
    hashes, _, ec, utils = _crypto()
    header = {"alg": "ES256", "kid": key_id}
    payload = {"iss": team_id, "iat": int(time.time() if now is None else now)}
    segment = ".".join(
        _b64url(json.dumps(part, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        for part in (header, payload)
    )
    try:
        der = key.sign(segment.encode("ascii"), ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(der)
        sig_raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    except Exception as exc:  # noqa: BLE001
        raise ApnsError(f"ES256 签名失败（{type(exc).__name__}）") from exc
    return f"{segment}.{_b64url(sig_raw)}", header, payload, sig_raw


# ── 小工具 ──────────────────────────────────────────────

def _text(data, key: str) -> str:
    return str((data or {}).get(key) or "").strip()


def _env(data) -> str:
    env = _text(data, _FIELD_ENV)
    return env if env in _ENV_LABELS else _ENV_PRODUCTION


# ── 插件接口：验证 ──────────────────────────────────────

@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    key_id = _text(data, _FIELD_KEY_ID)
    team_id = _text(data, _FIELD_TEAM_ID)

    missing = []
    if not key_id:
        missing.append("Key ID")
    if not str(data.get(_FIELD_P8) or "").strip():
        missing.append("AuthKey 私钥（.p8）")
    if missing:
        return VerifyResult(status="invalid", message="缺少必填字段: " + "、".join(missing))

    try:
        _load_ec_key(data.get(_FIELD_P8))
    except ApnsDependencyError as exc:
        return VerifyResult(status="error", message=str(exc))
    except ApnsError as exc:
        return VerifyResult(status="invalid", message=f"APNs AuthKey 无效：{exc}")

    # account_info 只回一个键（列表里只占一行）；曲线 / 位长 / JWT 头等细节
    # 留在「密钥信息」操作里展示，避免凭据列表被多行附加信息撑开。
    info = {"key_id": key_id}

    log(f"校验 Apple APNs AuthKey: kid={key_id} 曲线=P-256（本地，未联网）")
    message = f"APNs AuthKey 可用：EC P-256，kid={key_id}"
    if team_id:
        message += f"；可本地签发 ES256 JWT（iss={team_id}）"
    else:
        message += "；未填 Team ID，无法组完整 JWT"
    message += "。本地校验，未联网、未发送任何推送。"
    return VerifyResult(status="valid", message=message, account_info=info)


def validate(data) -> list:
    if not data:
        return ["配置数据为空"]
    errors: list[str] = []
    key_id = _text(data, _FIELD_KEY_ID)
    if not key_id:
        errors.append("Key ID 不能为空")
    elif any(char.isspace() for char in key_id):
        errors.append("Key ID 不应包含空白字符")
    if not str(data.get(_FIELD_P8) or "").strip():
        errors.append("AuthKey 私钥（.p8）不能为空")
    env = _text(data, _FIELD_ENV)
    if env and env not in _ENV_LABELS:
        errors.append(f"未知的 environment：{env}（应为 production 或 development）")
    return errors


def get_display_summary(data) -> str:
    """列表展示只用 Key ID 与环境，绝不回显私钥。"""
    data = data or {}
    key_id = _text(data, _FIELD_KEY_ID)
    if not key_id:
        return NAME
    env = _ENV_LABELS[_env(data)]
    return f"{NAME} | {key_id} · {env}"


# ── 插件接口：本地操作 ──────────────────────────────────

def actions(data) -> list:
    """声明本地操作：密钥信息必选；填了 Team ID 才提供 JWT 预览。"""
    data = data or {}
    if not (_text(data, _FIELD_KEY_ID) and str(data.get(_FIELD_P8) or "").strip()):
        return []
    items = [
        {
            "id": "key_info",
            "name": "密钥信息",
            "kind": "list",
            "group": "查看",
            "order": 10,
            "description": "本地解析 .p8：曲线、位长、kid、能否组 JWT（不联网）",
            "submit": "查看",
            "columns": _KV_COLUMNS,
            "empty_text": "没有可展示的密钥信息",
        }
    ]
    if _text(data, _FIELD_TEAM_ID):
        items.append(
            {
                "id": "jwt_preview",
                "name": "JWT 预览",
                "kind": "list",
                "group": "查看",
                "order": 20,
                "description": "本地生成 APNs ES256 JWT，展示 header / payload / 签名长度（不联网、不推送）",
                "submit": "生成",
                "columns": _KV_COLUMNS,
                "empty_text": "未生成 JWT",
            }
        )
    return items


def _h_key_info(data: dict) -> dict:
    _load_ec_key(data.get(_FIELD_P8))
    key_id = _text(data, _FIELD_KEY_ID)
    team_id = _text(data, _FIELD_TEAM_ID)
    bundle_id = _text(data, _FIELD_BUNDLE_ID)
    rows = [
        {"item": "曲线", "value": "prime256v1 (P-256)"},
        {"item": "位长", "value": "256 位"},
        {"item": "Key ID", "value": key_id or "（未填写）"},
        {"item": "环境", "value": _ENV_LABELS[_env(data)]},
        {"item": "Team ID", "value": "已填写" if team_id else "未填写"},
        {
            "item": "JWT 头",
            "value": json.dumps(
                {"alg": "ES256", "kid": key_id},
                separators=(",", ":"), ensure_ascii=False,
            ),
        },
        {
            "item": "可组 JWT",
            "value": (
                "是（Team ID 已填，可本地签发 ES256）"
                if team_id
                else "否（缺少 Team ID，无法确定 JWT 的 iss）"
            ),
        },
    ]
    if bundle_id:
        rows.append({"item": "Bundle ID", "value": bundle_id})
    return {
        "ok": True,
        "rows": rows,
        "columns": _KV_COLUMNS,
        "total": len(rows),
        "empty_text": "没有可展示的密钥信息",
    }


def _h_jwt_preview(data: dict) -> dict:
    key_id = _text(data, _FIELD_KEY_ID)
    team_id = _text(data, _FIELD_TEAM_ID)
    if not team_id:
        raise ApnsError("缺少 Team ID，无法生成 JWT（APNs 的 iss 必须是 Team ID）")
    if not key_id:
        raise ApnsError("缺少 Key ID，无法生成 JWT（APNs 的 kid 必须是 Key ID）")

    key = _load_ec_key(data.get(_FIELD_P8))
    token, header, payload, sig_raw = _build_jwt(key, key_id, team_id)
    sig_b64 = _b64url(sig_raw)
    rows = [
        {
            "item": "Header",
            "value": json.dumps(header, ensure_ascii=False, separators=(",", ":")),
        },
        {
            "item": "Payload",
            "value": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        },
        {
            "item": "签名长度",
            "value": (
                f"{len(sig_raw)} 字节（ES256 原始 R||S；"
                f"base64url 后 {len(sig_b64)} 字符）"
            ),
        },
        {"item": "Token 长度", "value": f"{len(token)} 字符"},
        {"item": "Token 预览", "value": mask_secret(token)},
        {
            "item": "说明",
            "value": "本地生成，未联网、未发送任何推送；token 仅供核对",
        },
    ]
    return {
        "ok": True,
        "rows": rows,
        "columns": _KV_COLUMNS,
        "total": len(rows),
        "empty_text": "未生成 JWT",
    }


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行本地操作；任何异常都转成 ``{"ok": False, "error": ...}``。"""
    data = data or {}
    try:
        if action_id == "key_info":
            return _h_key_info(data)
        if action_id == "jwt_preview":
            return _h_jwt_preview(data)
        return {"ok": False, "error": f"未知操作：{action_id}"}
    except ApnsError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}
