"""Apple APNs（pki_apns）插件单测：本地解析 .p8、曲线校验、ES256 试签与 JWT 组装。

本插件**全程本地、不发起任何 HTTP**，因此不需要 FakeClient / FakeResponse；
测试里用 ``cryptography`` 现场生成 EC 密钥，明确断言插件没有引入 ``make_client``，
确保「不联网」这一前提。
"""
import base64
import importlib.util
import json
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "apns_plugin_test", ROOT / "plugins" / "pki" / "apns" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

KEY_ID = "F45HWHCVJV"
TEAM_ID = "TEAM123456"


# ── 测试用密钥 ─────────────────────────────────────────

def _gen_p256():
    key = ec.generate_private_key(ec.SECP256R1())
    return key, key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _gen_p256_sec1():
    key = ec.generate_private_key(ec.SECP256R1())
    return key, key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()


def _gen_p384_pem():
    key = ec.generate_private_key(ec.SECP384R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _gen_rsa_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _data(pem, **overrides):
    data = {
        "key_id": KEY_ID,
        "team_id": "",
        "bundle_id": "",
        "auth_key_p8": pem,
        "environment": "production",
    }
    data.update(overrides)
    return data


def _nonce_free(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


# ── 元信息 ─────────────────────────────────────────────

def test_module_is_local_only():
    assert plugin.NAME == "Apple APNs"
    assert plugin.USES_PROXY is False
    assert not hasattr(plugin, "make_client")


def test_manifest_fields():
    manifest = json.loads(
        (ROOT / "plugins" / "pki" / "apns" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["credential_type"] == "pki_apns"
    assert manifest["name"] == "Apple APNs"
    assert manifest["version"] == "1.0.0"
    fields = {field["key"]: field for field in manifest["fields"]}
    assert fields["key_id"]["required"] is True
    assert fields["auth_key_p8"]["required"] is True
    assert fields["auth_key_p8"]["sensitive"] is True
    assert fields["auth_key_p8"]["type"] == "password"
    assert fields["environment"]["default"] == "production"
    assert [item["value"] for item in fields["environment"]["options"]] == [
        "production", "development"]
    assert fields["team_id"]["required"] is False
    assert fields["bundle_id"]["required"] is False


# ── verify：valid 分支 ─────────────────────────────────

def test_verify_valid_pkcs8():
    _, pem = _gen_p256()
    result = plugin.verify(_data(pem, team_id=TEAM_ID, bundle_id="com.example.app"))
    assert result.status == "valid"
    # 附加信息只回一个键，其余细节在「密钥信息」操作里。
    assert result.account_info == {"key_id": KEY_ID}
    assert "未联网" in result.message
    detail = plugin.run_action("key_info", {}, _data(
        pem, team_id=TEAM_ID, bundle_id="com.example.app"))
    rows = {row["item"]: row["value"] for row in detail["rows"]}
    assert rows["曲线"] == "prime256v1 (P-256)"
    assert rows["位长"] == "256 位"
    assert rows["Team ID"] == "已填写"
    assert rows["Bundle ID"] == "com.example.app"
    assert json.loads(rows["JWT 头"]) == {"alg": "ES256", "kid": KEY_ID}


def test_verify_valid_sec1():
    _, pem = _gen_p256_sec1()
    assert "BEGIN EC PRIVATE KEY" in pem
    result = plugin.verify(_data(pem))
    assert result.status == "valid"
    assert result.account_info == {"key_id": KEY_ID}


def test_verify_single_line_and_literal_newline():
    _, pem = _gen_p256()
    variants = [
        pem.replace("\n", ""),          # 换行被完全吃掉
        pem.replace("\n", " "),         # 换行压成空格
        pem.replace("\n", "\\n"),       # 字面 \n
    ]
    for variant in variants:
        result = plugin.verify(_data(variant))
        assert result.status == "valid", variant[:20]


# ── verify：invalid 分支 ───────────────────────────────

def test_verify_wrong_curve():
    pem = _gen_p384_pem()
    result = plugin.verify(_data(pem))
    assert result.status == "invalid"
    assert "P-256" in result.message


def test_verify_rsa_key():
    pem = _gen_rsa_pem()
    result = plugin.verify(_data(pem))
    assert result.status == "invalid"
    assert "不是 EC 私钥" in result.message


def test_verify_non_pem():
    for raw in ("hello world", "SECRET-BUT-NOT-A-KEY", "{}"):
        result = plugin.verify(_data(raw))
        assert result.status == "invalid"
        assert "私钥" in result.message or "JSON" in result.message


def test_verify_json_like_content():
    result = plugin.verify(_data('{"private_key": "abc"}'))
    assert result.status == "invalid"
    assert "JSON" in result.message


def test_verify_missing_fields():
    result = plugin.verify({})
    assert result.status == "invalid"
    assert "缺少必填字段" in result.message


# ── verify：error 分支（缺依赖）────────────────────────

def test_verify_dependency_missing_is_error():
    _, pem = _gen_p256()
    original = plugin._crypto

    def _boom():
        raise plugin.ApnsDependencyError("缺少 cryptography 依赖，无法解析 .p8 私钥")

    plugin._crypto = _boom
    try:
        result = plugin.verify(_data(pem))
    finally:
        plugin._crypto = original
    assert result.status == "error"
    assert "cryptography" in result.message


# ── 不泄露私钥 ─────────────────────────────────────────

def test_verify_does_not_echo_private_key():
    _, pem = _gen_p256()
    body = "".join(pem.splitlines()[1:-1])[:48]
    result = plugin.verify(_data(pem, team_id=TEAM_ID))
    assert "BEGIN PRIVATE KEY" not in result.message
    serialized = json.dumps(result.account_info, ensure_ascii=False)
    assert "BEGIN PRIVATE KEY" not in serialized
    assert body not in result.message
    assert body not in serialized


# ── JWT 组装 ───────────────────────────────────────────

def test_build_jwt_es256():
    key, _ = _gen_p256()
    token, header, payload, sig_raw = plugin._build_jwt(
        key, KEY_ID, TEAM_ID, now=1700000000)
    assert header == {"alg": "ES256", "kid": KEY_ID}
    assert payload == {"iss": TEAM_ID, "iat": 1700000000}
    assert len(sig_raw) == 64
    parts = token.split(".")
    assert len(parts) == 3
    assert _nonce_free(parts[0]) == json.dumps(header, separators=(",", ":")).encode()
    assert _nonce_free(parts[1]) == json.dumps(payload, separators=(",", ":")).encode()
    assert parts[2] == base64.urlsafe_b64encode(sig_raw).rstrip(b"=").decode()
    # JOSE ES256 签名（R||S）必须能用公钥按 DER 形式验签
    der = encode_dss_signature(
        int.from_bytes(sig_raw[:32], "big"), int.from_bytes(sig_raw[32:], "big"))
    key.public_key().verify(
        der, (parts[0] + "." + parts[1]).encode("ascii"), ec.ECDSA(hashes.SHA256()))


def test_jwt_preview_action():
    _, pem = _gen_p256()
    result = plugin.run_action("jwt_preview", {}, _data(pem, team_id=TEAM_ID))
    assert result["ok"] is True
    rows = {row["item"]: row["value"] for row in result["rows"]}
    assert json.loads(rows["Header"]) == {"alg": "ES256", "kid": KEY_ID}
    assert json.loads(rows["Payload"])["iss"] == TEAM_ID
    assert rows["签名长度"].startswith("64 字节")
    assert "未联网" in rows["说明"]
    # token 只给掩码，绝不是完整 token
    assert "…" in rows["Token 预览"]
    assert len(rows["Token 预览"]) <= 15


def test_jwt_preview_requires_team_id():
    _, pem = _gen_p256()
    result = plugin.run_action("jwt_preview", {}, _data(pem))
    assert result["ok"] is False
    assert "Team ID" in result["error"]
    # Team ID 齐全但私钥坏掉时，也要走错误分支
    bad = plugin.run_action("jwt_preview", {}, _data("not-a-key", team_id=TEAM_ID))
    assert bad["ok"] is False
    assert "私钥" in bad["error"]


# ── 密钥信息与操作声明 ─────────────────────────────────

def test_key_info_action():
    _, pem = _gen_p256()
    result = plugin.run_action("key_info", {}, _data(
        pem, team_id=TEAM_ID, bundle_id="com.example.app"))
    assert result["ok"] is True
    rows = {row["item"]: row["value"] for row in result["rows"]}
    assert rows["曲线"] == "prime256v1 (P-256)"
    assert rows["位长"] == "256 位"
    assert rows["Key ID"] == KEY_ID
    assert rows["JWT 头"] == json.dumps(
        {"alg": "ES256", "kid": KEY_ID}, separators=(",", ":"))
    assert rows["Bundle ID"] == "com.example.app"
    assert rows["可组 JWT"].startswith("是")

    no_team = plugin.run_action("key_info", {}, _data(pem))
    no_team_rows = {row["item"]: row["value"] for row in no_team["rows"]}
    assert no_team_rows["可组 JWT"].startswith("否")


def test_actions_declaration():
    _, pem = _gen_p256()
    with_team = plugin.actions(_data(pem, team_id=TEAM_ID))
    assert [item["id"] for item in with_team] == ["key_info", "jwt_preview"]
    without_team = plugin.actions(_data(pem))
    assert [item["id"] for item in without_team] == ["key_info"]
    assert plugin.actions({}) == []


def test_run_action_unknown_and_invalid_key():
    _, pem = _gen_p256()
    unknown = plugin.run_action("nope", {}, _data(pem))
    assert unknown["ok"] is False and "未知操作" in unknown["error"]
    bad = plugin.run_action("key_info", {}, _data("not-a-key"))
    assert bad["ok"] is False
    assert "私钥" in bad["error"]


# ── validate / display ─────────────────────────────────

def test_validate():
    _, pem = _gen_p256()
    assert plugin.validate(_data(pem)) == []
    assert plugin.validate(None) == ["配置数据为空"]
    missing = plugin.validate({"key_id": "", "auth_key_p8": ""})
    assert "Key ID 不能为空" in missing
    assert any("AuthKey" in item for item in missing)
    bad_env = plugin.validate(_data(pem, environment="sandbox"))
    assert any("environment" in item for item in bad_env)
    spaced = plugin.validate(_data(pem, key_id="F45 HWH"))
    assert any("空白" in item for item in spaced)


def test_display_summary():
    _, pem = _gen_p256()
    summary = plugin.get_display_summary(_data(pem, environment="development"))
    assert KEY_ID in summary
    assert "开发" in summary
    assert "BEGIN" not in summary
    assert plugin.get_display_summary({}) == "Apple APNs"


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {exc}")
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
