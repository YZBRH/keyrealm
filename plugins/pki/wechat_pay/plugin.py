"""微信支付商户证书验证插件（plugins/pki/wechat_pay/，自包含实现）。

验证完全在本地完成、不发网络请求：解析 RSA 私钥与 X.509 证书，核对公私钥模数、
证书序列号与有效期；可选解析 PKCS#12（密码缺省用商户号）并与 PEM 比对。
「获取平台证书」是唯一的联网操作，只读，按 APIv3 的 WECHATPAY2-SHA256-RSA2048 规则签名。

参考文档：https://pay.weixin.qq.com/doc/v3/merchant/4012365336
参考文档：https://pay.weixin.qq.com/doc/v3/merchant/4012551764
"""
from __future__ import annotations

import base64
import re
import secrets
import time
from datetime import datetime, timezone

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    guarded,
    log,
    make_client,
    safe_json,
)

NAME = "微信支付商户"
# verify / cert_info 纯本地（解析私钥与证书），匿名模式下应放行；
# get_platform_certs 仍会联网，不在 LOCAL_ACTIONS 里。
LOCAL_VERIFY = True
LOCAL_ACTIONS = {"cert_info"}
CERT_PATH = "/v3/certificates"
CERT_URL = "https://api.mch.weixin.qq.com" + CERT_PATH
TX_TYPE = "WECHATPAY2-SHA256-RSA2048"

_PRIVATE_LABELS = {"PRIVATE KEY", "RSA PRIVATE KEY", "ENCRYPTED PRIVATE KEY"}
_CERT_LABELS = {"CERTIFICATE", "X509 CERTIFICATE", "TRUSTED CERTIFICATE"}

# 单行框会把 PEM 的换行全部压掉，这里按「BEGIN…END」重新定界。
# 扁平串里 "BEGIN CERTIFICATE" 的空格也没了，所以标签要允许空并事后补回。
_PEM_BLOCK = re.compile(r"-{5}BEGIN([A-Z0-9 ]+?)-{5}(.+?)-{5}END([A-Z0-9 ]+?)-{5}")


class LocalCertError(Exception):
    """本地证书 / 私钥处理错误，``str(exc)`` 可直接展示给用户（不含任何密钥明文）。"""


def _text(data: dict, key: str) -> str:
    return str((data or {}).get(key) or "").strip()


def _pem_label(raw_label: str) -> str:
    """把扁平后的 PEM 标签补回空格：``RSAPRIVATEKEY`` → ``RSA PRIVATE KEY``。"""
    label = (raw_label or "").strip()
    if label.endswith("PRIVATEKEY"):
        prefix = label[: -len("PRIVATEKEY")]
        return f"{prefix} PRIVATE KEY".strip()
    if label.endswith("CERTIFICATE") and label != "CERTIFICATE":
        return f"{label[:-len('CERTIFICATE')]} CERTIFICATE".strip()
    return label


def _normalize_pem(raw, allowed: set[str], field_label: str) -> str:
    """把单行框里压扁的 PEM 还原成合法文本；不合法时抬 ``LocalCertError``。

    先抹掉全部空白（含 header 内的空格），多行 / 压成一行 / 字面 ``\\n`` / CRLF
    四种粘贴形态收敛到同一个扁平串，再按 64 列重折。
    """
    text = str(raw or "")
    text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    flat = "".join(text.split())
    match = _PEM_BLOCK.search(flat)
    if not match:
        if text.strip().startswith("{"):
            raise LocalCertError(f"{field_label} 看起来是整段 JSON——这里只填其中对应的值")
        raise LocalCertError(f"{field_label} 不是有效的 PEM 格式")
    if match.span() != (0, len(flat)):
        raise LocalCertError(f"{field_label} 前后多了内容——这里只填这一份 PEM，其余字段请填到各自输入框")
    begin_label = _pem_label(match.group(1))
    end_label = _pem_label(match.group(3))
    if begin_label != end_label:
        raise LocalCertError(f"{field_label} 的 BEGIN / END 标签不一致")
    if begin_label not in allowed:
        raise LocalCertError(f"{field_label} 的类型不受支持（{begin_label}）")
    body = match.group(2)
    if not body:
        raise LocalCertError(f"{field_label} 的 PEM 主体为空")
    wrapped = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {begin_label}-----\n{wrapped}\n-----END {begin_label}-----\n"


