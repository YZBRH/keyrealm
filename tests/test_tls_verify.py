"""TLS 证书校验默认关闭（可开启）与版本策略组合 —— plugin_sdk / tls_store / 注入链。

默认（无 ``_tls_verify``、无环境变量）= **不校验**证书；``on`` 才校验；
TLS **版本**策略（``_tls_version`` / ``VAULT_TLS``）与校验开关互相独立、可组合。

运行：.venv/bin/python tests/test_tls_verify.py
"""
import os
import ssl
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import plugin_sdk, vault_tls_ctx  # noqa: E402

# 插件侧懒查 vault_tls_ctx 走 sys.modules 固定别名（main.py 的注册方式，测试同样注册）
sys.modules.setdefault("vault_tls_ctx", vault_tls_ctx)


class _FakeTransport:
    """替代 TlsPolicyTransport：只记录构造参数，不做真握手。"""

    instances: list[dict] = []

    def __init__(self, **kwargs):
        _FakeTransport.instances.append(kwargs)


class _FakeHttpClient:
    def __init__(self, **kwargs):
        pass

    def close(self):
        pass


def _clean_env():
    """清掉可能影响判定的环境变量（返回 patch.dict 上下文里用）。"""
    return {key: "" for key in ("VAULT_TLS", "VAULT_TLS_VERIFY", "VAULT_HTTP_POOL")}


def test_default_is_no_verify():
    """默认（无注入、无环境变量）不校验证书：ssl_context 关掉主机名与证书检查。"""
    with patch.dict(os.environ, _clean_env()):
        assert plugin_sdk.tls_verify() is False
        context = plugin_sdk.ssl_context()
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False


def test_credential_on_enables_verify():
    """注入 ``_tls_verify="on"`` → 校验开启（CERT_REQUIRED）。"""
    token = vault_tls_ctx.begin_verify("on")
    try:
        with patch.dict(os.environ, _clean_env()):
            assert plugin_sdk.tls_verify() is True
            context = plugin_sdk.ssl_context()
    finally:
        vault_tls_ctx.end_verify(token)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_credential_off_keeps_no_verify():
    """显式 ``off``（覆盖已开启的全局/预设）仍不校验。"""
    token = vault_tls_ctx.begin_verify("off")
    try:
        with patch.dict(os.environ, _clean_env()):
            assert plugin_sdk.tls_verify() is False
    finally:
        vault_tls_ctx.end_verify(token)


def test_env_on_enables_verify():
    """全局默认 ``VAULT_TLS_VERIFY=on``（凭据/预设未指定时）→ 校验开启。"""
    token = vault_tls_ctx.begin_verify(vault_tls_ctx.UNSET)
    try:
        with patch.dict(os.environ, {**_clean_env(), "VAULT_TLS_VERIFY": "on"}):
            assert plugin_sdk.tls_verify() is True
    finally:
        vault_tls_ctx.end_verify(token)


def test_version_policy_still_applied_without_verify():
    """组合：不校验证书时，「TLS 版本」固定 1.1 仍然生效（下限钉在 TLSv1_1）。"""
    version_token = vault_tls_ctx.begin("1.1")
    verify_token = vault_tls_ctx.begin_verify("off")
    try:
        with patch.dict(os.environ, _clean_env()):
            context = plugin_sdk.ssl_context()
    finally:
        vault_tls_ctx.end_verify(verify_token)
        vault_tls_ctx.end(version_token)
    assert context.verify_mode == ssl.CERT_NONE
    assert context.minimum_version == ssl.TLSVersion.TLSv1_1
    assert context.maximum_version == ssl.TLSVersion.TLSv1_1


def _make_client_transport_kwargs():
    """池关掉（VAULT_HTTP_POOL=0）时每次新建，TlsPolicyTransport 必被构造。"""
    _FakeTransport.instances.clear()
    env = {**_clean_env(), "VAULT_HTTP_POOL": "0"}
    with patch.dict(os.environ, env), \
            patch("backend.http_transport.TlsPolicyTransport", _FakeTransport), \
            patch("httpx.Client", _FakeHttpClient):
        with plugin_sdk.make_client() as client:
            pass
    assert _FakeTransport.instances, "make_client 未构造传输层"
    return _FakeTransport.instances[-1]


def test_make_client_default_off():
    """默认（verify=None）→ 不校验证书。"""
    kwargs = _make_client_transport_kwargs()
    assert kwargs["verify"] is False


def test_make_client_explicit_false_unchanged():
    """显式 ``verify=False``（对象存储插件用法）行为不变。"""
    kwargs = _make_client_transport_kwargs()
    with patch.dict(os.environ, {**_clean_env(), "VAULT_HTTP_POOL": "0"}), \
            patch("backend.http_transport.TlsPolicyTransport", _FakeTransport), \
            patch("httpx.Client", _FakeHttpClient):
        with plugin_sdk.make_client(verify=False) as client:
            pass
    assert _FakeTransport.instances[-1]["verify"] is False
    assert kwargs["verify"] is False


def test_make_client_verify_on():
    """注入 ``on`` → make_client 校验开启。"""
    token = vault_tls_ctx.begin_verify("on")
    try:
        kwargs = _make_client_transport_kwargs()
    finally:
        vault_tls_ctx.end_verify(token)
    assert kwargs["verify"] is True


# ── tls_store 解析链（继承链不打 DB：monkeypatch 插件/类别预设层） ──

def _tls_store():
    import backend.tls_store as tls_store
    return tls_store


def test_resolve_verify_credential_level():
    tls_store = _tls_store()
    assert tls_store.resolve_verify({"_tls_verify": "on"}, "llm_openai") == "on"
    assert tls_store.resolve_verify({"_tls_verify": "off"}, "llm_openai") == "off"
    assert tls_store.resolve_verify({"_tls_verify": "junk"}, "llm_openai") is tls_store.UNSET
    assert tls_store.resolve_verify({}, "llm_openai") is tls_store.UNSET


def test_resolve_verify_inherits_preset():
    """凭据未指定 → 插件/类别预设层（monkeypatch 掉 DB 继承）。"""
    tls_store = _tls_store()
    with patch.object(tls_store, "verify_inherited", lambda ctype: "on"):
        assert tls_store.resolve_verify({}, "llm_openai") == "on"
        # 凭据显式 off 压过预设 on
        assert tls_store.resolve_verify({"_tls_verify": "off"}, "llm_openai") == "off"


def test_normalize_verify():
    tls_store = _tls_store()
    assert tls_store.normalize_verify(None) == ""
    assert tls_store.normalize_verify("") == ""
    assert tls_store.normalize_verify("junk") == ""
    assert tls_store.normalize_verify("ON") == "on"
    assert tls_store.normalize_verify("off") == "off"


def main_run():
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
    sys.exit(main_run())
