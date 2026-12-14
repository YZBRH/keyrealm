"""微信支付商户证书插件：本地校验与「获取平台证书」操作的离线单测。"""
import base64
import importlib.util
import json
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

# 插件经 plugin_sdk.make_client() → proxy() → anonymous.enabled() →
# database.get_conn() 会打开凭据库。先把数据目录重定向到沙箱，再加载插件，
# 避免测试创建/改写仓库真实的 data/credentials.db。
SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-wechatpay-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原再删沙箱，避免同进程聚合测试残留
# 指向已删除目录的全局状态。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}
_paths._data_dir_override = SANDBOX

from backend import database as db  # noqa: E402

_ORIGINAL_PATHS["data_dir"] = db.DATA_DIR
_ORIGINAL_PATHS["db_path"] = db.DB_PATH


def _activate_sandbox(reset=False):
    """把 db 全局路径指回本模块沙箱并重建连接。

    pytest 会先导入同批所有测试模块、再逐个执行；上一个模块可能已经打开了指向
    其它数据库（甚至真实 data/）的连接。这里必须先关掉旧连接再 init_db()，
    否则 get_conn() 会继续复用旧库。setup_module 里会再次调用，防止前一个模块
    的 teardown 已经把全局路径复原成仓库默认值。

    reset=True 用于 setup：先删沙箱库再建，避免读到其它模块写入的主密码等状态。
    """
    _paths._data_dir_override = SANDBOX
    db.DATA_DIR = SANDBOX
    db.DB_PATH = SANDBOX / "credentials.db"
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
    db._conn = None
    if reset:
        for suffix in ("", "-wal", "-shm"):
            (SANDBOX / f"credentials.db{suffix}").unlink(missing_ok=True)
    db.init_db()


_activate_sandbox()

spec = importlib.util.spec_from_file_location(
    "wechat_pay_plugin_test",
    ROOT / "plugins" / "pki" / "wechat_pay" / "plugin.py",
)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接（并清掉可能被其它模块用过的库）。
    _activate_sandbox(reset=True)

CN = "测试商户证书"


def _new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _new_cert(key, cn=CN, not_before=None, not_after=None):
    now = datetime.now(timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "测试 CA")]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before or (now - timedelta(days=1)))
        .not_valid_after(not_after or (now + timedelta(days=365)))
    )
    return builder.sign(key, hashes.SHA256())


def _key_pem(key):
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _cert_pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def _p12_b64(key, cert, password):
    der = pkcs12.serialize_key_and_certificates(
        name=b"test",
        key=key,
        cert=cert,
        cas=None,
        encryption_algorithm=serialization.BestAvailableEncryption(password.encode()),
    )
    return base64.b64encode(der).decode()


def _base_data(key, cert=None, **extra):
    data = {
        "mch_id": "1900000001",
        "apiclient_key_pem": _key_pem(key),
    }
    if cert is not None:
        data["apiclient_cert_pem"] = _cert_pem(cert)
    data.update(extra)
    return data


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, headers=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}})
        return self.response


class _Ctx:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        return self.client

    def __exit__(self, *exc):
        return False


def _run_with_client(data, fake):
    original = plugin.make_client
    plugin.make_client = lambda **kwargs: _Ctx(fake)
    try:
        return plugin.run_action("get_platform_certs", {}, data)
    finally:
        plugin.make_client = original


def test_normalize_serial_for_signing():
    """APIv3 签名头要求大写十六进制、无前导零。"""
    assert plugin._normalize_serial("123456789") == "75BCD15"
    assert plugin._normalize_serial("0x75bcd15") == "75BCD15"
    assert plugin._normalize_serial("75bcd15") == "75BCD15"
    key = _new_key()
    cert = _new_cert(key)
    assert plugin._normalize_serial("deadbeef", cert) == format(cert.serial_number, "X")


def test_verify_valid_with_cert_and_hex_serial():
    key = _new_key()
    cert = _new_cert(key)
    result = plugin.verify(_base_data(key, cert, serial_no=format(cert.serial_number, "X")))
    assert result.status == "valid", result
    assert result.account_info["商户号"] == "1900000001"
    assert result.account_info["证书主题"] == CN
    assert "证书到期" in result.account_info


def test_verify_valid_with_decimal_serial():
    key = _new_key()
    cert = _new_cert(key)
    result = plugin.verify(_base_data(key, cert, serial_no=str(cert.serial_number)))
    assert result.status == "valid", result