def _crypto():
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError as exc:  # pragma: no cover - 发行包已带 cryptography
        raise LocalCertError("缺少 cryptography 依赖，无法解析证书") from exc
    return x509, hashes, serialization, rsa, NameOID


def _parse_private_key(raw) -> object:
    _, _, serialization, rsa, _ = _crypto()
    pem = _normalize_pem(raw, _PRIVATE_LABELS, "商户私钥")
    try:
        key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    except TypeError as exc:
        raise LocalCertError(
            "商户私钥已加密，缺少口令无法解析；请粘贴未加密的 apiclient_key.pem"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise LocalCertError(f"商户私钥无法解析（{type(exc).__name__}）") from exc
    if not isinstance(key, rsa.RSAPrivateKey):
        raise LocalCertError("商户私钥不是 RSA 类型")
    return key


def _parse_cert(raw) -> object:
    x509, _, _, _, _ = _crypto()
    pem = _normalize_pem(raw, _CERT_LABELS, "商户证书")
    try:
        return x509.load_pem_x509_certificate(pem.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise LocalCertError(f"商户证书无法解析（{type(exc).__name__}）") from exc


def _p12_der(raw) -> bytes:
    text = str(raw or "").strip()
    if not text:
        raise LocalCertError("PKCS#12 内容为空")
    match = re.search(r"-{5}BEGIN[^-]+-{5}(.+?)-{5}END[^-]+-{5}", text, re.S)
    if match:
        text = match.group(1)
    compact = "".join(text.split())
    try:
        der = base64.b64decode(compact + "=" * (-len(compact) % 4), validate=True)
    except Exception as exc:  # noqa: BLE001
        raise LocalCertError("PKCS#12 不是有效的 base64 文本") from exc
    if not der:
        raise LocalCertError("PKCS#12 内容为空")
    return der


def _load_p12(raw, password: str):
    try:
        from cryptography.hazmat.primitives.serialization import pkcs12
    except ImportError as exc:  # pragma: no cover - 发行包已带 cryptography
        raise LocalCertError("缺少 cryptography 依赖，无法解析 PKCS#12") from exc
    try:
        return pkcs12.load_key_and_certificates(
            _p12_der(raw), (password or "").encode("utf-8")
        )
    except LocalCertError:
        raise
    except Exception as exc:  # noqa: BLE001
        # 密码错误与文件损坏在 PKCS#12 层不可区分，统一按「解不开」处理。
        raise LocalCertError("PKCS#12 解密失败（密码错误或文件损坏）") from exc


def _modulus(obj) -> int:
    _, _, _, rsa, _ = _crypto()
    try:
        pub = obj.public_key() if hasattr(obj, "public_key") else obj
    except Exception as exc:  # noqa: BLE001
        raise LocalCertError(f"取公钥失败（{type(exc).__name__}）") from exc
    if not isinstance(pub, rsa.RSAPublicKey):
        raise LocalCertError("公钥不是 RSA 类型")
    return pub.public_numbers().n


def _modulus_fingerprint(obj) -> str:
    _, hashes, _, _, _ = _crypto()
    n = _modulus(obj)
    raw = n.to_bytes(max(1, (n.bit_length() + 7) // 8), "big")
    digest = hashes.Hash(hashes.SHA256())
    digest.update(raw)
    value = digest.finalize().hex().upper()
    return ":".join(value[i:i + 2] for i in range(0, len(value), 2))


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _cert_time(cert, attr: str) -> datetime:
    # 新版 cryptography 提供 *_utc，旧版只有不带时区的属性。
    value = getattr(cert, f"{attr}_utc", None) or getattr(cert, attr)
    return _as_utc(value)


def _fmt_dt(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S UTC")


def _fmt_date(value: datetime) -> str:
    return value.strftime("%Y-%m-%d")


def _cn(cert) -> str:
    _, _, _, _, NameOID = _crypto()
    attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if attrs:
        return str(attrs[0].value)
    return cert.subject.rfc4514_string() or "-"


def _serial_matches(raw: str, serial_number: int) -> bool:
    """证书序列号比对：十六进制与十进制都容忍，可带 ``0x`` / 空格 / 冒号。"""
    text = re.sub(r"[\s:]+", "", str(raw or "")).strip()
    if text.lower().startswith("0x"):
        text = text[2:]
    if not text or not re.fullmatch(r"[0-9a-fA-F]+", text):
        return False
    candidates = set()
    try:
        candidates.add(int(text, 16))
    except ValueError:
        pass
    if text.isdigit():
        candidates.add(int(text, 10))
    return serial_number in candidates


def _normalize_serial(raw, cert=None) -> str:
    """归一到微信 APIv3 要求的「大写十六进制、无前导零」。

    有商户证书时直接取证书的序列号（最可靠）；否则：带 A-F / 0x 视为十六进制，
    纯数字按十进制解释（纯数字同时可能是十六进制，建议直接填证书里的十六进制串）。
    """
    if cert is not None:
        return format(cert.serial_number, "X")
    text = re.sub(r"[\s:]+", "", str(raw or "")).strip()
    if text.lower().startswith("0x"):
        text = text[2:]
    if not text:
        return ""
    try:
        if re.search(r"[a-fA-F]", text):
            return format(int(text, 16), "X")
        if text.isdigit():
            return format(int(text, 10), "X")
    except ValueError:
        pass
    return text.upper()


def _evaluate(data: dict) -> VerifyResult:
    data = data or {}
    # 依赖缺失是运行环境问题，不是证书无效；在解析任何输入前先确认，
    # 否则后续 _parse_* 抛出的 LocalCertError 会被当成 invalid。
    try:
        _crypto()
    except LocalCertError as exc:
        return VerifyResult(status="error", message=f"无法校验证书：{exc}")
    mch_id = _text(data, "mch_id")
    key_raw = _text(data, "apiclient_key_pem")
    cert_raw = _text(data, "apiclient_cert_pem")
    p12_raw = _text(data, "apiclient_cert_p12")
    p12_password = _text(data, "p12_password")
    api_v3_key = _text(data, "api_v3_key")
    serial_raw = _text(data, "serial_no")

    if not mch_id:
        return VerifyResult(status="invalid", message="缺少商户号 mch_id")
    if not key_raw:
        return VerifyResult(status="invalid", message="缺少商户私钥 apiclient_key_pem")

    try:
        key = _parse_private_key(key_raw)
    except LocalCertError as exc:
        return VerifyResult(status="invalid", message=str(exc))

    log(f"校验微信支付商户证书 {mch_id}（本地解析）")

    warnings: list[str] = []
    cert = None
    if cert_raw:
        try:
            cert = _parse_cert(cert_raw)
        except LocalCertError as exc:
            return VerifyResult(status="invalid", message=str(exc))

    # 先核对商户证书与私钥（模数）；这一步失败时错误必须指向「商户证书」，
    # 而不是后面才解析的 PKCS#12。
    if cert is not None:
        try:
            if _modulus(cert) != _modulus(key):
                return VerifyResult(
                    status="invalid", message="商户证书与私钥不匹配（公钥模数不一致）"
                )
        except LocalCertError as exc:
            return VerifyResult(status="invalid", message=f"商户证书公钥不可用：{exc}")

    p12_used = False
    if p12_raw:
        try:
            p12_key, p12_cert, _ = _load_p12(p12_raw, p12_password or mch_id)
        except LocalCertError as exc:
            return VerifyResult(status="invalid", message=str(exc))
        if p12_key is None:
            return VerifyResult(status="invalid", message="PKCS#12 中不含私钥")
        try:
            if _modulus(p12_key) != _modulus(key):
                return VerifyResult(
                    status="invalid", message="PKCS#12 中的私钥与商户私钥不一致"
                )
        except LocalCertError as exc:
            return VerifyResult(status="invalid", message=f"PKCS#12 私钥不可用：{exc}")
        p12_used = True
        if p12_cert is not None:
            if cert is not None:
                try:
                    if _modulus(p12_cert) != _modulus(cert):
                        return VerifyResult(
                            status="invalid",
                            message="PKCS#12 中的证书与商户证书不一致",
                        )
                except LocalCertError as exc:
                    return VerifyResult(status="invalid", message=f"PKCS#12 证书不可用：{exc}")
            else:
                # 没有单独的商户证书时，PKCS#12 里的证书就是唯一证书；
                # 仍需与私钥核对后再拿来做有效期 / 序列号校验。
                try:
                    if _modulus(p12_cert) != _modulus(key):
                        return VerifyResult(
                            status="invalid",
                            message="PKCS#12 中的证书与商户私钥不匹配（公钥模数不一致）",
                        )
                except LocalCertError as exc:
                    return VerifyResult(status="invalid", message=f"PKCS#12 证书不可用：{exc}")
                cert = p12_cert
        else:
            warnings.append("PKCS#12 中不含证书")

    if cert is not None and serial_raw and not _serial_matches(serial_raw, cert.serial_number):
        return VerifyResult(
            status="invalid",
            message=(
                "证书序列号不一致"
                f"（凭据 {serial_raw}，证书 {format(cert.serial_number, 'X')}）"
            ),
        )
    if cert is None and serial_raw:
        warnings.append("已填证书序列号但未提供证书，无法比对")

    expiry = ""
    if cert is not None:
        now = datetime.now(timezone.utc)
        not_before = _cert_time(cert, "not_valid_before")
        not_after = _cert_time(cert, "not_valid_after")
        if now > not_after:
            expiry = f"证书已过期（到期时间 {_fmt_dt(not_after)}）"
        elif now < not_before:
            expiry = f"证书尚未生效（生效时间 {_fmt_dt(not_before)}）"

    if api_v3_key:
        length = len(api_v3_key.encode("utf-8"))
        if length != 32:
            warnings.append(f"APIv3 密钥长度为 {length} 字节，应为 32 字节")

    info = {
        "商户号": mch_id,
        "私钥": f"RSA {key.key_size} 位",
    }
    if cert is not None:
        info["证书主题"] = _cn(cert)
        info["证书到期"] = _fmt_date(_cert_time(cert, "not_valid_after"))
        if p12_used and not cert_raw:
            info["证书来源"] = "PKCS#12"

    parts: list[str] = []
    if expiry:
        # 过期 / 未生效都是证书本身不可用，不是「已认证但权限受限」。
        status = "invalid"
        parts.append(expiry)
    elif cert is None:
        # 只有私钥只能证明结构上是一把 RSA 私钥，不能证明它属于该商户。
        status = "restricted"
        parts.append(
            f"商户私钥解析成功（RSA {key.key_size} 位），但未提供证书，"
            "未完成商户身份校验（无法核对公私钥匹配、有效期与序列号）；"
            "请补充 apiclient_cert.pem 或 PKCS#12"
        )
    else:
        status = "valid"
        parts.append(
            "商户私钥与证书匹配，证书有效"
            f"（到期 {_fmt_dt(_cert_time(cert, 'not_valid_after'))}）"
        )
    if warnings:
        parts.append("；".join(warnings))
    return VerifyResult(status=status, message="；".join(parts), account_info=info)


def _cert_rows(data: dict) -> list[dict]:
    """「证书信息」的表格行：只展示公开信息，绝不回显私钥。"""
    rows: list[dict] = []
    mch_id = _text(data, "mch_id")
    rows.append({"item": "商户号", "value": mch_id or "未填写"})

    key = None
    key_raw = _text(data, "apiclient_key_pem")
    if key_raw:
        try:
            key = _parse_private_key(key_raw)
        except LocalCertError as exc:
            rows.append({"item": "商户私钥", "value": f"解析失败：{exc}"})
    else:
        rows.append({"item": "商户私钥", "value": "未填写"})
    if key is not None:
        rows.append({"item": "商户私钥", "value": f"RSA {key.key_size} 位"})

    cert = None
    cert_raw = _text(data, "apiclient_cert_pem")
    if cert_raw:
        try:
            cert = _parse_cert(cert_raw)
        except LocalCertError as exc:
            rows.append({"item": "商户证书", "value": f"解析失败：{exc}"})
    else:
        rows.append({"item": "商户证书", "value": "未提供"})

    p12_raw = _text(data, "apiclient_cert_p12")
    if p12_raw:
        password = _text(data, "p12_password") or mch_id
        try:
            p12_key, p12_cert, _ = _load_p12(p12_raw, password)
        except LocalCertError as exc:
            rows.append({"item": "PKCS#12", "value": f"解析失败：{exc}"})
        else:
            if p12_key is None:
                rows.append({"item": "PKCS#12", "value": "不含私钥"})
            elif key is not None:
                same = _modulus(p12_key) == _modulus(key)
                rows.append({"item": "PKCS#12 私钥", "value": "与商户私钥一致" if same else "与商户私钥不一致"})
            if p12_cert is None:
                rows.append({"item": "PKCS#12 证书", "value": "不含证书"})
            elif cert is None:
                cert = p12_cert
                rows.append({"item": "证书来源", "value": "PKCS#12"})

    if cert is not None:
        not_before = _cert_time(cert, "not_valid_before")
        not_after = _cert_time(cert, "not_valid_after")
        now = datetime.now(timezone.utc)
        state = "已过期" if now > not_after else ("尚未生效" if now < not_before else "有效")
        rows.append({"item": "证书状态", "value": state})
        rows.append({"item": "证书主题", "value": cert.subject.rfc4514_string() or "-"})
        rows.append({"item": "证书颁发者", "value": cert.issuer.rfc4514_string() or "-"})
        rows.append({
            "item": "有效期",
            "value": f"{_fmt_dt(not_before)} 至 {_fmt_dt(not_after)}",
        })
        rows.append({
            "item": "证书序列号",
            "value": format(cert.serial_number, "X"),
        })
        rows.append({"item": "公钥模数指纹", "value": _modulus_fingerprint(cert)})
        if key is not None:
            same = _modulus(cert) == _modulus(key)
            rows.append({"item": "公私钥匹配", "value": "一致" if same else "不一致"})

    serial_raw = _text(data, "serial_no")
    if serial_raw:
        if cert is not None:
            ok = _serial_matches(serial_raw, cert.serial_number)
            rows.append({"item": "序列号比对", "value": "一致" if ok else "不一致"})
        else:
            rows.append({"item": "序列号比对", "value": "已填写，但未提供证书"})

    api_v3_key = _text(data, "api_v3_key")
    if api_v3_key:
        length = len(api_v3_key.encode("utf-8"))
        rows.append({
            "item": "APIv3 密钥",
            "value": "长度 32 字节" if length == 32 else f"长度 {length} 字节（应为 32）",
        })
    return rows


def _auth_headers(key, mch_id: str, serial_no: str) -> dict:
    """按 WECHATPAY2-SHA256-RSA2048 生成签名头（GET + 空 body）。"""
    _, hashes, _, _, _ = _crypto()
    from cryptography.hazmat.primitives.asymmetric import padding

    nonce = secrets.token_hex(16)
    timestamp = str(int(time.time()))
    message = f"GET\n{CERT_PATH}\n{timestamp}\n{nonce}\n\n"
    signature = key.sign(message.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    signature_b64 = base64.b64encode(signature).decode("ascii")
    authorization = (
        f'{TX_TYPE} mchid="{mch_id}",nonce_str="{nonce}",'
        f'signature="{signature_b64}",timestamp="{timestamp}",serial_no="{serial_no}"'
    )
    return {"Authorization": authorization, "Accept": "application/json"}


def _decrypt_certificate(enc: dict, api_v3_key: str):
    x509, _, _, _, _ = _crypto()
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    algorithm = str(enc.get("algorithm") or "").strip()
    if algorithm != "AEAD_AES_256_GCM":
        raise LocalCertError(f"不支持的证书加密算法（{algorithm or '空'}）")
    nonce = str(enc.get("nonce") or "").encode("utf-8")
    associated = str(enc.get("associated_data") or "").encode("utf-8")
    ciphertext = "".join(str(enc.get("ciphertext") or "").split())
    try:
        raw = base64.b64decode(ciphertext + "=" * (-len(ciphertext) % 4), validate=True)
    except Exception as exc:  # noqa: BLE001
        raise LocalCertError("平台证书密文不是有效的 base64") from exc
    try:
        plaintext = AESGCM(api_v3_key.encode("utf-8")).decrypt(nonce, raw, associated or None)
    except Exception as exc:  # noqa: BLE001
        raise LocalCertError(f"平台证书解密失败（{type(exc).__name__}）") from exc
    try:
        return x509.load_pem_x509_certificate(plaintext)
    except Exception:  # noqa: BLE001
        try:
            return x509.load_der_x509_certificate(plaintext)
        except Exception as exc:  # noqa: BLE001
            raise LocalCertError(f"平台证书内容无法解析（{type(exc).__name__}）") from exc


def _api_error(payload: dict, response) -> str:
    if payload:
        code = str(payload.get("code") or "").strip()
        message = str(payload.get("message") or "").strip()
        if code and message:
            return f"{code}：{message}"
        if code or message:
            return code or message
    snippet = body_snippet(response)
    return snippet or "无响应体"


def _platform_certs(client, data: dict) -> dict:
    mch_id = _text(data, "mch_id")
    serial_raw = _text(data, "serial_no")
    key_raw = _text(data, "apiclient_key_pem")
    api_v3_key = _text(data, "api_v3_key")
    cert = None
    cert_raw = _text(data, "apiclient_cert_pem")
    if cert_raw:
        try:
            cert = _parse_cert(cert_raw)
        except Exception:  # noqa: BLE001 - 证书解析失败时退回按文本归一
            cert = None
    serial_no = _normalize_serial(serial_raw, cert)

    if not mch_id:
        return {"ok": False, "error": "缺少商户号 mch_id"}
    if not serial_no:
        return {
            "ok": False,
            "error": "缺少商户 API 证书序列号 serial_no，无法生成 APIv3 签名",
        }
    if not key_raw:
        return {"ok": False, "error": "缺少商户私钥 apiclient_key_pem"}
    try:
        key = _parse_private_key(key_raw)
    except LocalCertError as exc:
        return {"ok": False, "error": str(exc)}

    headers = _auth_headers(key, mch_id, serial_no)
    try:
        response = client.get(CERT_URL, headers=headers)
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"请求微信支付失败（{type(exc).__name__}）"}

    payload = safe_json(response)
    if response.status_code != 200:
        return {
            "ok": False,
            "error": (
                f"获取平台证书失败（HTTP {response.status_code}）："
                f"{_api_error(payload or {}, response)}"
            ),
        }

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "error": "获取平台证书失败（HTTP 200）：响应不是 JSON，无法解析证书列表",
        }
    items = payload.get("data")
    if not isinstance(items, list):
        return {
            "ok": False,
            "error": "获取平台证书失败（HTTP 200）：响应缺少 data 证书列表，字段结构可能已变更",
        }

    rows: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        row = {
            "serial_no": str(item.get("serial_no") or ""),
            "effective_time": str(item.get("effective_time") or ""),
            "expire_time": str(item.get("expire_time") or ""),
            "cert_cn": "",
            "cert_not_after": "",
        }
        enc = item.get("encrypt_certificate")
        if not isinstance(enc, dict):
            row["cert_cn"] = "无 encrypt_certificate"
            rows.append(row)
            continue
        if not api_v3_key:
            row["cert_cn"] = "未填 APIv3 密钥，无法解密"
        else:
            length = len(api_v3_key.encode("utf-8"))
            if length != 32:
                row["cert_cn"] = f"APIv3 密钥长度 {length} 字节，无法解密"
            else:
                try:
                    cert = _decrypt_certificate(enc, api_v3_key)
                except LocalCertError as exc:
                    row["cert_cn"] = f"解密失败：{exc}"
                else:
                    row["cert_cn"] = _cn(cert)
                    row["cert_not_after"] = _fmt_date(_cert_time(cert, "not_valid_after"))
        rows.append(row)

    return {"ok": True, "rows": rows, "total": len(rows), "empty_text": "未返回平台证书"}


def validate(data) -> list[str]:
    data = data or {}
    errors: list[str] = []
    mch_id = _text(data, "mch_id")
    key_raw = _text(data, "apiclient_key_pem")
    if not mch_id:
        errors.append("商户号不能为空")
    if not key_raw:
        errors.append("商户私钥不能为空")
    else:
        try:
            _parse_private_key(key_raw)
        except LocalCertError as exc:
            errors.append(str(exc))

    cert_raw = _text(data, "apiclient_cert_pem")
    if cert_raw:
        try:
            _parse_cert(cert_raw)
        except LocalCertError as exc:
            errors.append(str(exc))

    p12_raw = _text(data, "apiclient_cert_p12")
    if p12_raw:
        password = _text(data, "p12_password") or mch_id
        if not password:
            errors.append("PKCS#12 需要密码，或在商户号里填写默认密码")
        else:
            try:
                _load_p12(p12_raw, password)
            except LocalCertError as exc:
                errors.append(str(exc))
    return errors


@guarded
def verify(data) -> VerifyResult:
    return _evaluate(data or {})


def actions(data) -> list[dict]:
    if not _text(data or {}, "apiclient_key_pem"):
        return []
    return [
        {
            "id": "cert_info",
            "name": "证书信息",
            "kind": "list",
            "group": "查看",
            "order": 10,
            "submit": "解析",
            "columns": [
                {"key": "item", "label": "项目"},
                {"key": "value", "label": "值"},
            ],
            "empty_text": "没有可解析的证书信息",
        },
        {
            "id": "get_platform_certs",
            "name": "获取平台证书",
            "kind": "list",
            "group": "查看",
            "order": 20,
            "submit": "获取",
            "columns": [
                {"key": "serial_no", "label": "平台证书序列号", "mono": True},
                {"key": "effective_time", "label": "启用时间", "width": 190},
                {"key": "expire_time", "label": "弃用时间", "width": 190},
                {"key": "cert_cn", "label": "证书主题"},
                {"key": "cert_not_after", "label": "到期"},
            ],
            "empty_text": "未返回平台证书",
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    data = data or {}
    try:
        if action_id == "cert_info":
            rows = _cert_rows(data)
            return {"ok": True, "rows": rows, "total": len(rows)}
        if action_id == "get_platform_certs":
            with make_client() as client:
                return _platform_certs(client, data)
        return {"ok": False, "error": "未知操作"}
    except LocalCertError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行失败：{type(exc).__name__}"}


def get_display_summary(data) -> str:
    mch_id = _text(data or {}, "mch_id")
    return f"{NAME} | {mch_id}" if mch_id else NAME
