"""New API 插件：Key 信息 / 额度换算 / 模型过滤测试（不联网）。

运行：.venv/bin/python tests/test_newapi_key_info.py
"""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "llm"))

_spec = importlib.util.spec_from_file_location(
    "newapi_plugin", ROOT / "plugins" / "llm" / "newapi" / "plugin.py")
newapi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(newapi)

from backend.plugin_sdk import VerifyResult  # noqa: E402


class _FakeClient:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.urls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None):
        self.urls.append(url)
        return self.responses.get(url, httpx.Response(404))


def _status_cny():
    return {"quota_per_unit": 500000, "quota_display_type": "CNY",
            "usd_exchange_rate": 1, "version": "v1.0.0-rc.50"}


def test_url_normalization():
    assert newapi._api_base({"base_url": "https://host"}) == "https://host/v1"
    assert newapi._api_base({"base_url": "https://host/"}) == "https://host/v1"
    assert newapi._api_base({"base_url": "https://host/v1"}) == "https://host/v1"
    assert newapi._api_base({"base_url": "https://host/v1/"}) == "https://host/v1"
    assert newapi._api_base({"base_url": "https://host/api/v1"}) == "https://host/api/v1"
    assert newapi._root_candidates({"base_url": "https://host"}) == ["https://host"]
    assert newapi._root_candidates({"base_url": "https://host/v1"}) == ["https://host"]
    assert newapi._root_candidates({"base_url": "https://host/api/v1"}) == [
        "https://host/api", "https://host"]


def test_parse_key_info_rejects_unexpected_payload():
    assert newapi._parse_key_info("<html>") is None
    assert newapi._parse_key_info({"data": {"foo": 1}}) is None
    assert newapi._parse_key_info({"data": {"object": "token_usage"}}) == {
        "object": "token_usage"}


def test_apply_key_info_limited():
    info = {}
    newapi._apply_key_info(info, {
        "name": "k1",
        "expires_at": 0,
        "unlimited_quota": False,
        "total_granted": 1000000,
        "total_used": 250000,
        "total_available": 750000,
        "model_limits_enabled": True,
        "model_limits": {"gpt-5": True, "claude-*": True},
    }, {"quota_per_unit": 500000, "quota_display_type": "USD"})
    assert "key_name" not in info
    assert info["到期时间"] == "永不过期"
    assert info["模型限制"] == "2 个"
    assert info["已用额度"] == "0.50 USD"
    assert info["balance"] == 1.5
    assert info["currency"] == "USD"
    assert info["usage_rate"] == 0.25
    assert list(info)[-1] == "到期时间"


def test_apply_key_info_unlimited_uses_user_quota():
    info = {}
    newapi._apply_key_info(info, {
        "name": "k2",
        "expires_at": 1795010698,
        "unlimited_quota": True,
        "total_granted": 0,
        "total_used": 14779800,
        "total_available": -14779800,
        "user_quota": {"total_available": 60220200, "total_used": 14779800},
    }, _status_cny())
    assert info["plan"] == "不限额度"
    assert info["已用额度"] == "29.56 CNY"
    assert round(info["balance"], 2) == 120.44
    assert info["currency"] == "CNY"
    assert info["到期时间"].startswith("20")


def test_apply_key_info_unlimited_without_user_quota():
    info = {}
    newapi._apply_key_info(info, {
        "name": "k3", "unlimited_quota": True,
        "total_available": -692481559,
    }, {"quota_per_unit": 500000, "quota_display_type": "USD"})
    assert info["plan"] == "不限额度"
    assert "balance" not in info


def test_quota_amount_tokens_not_gated():
    amount, currency = newapi._quota_amount(60_000_000, {"quota_display_type": "TOKENS"})
    assert (amount, currency) == (60_000_000.0, "tokens")
    info = {}
    assert newapi._set_balance(info, 60_000_000, {"quota_display_type": "TOKENS"})
    assert info["balance"] == 60_000_000.0


def test_fetch_key_info_parses_usage_endpoint():
    newapi._key_info_cache.clear()
    client = _FakeClient({
        "https://host/api/usage/token/": httpx.Response(200, json={
            "code": True, "message": "ok", "data": {"object": "token_usage", "name": "x"},
        }),
    })
    with patch.object(newapi, "make_client", lambda *a, **k: client):
        info = newapi._fetch_key_info({"api_key": "sk-test", "base_url": "https://host"})
    assert info["name"] == "x"
    assert client.urls == ["https://host/api/usage/token/"]


def test_fetch_billing_sentinel_and_fallback():
    newapi._key_info_cache.clear()
    client = _FakeClient({
        "https://host/dashboard/billing/subscription": httpx.Response(200, json={
            "hard_limit_usd": 100000000, "soft_limit_usd": 100000000,
        }),
    })
    with patch.object(newapi, "make_client", lambda *a, **k: client):
        assert newapi._fetch_billing({"base_url": "https://host"}, "k") == {
            "unlimited": True}

    client = _FakeClient({
        "https://host/dashboard/billing/subscription": httpx.Response(200, json={
            "hard_limit_usd": 10, "soft_limit_usd": 10,
        }),
        "https://host/dashboard/billing/usage": httpx.Response(200, json={
            "total_usage": 250,
        }),
    })
    with patch.object(newapi, "make_client", lambda *a, **k: client):
        billing = newapi._fetch_billing({"base_url": "https://host"}, "k")
    assert billing == {"balance": 7.5, "currency": "USD", "usage_rate": 0.25}