def test_verify_serial_mismatch_is_invalid():
    key = _new_key()
    cert = _new_cert(key)
    wrong = format(cert.serial_number + 1, "X")
    result = plugin.verify(_base_data(key, cert, serial_no=wrong))
    assert result.status == "invalid"
    assert "序列号不一致" in result.message


def test_verify_key_cert_mismatch_is_invalid():
    key = _new_key()
    other = _new_key()
    cert = _new_cert(other)
    result = plugin.verify(_base_data(key, cert))
    assert result.status == "invalid"
    assert "不匹配" in result.message


def test_verify_merchant_cert_checked_before_p12():
    # 商户证书与私钥不匹配时，错误应指向商户证书，而不是后解析的 PKCS#12。
    key = _new_key()
    wrong_cert = _new_cert(_new_key())
    p12 = _p12_b64(key, _new_cert(key), "1900000001")
    result = plugin.verify(_base_data(key, wrong_cert, apiclient_cert_p12=p12))
    assert result.status == "invalid"
    assert "商户证书与私钥不匹配" in result.message
    assert "PKCS#12" not in result.message


def test_verify_p12_cert_differs_from_merchant_cert():
    key = _new_key()
    cert = _new_cert(key)
    other_cert = _new_cert(_new_key())
    # cryptography 不允许把一个不匹配的 (key, cert) 序列化进 PKCS#12，
    # 这里直接替换解析结果，覆盖「p12 私钥一致但证书不同」的分支。
    original = plugin._load_p12
    plugin._load_p12 = lambda raw, password: (key, other_cert, None)
    try:
        result = plugin.verify(_base_data(key, cert, apiclient_cert_p12="ZHVtbXk="))
    finally:
        plugin._load_p12 = original
    assert result.status == "invalid"
    assert "PKCS#12 中的证书与商户证书不一致" in result.message


def test_verify_p12_only_cert_mismatch_key():
    key = _new_key()
    other_cert = _new_cert(_new_key())
    original = plugin._load_p12
    plugin._load_p12 = lambda raw, password: (key, other_cert, None)
    try:
        result = plugin.verify(_base_data(key, apiclient_cert_p12="ZHVtbXk="))
    finally:
        plugin._load_p12 = original
    assert result.status == "invalid"
    assert "PKCS#12 中的证书与商户私钥不匹配" in result.message


def test_verify_expired_cert_is_invalid():
    key = _new_key()
    now = datetime.now(timezone.utc)
    cert = _new_cert(key, not_before=now - timedelta(days=365), not_after=now - timedelta(days=1))
    result = plugin.verify(_base_data(key, cert))
    assert result.status == "invalid"
    assert "过期" in result.message
    assert "UTC" in result.message


def test_verify_not_yet_valid_is_invalid():
    key = _new_key()
    now = datetime.now(timezone.utc)
    cert = _new_cert(key, not_before=now + timedelta(days=2), not_after=now + timedelta(days=365))
    result = plugin.verify(_base_data(key, cert))
    assert result.status == "invalid"
    assert "尚未生效" in result.message
    assert "UTC" in result.message


def test_verify_key_only_is_restricted():
    key = _new_key()
    result = plugin.verify(_base_data(key))
    assert result.status == "restricted"
    assert "未提供证书" in result.message
    assert "商户身份" in result.message
    assert result.account_info["私钥"].startswith("RSA 2048")


def test_verify_single_line_private_key_and_cert_are_restored():
    key = _new_key()
    cert = _new_cert(key)
    flat_key = "".join(_key_pem(key).split())
    flat_cert = "".join(_cert_pem(cert).split())
    result = plugin.verify(
        {"mch_id": "1900000001", "apiclient_key_pem": flat_key, "apiclient_cert_pem": flat_cert}
    )
    assert result.status == "valid", result
    literal_key = _key_pem(key).replace("\n", "\\n")
    result = plugin.verify({"mch_id": "1900000001", "apiclient_key_pem": literal_key})
    # 只有私钥、没有证书：结构有效但未完成商户身份校验。
    assert result.status == "restricted", result


def test_verify_bad_private_key_is_invalid():
    result = plugin.verify({"mch_id": "1900000001", "apiclient_key_pem": "not a pem"})
    assert result.status == "invalid"
    assert "PEM" in result.message


