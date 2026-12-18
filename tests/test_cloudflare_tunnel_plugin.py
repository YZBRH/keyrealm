"""Cloudflare Tunnel 插件单测：格式校验 + 原生边缘握手（协议层打桩，不连真实 Cloudflare）。

边缘应答 fixture（``_EDGE_RETURN_BOOTSTRAP`` / ``_EDGE_RETURN_REJECT``）是 2026-12-18
用假凭据对真实边缘（region1.argotunnel.com:7844）捕获的应答原文：前者是 Bootstrap
应答（answerId=0，content 为 capability 指针），后者是 registerConnection 的拒绝应答
（ConnectionResponse.error，cause="Failed to get tunnel"）。编码器黄金字节
（``_GOLDEN_*``）锁定手写 Cap'n Proto 消息的字节布局，防止回归。
"""
from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT / "plugins" / "cloud" / "cloudflare_tunnel"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(PLUGIN_DIR))

PLUGIN_PATH = PLUGIN_DIR / "plugin.py"
spec = importlib.util.spec_from_file_location("cloudflare_tunnel_plugin_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

import cloudflared_protocol  # noqa: E402  # 与插件同目录，spec 加载时经 sys.path 导入

ACCOUNT_TAG = "0123456789abcdef0123456789abcdef"
ZONE_ID = "fedcba9876543210fedcba9876543210"
TUNNEL_ID = "12345678-1234-1234-1234-123456789abc"
SECRET = base64.b64encode(bytes(range(32))).decode()
DATA = {
    "account_tag": ACCOUNT_TAG,
    "tunnel_id": TUNNEL_ID,
    "tunnel_secret": SECRET,
    "zone_id": ZONE_ID,
}

# ── 真实边缘应答 fixture（假凭据捕获） ──────────────────
_EDGE_RETURN_BOOTSTRAP = bytes.fromhex(
    "000000000b000000000000000100010003000000000000000000000002000100"
    "0000000001000000000000000000000000000000000002000300000000000000"
    "0100000017000000040000000100010001000000000000000000000000000000")
_EDGE_RETURN_REJECT = bytes.fromhex(
    "0000000012000000000000000100010003000000000000000000000002000100"
    "0100000001000000000000000000000000000000000002000400000000000100"
    "2500000007000000000000000100010000000000000000000000000002000100"
    "00ca9a3b00000000010000000000000001000000aa0000004661696c65642074"
    "6f206765742074756e6e656c000000000000000001000100")

# ── 编码器黄金字节（锁定字节布局） ────────────────────────
_GOLDEN_BOOTSTRAP = bytes.fromhex(
    "0000000005000000000000000100010008000000000000000000000001000100"
    "00000000000000000000000000000000")
_GOLDEN_FINISH0 = bytes.fromhex(
    "0000000004000000000000000100010004000000000000000000000001000000"
    "0000000000000000")
_GOLDEN_CALL = bytes.fromhex(
    "000000002f000000000000000100010002000000000000000000000003000300"
    "01000000000000009754e87fec9516f700000000000000000800000001000100"
    "1400000000000200000000000000000000000000010000000000000001000100"
    "0000000000000000000000000000000004000000010003000100000000000000"
    "0000000000000000080000000000020031000000820000003400000001000200"
    "050000000a010000150000000201000030313233343536373839616263646566"
    "3031323334353637383961626364656600000000000000000001020304050607"
    "08090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f1234567812341234"
    "1234123456789abc000000000000000004000000000004000000000000000000"
    "0d00000082000000110000000e000000190000007a0000001d0000003a000000"
    "00112233445566778899aabbccddeeff050000000a0000000000000000000000"
    "00000000000000006b65797265616c6d2d70726f62650000707974686f6e0000")
_FIXED_CLIENT_ID = bytes.fromhex("00112233445566778899aabbccddeeff")


def _patch_probe(monkey_outcome: dict):
    """把插件的边缘探测替换成固定结果，返回还原函数。"""
    original = plugin.cloudflared_protocol.probe_registration
    plugin.cloudflared_protocol.probe_registration = lambda *a, **k: monkey_outcome
    return lambda: setattr(plugin.cloudflared_protocol, "probe_registration", original)


def test_constants_and_manifest():
    # 原生实现走框架代理（sdk.proxy()），模块不再声明 USES_PROXY=False
    assert getattr(plugin, "USES_PROXY", True) is True
    assert not hasattr(plugin, "LOCAL_VERIFY")
    assert not hasattr(plugin, "make_client")
    assert plugin.get_display_summary(DATA) == "Cloudflare Tunnel"
    mf = json.loads(
        (PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert mf["version"] == "1.2.1"
    assert mf["batch_verify"] is False
    assert mf["icon"] == "logo.png"
    keys = [f["key"] for f in mf["fields"]]
    assert keys == ["account_tag", "tunnel_id", "tunnel_secret", "zone_id", "notes"]
    assert "离线" not in mf["description"]


def test_validate_valid_and_optional_zone():
    assert plugin.validate(DATA) == []
    assert plugin.validate({
        "account_tag": ACCOUNT_TAG,
        "tunnel_id": TUNNEL_ID,
        "tunnel_secret": SECRET,
    }) == []
    # 大小写十六进制均接受
    assert plugin.validate({**DATA, "account_tag": ACCOUNT_TAG.upper(),
                            "tunnel_id": TUNNEL_ID.upper()}) == []


def test_validate_missing_and_empty():
    assert plugin.validate(None) == ["配置数据为空"]
    assert plugin.validate({}) == ["配置数据为空"]
    errors = plugin.validate({"account_tag": " ", "tunnel_id": "", "tunnel_secret": " "})
    assert errors == ["Account Tag 不能为空", "Tunnel ID 不能为空", "Tunnel Secret 不能为空"]


def test_validate_bad_account_tag():
    for bad in ("abc", "g" * 32, "0" * 31, "0" * 33):
        errors = plugin.validate({**DATA, "account_tag": bad})
        assert errors == ["Account Tag 应为 32 位十六进制字符"], (bad, errors)


def test_validate_bad_tunnel_id():
    for bad in ("not-a-uuid", "12345678123412341234123456789abc",
                "12345678-1234-1234-1234-123456789abg", "12345678-1234-1234-1234"):
        errors = plugin.validate({**DATA, "tunnel_id": bad})
        assert errors == ["Tunnel ID 应为标准 UUID（8-4-4-4-12 位十六进制）"], (bad, errors)


def test_validate_bad_tunnel_secret():
    cases = (
        "not-base64",
        base64.b64encode(b"\x01" * 31).decode(),
        base64.b64encode(b"\x01" * 33).decode(),
        base64.b64encode(b"\x01" * 16).decode(),
        "A" * 43,          # 缺 padding
        "A" * 43 + "===",  # 非法 padding
        "A" * 42 + "-=",   # 非标准 base64 字符
    )
    for bad in cases:
        errors = plugin.validate({**DATA, "tunnel_secret": bad})
        assert errors == [
            "Tunnel Secret 应为 Base64 编码的 32 字节密钥（通常为 44 个字符）"], (bad, errors)


def test_validate_bad_zone_id():
    errors = plugin.validate({**DATA, "zone_id": "short"})
    assert errors == ["Zone ID 应为 32 位十六进制字符"]


def test_verify_invalid_format_short_circuits_before_probe():
    called = []
    restore = _patch_probe({})
    original = plugin.cloudflared_protocol.probe_registration

    def spy(*args, **kwargs):
        called.append(args)
        return original(*args, **kwargs)

    plugin.cloudflared_protocol.probe_registration = spy
    try:
        result = plugin.verify({**DATA, "tunnel_secret": "definitely-not-a-valid-secret"})
        assert result.status == "invalid", result
        assert "Tunnel Secret" in result.message
        assert not called  # 格式不过不发起任何网络行为
        assert plugin.verify({}).status == "invalid"
    finally:
        restore()


def test_verify_registered_maps_valid_with_location():
    restore = _patch_probe({"kind": "registered", "location": "LAX",
                            "uuid": "aa" * 16, "remotely_managed": False})
    try:
        result = plugin.verify(DATA)
        assert result.status == "valid", result
        assert "LAX" in result.message
        assert result.account_info == {"tunnel_id": TUNNEL_ID, "edge_location": "LAX"}
        assert SECRET not in result.message
    finally:
        restore()


def test_verify_rejected_maps_invalid_and_masks_secret_echo():
    restore = _patch_probe({"kind": "rejected",
                            "detail": f"bad credentials {SECRET} near tunnel"})
    try:
        result = plugin.verify(DATA)
        assert result.status == "invalid", result
        assert SECRET not in result.message
        assert "bad credentials" in result.message  # 非敏感上下文保留
    finally:
        restore()


def test_verify_error_maps_error():
    restore = _patch_probe({"kind": "error", "detail": "无法连接 Cloudflare 边缘"})
    try:
        result = plugin.verify(DATA)
        assert result.status == "error", result
        assert "无法确认" in result.message
    finally:
        restore()


def test_probe_registration_without_h2_is_error():
    original = cloudflared_protocol._h2_connection
    cloudflared_protocol._h2_connection = None
    try:
        outcome = cloudflared_protocol.probe_registration(
            ACCOUNT_TAG, TUNNEL_ID, SECRET, timeout_s=3)
    finally:
        cloudflared_protocol._h2_connection = original
    assert outcome["kind"] == "error"
    assert "HTTP/2" in outcome["detail"]


def _decode_register_call(raw: bytes) -> dict:
    """从 registerConnection Call 中解出 ClientInfo（clientId / version / arch）。"""
    view = cloudflared_protocol._MessageView(raw)
    _, m_start, m_data, _ = view.deref_struct(0, 0)
    _, call_start, call_data, _ = view.deref_struct(0, m_start + m_data)
    # Call.ptr1 = params (Payload) → content (Params)
    _, payload_start, _, _ = view.deref_struct(0, call_start + call_data + 1)
    _, params_start, params_data, _ = view.deref_struct(0, payload_start)
    # Params.ptr2 = options (ConnectionOptions) → ptr0 = client (ClientInfo)
    _, opts_start, opts_data, _ = view.deref_struct(
        0, params_start + params_data + 2)
    _, client_start, client_data, _ = view.deref_struct(0, opts_start + opts_data)
    ptr_base = client_start + client_data
    return {
        "client_id": view.read_data(0, ptr_base),
        "version": view.read_text(0, ptr_base + 2),
        "arch": view.read_text(0, ptr_base + 3),
    }


def test_encoder_golden_bytes():
    assert cloudflared_protocol.build_bootstrap_message() == _GOLDEN_BOOTSTRAP
    assert cloudflared_protocol.build_finish_message(0) == _GOLDEN_FINISH0
    call = cloudflared_protocol.build_register_connection_call(
        ACCOUNT_TAG, base64.b64decode(SECRET), TUNNEL_ID,
        conn_index=0, client_id=_FIXED_CLIENT_ID, version="keyrealm-probe")
    assert call == _GOLDEN_CALL
    decoded = _decode_register_call(call)
    assert decoded == {
        "client_id": _FIXED_CLIENT_ID,
        "version": "keyrealm-probe",
        "arch": "python",
    }


def test_register_call_client_id_defaults_to_random_uuid4():
    secret_bytes = base64.b64decode(SECRET)
    first = _decode_register_call(
        cloudflared_protocol.build_register_connection_call(
            ACCOUNT_TAG, secret_bytes, TUNNEL_ID))
    second = _decode_register_call(
        cloudflared_protocol.build_register_connection_call(
            ACCOUNT_TAG, secret_bytes, TUNNEL_ID))
    for decoded in (first, second):
        cid = decoded["client_id"]
        assert len(cid) == 16
        assert cid != b"\x00" * 16  # 非空原始 UUID
        assert cid[6] >> 4 == 4    # UUID v4
        assert cid[8] >> 6 == 2    # RFC 4122 variant
        assert decoded["version"] == "keyrealm-probe"
        assert decoded["arch"] == "python"
    assert first["client_id"] != second["client_id"]


def test_register_call_client_id_override_and_validation():
    secret_bytes = base64.b64decode(SECRET)
    fixed = bytes.fromhex("00112233445566778899aabbccddeeff")
    decoded = _decode_register_call(
        cloudflared_protocol.build_register_connection_call(
            ACCOUNT_TAG, secret_bytes, TUNNEL_ID, client_id=fixed))
    assert decoded["client_id"] == fixed
    # 空值按未传处理（自动生成合法 16 字节）
    auto = _decode_register_call(
        cloudflared_protocol.build_register_connection_call(
            ACCOUNT_TAG, secret_bytes, TUNNEL_ID, client_id=b""))
    assert len(auto["client_id"]) == 16
    # 非 16 字节的显式值显式拒绝
    try:
        cloudflared_protocol.build_register_connection_call(
            ACCOUNT_TAG, secret_bytes, TUNNEL_ID, client_id=b"\x01" * 15)
    except cloudflared_protocol.EdgeProtocolError:
        pass
    else:
        raise AssertionError("非法长度的 client_id 应被拒绝")


def test_decoder_parses_real_edge_rejection():
    """真实边缘拒绝应答（假凭据捕获）→ 提取 cause="Failed to get tunnel"。"""
    parsed = cloudflared_protocol.parse_edge_message(
        cloudflared_protocol._MessageView(_EDGE_RETURN_REJECT))
    assert parsed["answer_id"] == 1
    assert parsed["results"]["kind"] == "error"
    assert parsed["results"]["cause"] == "Failed to get tunnel"


def test_decoder_ignores_bootstrap_return():
    parsed = cloudflared_protocol.parse_edge_message(
        cloudflared_protocol._MessageView(_EDGE_RETURN_BOOTSTRAP))
    assert parsed["answer_id"] == 0
    assert parsed["results"] is None


def test_decoder_rejects_garbage():
    for bad in (b"", b"\x00", b"\xff" * 8, b"not a capnp message at all....."):
        try:
            cloudflared_protocol.parse_edge_message(
                cloudflared_protocol._MessageView(bad))
        except (cloudflared_protocol.EdgeProtocolError, ValueError):
            continue
        raise AssertionError(f"应拒绝垃圾输入: {bad!r}")


def test_actions_probe_success_and_unknown():
    assert plugin.actions(None) == []
    assert plugin.actions({}) == []
    assert plugin.actions({"account_tag": ACCOUNT_TAG}) == []
    acts = plugin.actions(DATA)
    assert [a["id"] for a in acts] == ["probe"]
    assert acts[0]["kind"] == "list"

    restore = _patch_probe({"kind": "registered", "location": "HKG",
                            "uuid": "bb" * 16, "remotely_managed": False})
    try:
        result = plugin.run_action("probe", {}, DATA)
        assert result["ok"] is True, result
        fields = {row["item"]: row["value"] for row in result["rows"]}
        assert "有效" in fields["结果"]
        assert fields["Tunnel ID"] == TUNNEL_ID
        assert SECRET not in json.dumps(result, ensure_ascii=False)
    finally:
        restore()

    result = plugin.run_action("unknown", {}, DATA)
    assert result["ok"] is False
    assert "未知操作" in result["error"]


def test_batch_verify_excludes_cloudflare_tunnel():
    """manifest batch_verify=false 生效：批处理排除该插件，其它插件保持可批量。"""
    from backend import plugin_manager, scheduler

    plugin_rows = []
    for path in sorted((ROOT / "plugins").glob("*/*/manifest.json")):
        mf = json.loads(path.read_text(encoding="utf-8"))
        plugin_rows.append({
            "credential_type": mf["credential_type"],
            "batch_verify": 0 if mf.get("batch_verify") is False else 1,
        })

    original_list_plugins = plugin_manager.db.list_plugins
    original_read_disabled = plugin_manager._read_disabled
    plugin_manager.db.list_plugins = lambda: plugin_rows
    plugin_manager._read_disabled = lambda: set()
    try:
        batchable = plugin_manager.batchable_types()
    finally:
        plugin_manager.db.list_plugins = original_list_plugins
        plugin_manager._read_disabled = original_read_disabled
    assert "cloud_cloudflare_tunnel" not in batchable
    assert "api_cursor" in batchable
    assert "dev_gitee" in batchable

    events = []
    original_list_creds = scheduler.db.list_credentials
    original_batchable = scheduler.plugin_manager.batchable_types
    original_push = scheduler._push_event
    scheduler.db.list_credentials = lambda **kwargs: [
        {"id": 1, "name": "cf", "credential_type": "cloud_cloudflare_tunnel"}]
    scheduler.plugin_manager.batchable_types = lambda: batchable
    scheduler._push_event = lambda name, detail: events.append((name, detail))
    try:
        total = scheduler.batch_verify(scope="all")
    finally:
        scheduler.db.list_credentials = original_list_creds
        scheduler.plugin_manager.batchable_types = original_batchable
        scheduler._push_event = original_push
    assert total == 0
    done = [detail for name, detail in events if name == "vault:batch_verify_done"]
    assert done and done[-1]["total"] == 0 and done[-1]["skipped"] == 1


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