def _models():
    return [
        {"id": "gpt-5", "supported_endpoint_types": ["openai"]},
        {"id": "claude-x", "supported_endpoint_types": ["anthropic"]},
        {"id": "seedance-2.5", "supported_endpoint_types": ["openai-video"]},
        {"id": "text-embedding-3", "supported_endpoint_types": ["embeddings"]},
        {"id": "old-embed-model"},
        {"id": "old-chat-model"},
    ]


def test_list_models_filters_by_key_limits():
    newapi._key_info_cache.clear()
    with patch.object(newapi, "model_items", lambda *a, **k: _models()), \
            patch.object(newapi, "_fetch_key_info", lambda data: {
                "model_limits_enabled": True,
                "model_limits": {"gpt-5": True, "claude-*": True},
            }):
        assert newapi.list_models({"api_key": "k", "base_url": "https://host"}) == [
            "claude-x", "gpt-5"]


def test_list_models_without_limits_keeps_all_models():
    """不按模态过滤：视频 / 图片 / 嵌入模型只要在 Key 分组内就照常返回。"""
    with patch.object(newapi, "model_items", lambda *a, **k: _models()), \
            patch.object(newapi, "_fetch_key_info", lambda data: {
                "model_limits_enabled": False, "model_limits": {},
            }):
        assert newapi.list_models({"api_key": "k", "base_url": "https://host"}) == [
            "claude-x", "gpt-5", "old-chat-model", "old-embed-model",
            "seedance-2.5", "text-embedding-3"]


def test_list_models_empty_limit_list_returns_none():
    with patch.object(newapi, "model_items", lambda *a, **k: _models()), \
            patch.object(newapi, "_fetch_key_info", lambda data: {
                "model_limits_enabled": True, "model_limits": {},
            }):
        assert newapi.list_models({"api_key": "k", "base_url": "https://host"}) == []


def test_verify_prefers_key_info_over_billing():
    key_info = {
        "name": "k", "expires_at": 0, "unlimited_quota": False,
        "total_granted": 1000000, "total_used": 250000, "total_available": 750000,
    }
    with patch.object(newapi, "probe_openai_models",
                      lambda base, key: VerifyResult(status="valid", message="凭证有效")), \
            patch.object(newapi, "_fetch_key_info", lambda data: key_info), \
            patch.object(newapi, "_fetch_site_status", lambda data: _status_cny()), \
            patch.object(newapi, "_fetch_billing",
                         lambda *a: (_ for _ in ()).throw(AssertionError("不应调用 billing"))):
        result = newapi.verify({"api_key": "k", "base_url": "https://host"})
    assert result.status == "valid"
    assert result.account_info["balance"] == 1.5
    assert result.account_info["已用额度"] == "0.50 CNY"


def test_verify_falls_back_to_billing():
    with patch.object(newapi, "probe_openai_models",
                      lambda base, key: VerifyResult(status="valid", message="凭证有效")), \
            patch.object(newapi, "_fetch_key_info", lambda data: None), \
            patch.object(newapi, "_fetch_billing", lambda data, key: {
                "balance": 7.5, "currency": "USD", "usage_rate": 0.25}):
        result = newapi.verify({"api_key": "k", "base_url": "https://host"})
    assert result.account_info == {"balance": 7.5, "currency": "USD", "usage_rate": 0.25}


def test_verify_probes_normalized_api_base():
    seen = {}

    def fake_probe(base, key):
        seen["base"] = base
        return VerifyResult(status="valid", message="凭证有效")

    with patch.object(newapi, "probe_openai_models", fake_probe), \
            patch.object(newapi, "_fetch_key_info", lambda data: None), \
            patch.object(newapi, "_fetch_billing", lambda data, key: None):
        newapi.verify({"api_key": "k", "base_url": "https://host"})
    assert seen["base"] == "https://host/v1"


def test_quota_probe_normalizes_base():
    captured = {}
    with patch.object(newapi, "_generic_quota_probe",
                      lambda data: captured.update(data) or None):
        newapi.quota_probe({"api_key": "k", "base_url": "https://host"})
    assert captured["base_url"] == "https://host/v1"


def test_cache_put_expires_bad_entries_and_caps_fresh_entries():
    cache = {i: (ts, None) for i, ts in enumerate((0, True, "bad", float("nan"), float("inf"), 10**400))}
    with patch.object(newapi.time, "monotonic", return_value=100):
        newapi._cache_put(cache, "first", {}, 60)
        assert list(cache) == ["first"]
        for i in range(256):
            newapi._cache_put(cache, i, {}, 60)
    assert len(cache) == 256 and "first" not in cache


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