def test_verify_p12_default_password_equals_mch_id():
    key = _new_key()
    cert = _new_cert(key)
    p12 = _p12_b64(key, cert, "1900000001")
    result = plugin.verify(_base_data(key, apiclient_cert_p12=p12))
    assert result.status == "valid", result
    assert result.account_info["证书来源"] == "PKCS#12"


def test_verify_p12_explicit_password_and_pem_match():
    key = _new_key()
    cert = _new_cert(key)
    p12 = _p12_b64(key, cert, "p12-secret")
    result = plugin.verify(
        _base_data(key, cert, apiclient_cert_p12=p12, p12_password="p12-secret")
    )
    assert result.status == "valid", result


def test_verify_p12_wrong_password_is_invalid():
    key = _new_key()
    cert = _new_cert(key)
    p12 = _p12_b64(key, cert, "right-password")
    result = plugin.verify(_base_data(key, apiclient_cert_p12=p12, p12_password="wrong"))
    assert result.status == "invalid"
    assert "PKCS#12 解密失败" in result.message


def test_verify_p12_key_mismatch_is_invalid():
    key = _new_key()
    other = _new_key()
    cert = _new_cert(other)
    p12 = _p12_b64(other, cert, "1900000001")
    result = plugin.verify(_base_data(key, apiclient_cert_p12=p12))
    assert result.status == "invalid"
    assert "PKCS#12 中的私钥" in result.message


def test_verify_short_v3_key_only_restricted_with_warning():
    key = _new_key()
    result = plugin.verify(_base_data(key, api_v3_key="short"))
    assert result.status == "restricted"
    assert "APIv3 密钥长度" in result.message


def test_verify_unexpected_exception_is_error():
    original = plugin._parse_private_key
    plugin._parse_private_key = lambda raw: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        result = plugin.verify({"mch_id": "1900000001", "apiclient_key_pem": "x"})
    finally:
        plugin._parse_private_key = original
    assert result.status == "error"
    assert "插件执行异常" in result.message


def test_verify_missing_cryptography_dependency_is_error():
    """依赖缺失是环境问题，不能伪装成「证书无效」。"""
    original = plugin._crypto

    def boom():
        raise plugin.LocalCertError("缺少 cryptography 依赖，无法解析证书")

    plugin._crypto = boom
    try:
        result = plugin.verify({"mch_id": "1900000001", "apiclient_key_pem": "anything"})
    finally:
        plugin._crypto = original
    assert result.status == "error", result
    assert "cryptography" in result.message


def test_validate_reports_missing_and_bad_fields():
    errors = plugin.validate({})
    assert "商户号不能为空" in errors
    assert "商户私钥不能为空" in errors
    errors = plugin.validate({"mch_id": "1", "apiclient_key_pem": "bad"})
    assert any("PEM" in e for e in errors)


def test_actions_require_private_key():
    assert plugin.actions({}) == []
    ids = [a["id"] for a in plugin.actions({"apiclient_key_pem": "x"})]
    assert ids == ["cert_info", "get_platform_certs"]


def test_cert_info_rows_without_leaking_key():
    key = _new_key()
    cert = _new_cert(key)
    data = _base_data(key, cert, serial_no=format(cert.serial_number, "X"))
    result = plugin.run_action("cert_info", {}, data)
    assert result["ok"] is True
    rows = {row["item"]: row["value"] for row in result["rows"]}
    assert rows["证书主题"].endswith(f"CN={CN}")
    assert rows["证书序列号"] == format(cert.serial_number, "X")
    assert rows["公私钥匹配"] == "一致"
    assert rows["序列号比对"] == "一致"
    assert "BEGIN PRIVATE KEY" not in str(result)
    assert _key_pem(key).splitlines()[1] not in str(result)


def test_cert_info_reports_p12():
    key = _new_key()
    cert = _new_cert(key)
    p12 = _p12_b64(key, cert, "1900000001")
    result = plugin.run_action("cert_info", {}, _base_data(key, apiclient_cert_p12=p12))
    rows = {row["item"]: row["value"] for row in result["rows"]}
    assert rows["PKCS#12 私钥"] == "与商户私钥一致"
    assert rows["证书来源"] == "PKCS#12"


def _platform_payload(cert, v3_key):
    nonce = b"123456789012"
    associated = b"certificate"
    ciphertext = AESGCM(v3_key).encrypt(nonce, _cert_pem(cert).encode(), associated)
    return {
        "data": [
            {
                "serial_no": "5157F09EFDC096DE15EBE81A47057A7232F1B8E1",
                "effective_time": "2026-01-01T00:00:00+08:00",
                "expire_time": "2031-01-01T00:00:00+08:00",
                "encrypt_certificate": {
                    "algorithm": "AEAD_AES_256_GCM",
                    "nonce": nonce.decode(),
                    "associated_data": associated.decode(),
                    "ciphertext": base64.b64encode(ciphertext).decode(),
                },
            }
        ]
    }


def test_get_platform_certs_success_and_signature_header():
    key = _new_key()
    cert = _new_cert(key)
    v3_key = "0123456789abcdef0123456789abcdef"
    fake = FakeClient(FakeResponse(_platform_payload(cert, v3_key.encode())))
    data = _base_data(key, serial_no="ABCDEF1234", api_v3_key=v3_key)
    result = _run_with_client(data, fake)
    assert result["ok"] is True, result
    assert result["rows"][0]["serial_no"] == "5157F09EFDC096DE15EBE81A47057A7232F1B8E1"
    assert result["rows"][0]["cert_cn"] == CN
    auth = fake.calls[0]["headers"]["Authorization"]
    assert auth.startswith("WECHATPAY2-SHA256-RSA2048 ")
    assert 'mchid="1900000001"' in auth
    assert 'serial_no="ABCDEF1234"' in auth
    assert "BEGIN PRIVATE KEY" not in str(result)


def test_get_platform_certs_without_v3_key_reports_undecrypted():
    key = _new_key()
    cert = _new_cert(key)
    fake = FakeClient(FakeResponse(_platform_payload(cert, b"0123456789abcdef0123456789abcdef")))
    data = _base_data(key, serial_no="ABCDEF1234")
    result = _run_with_client(data, fake)
    assert result["ok"] is True
    assert "未填 APIv3 密钥" in result["rows"][0]["cert_cn"]


def test_get_platform_certs_requires_serial():
    key = _new_key()
    result = plugin.run_action("get_platform_certs", {}, _base_data(key))
    assert result["ok"] is False
    assert "serial_no" in result["error"]


def test_get_platform_certs_non_json_200_is_error():
    key = _new_key()
    data = _base_data(key, serial_no="ABCDEF1234")
    for payload in ("<html>not json", {}, {"code": "0"}):
        fake = FakeClient(FakeResponse(payload))
        result = _run_with_client(data, fake)
        assert result["ok"] is False, payload
        assert "平台证书" in result["error"]


def test_get_platform_certs_http_error_is_reported():
    key = _new_key()
    fake = FakeClient(FakeResponse({"code": "SIGN_ERROR", "message": "签名错误"}, status=401))
    data = _base_data(key, serial_no="ABCDEF1234")
    result = _run_with_client(data, fake)
    assert result["ok"] is False
    assert "SIGN_ERROR" in result["error"]
    assert "BEGIN PRIVATE KEY" not in result["error"]


def test_get_platform_certs_network_error_is_reported():
    key = _new_key()

    class _Boom:
        def get(self, *args, **kwargs):
            raise RuntimeError("network down")

    data = _base_data(key, serial_no="ABCDEF1234")
    result = _run_with_client(data, _Boom())
    assert result["ok"] is False
    assert "请求微信支付失败" in result["error"]


def test_unknown_action_returns_error():
    result = plugin.run_action("nope", {}, {})
    assert result == {"ok": False, "error": "未知操作"}


def _teardown():
    """关闭沙箱 DB 连接并复原仓库默认路径（必须在删除沙箱之前调用）。"""
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    restored_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    restored_data = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    restored_db = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
    _paths._data_dir_override = restored_override
    db.DATA_DIR = restored_data
    db.DB_PATH = restored_db
    assert _paths._data_dir_override == restored_override, _paths._data_dir_override
    assert db.DATA_DIR == restored_data, db.DATA_DIR
    assert db.DB_PATH == restored_db, db.DB_PATH
    if restored_override is None:
        # 导入前无自定义数据目录时，必须回到仓库默认值而不是已删除的沙箱。
        assert db.DATA_DIR == default_dir, db.DATA_DIR
        assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
    shutil.rmtree(SANDBOX, ignore_errors=True)


teardown_module = _teardown


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    try:
        for test in tests:
            try:
                test()
                print(f"  PASS  {test.__name__}")
                passed += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  FAIL  {test.__name__}: {exc}")
                failed += 1
    finally:
        _teardown()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
