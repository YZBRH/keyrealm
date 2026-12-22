"""OpenAI ChatGPT 登录态（Codex）模型清单测试（不联网、不用真实 token）。

覆盖：动态发现官方 Codex CLI 最新版本（npm registry）、TTL 缓存（成功 / 失败）、
本机旧版本被已知下界覆盖、新版本优先、API 目录返回 gpt-6.3、API 失败回退 CLI 缓存、
force 穿透版本缓存，以及 API Key 模式不经过 Codex 版本逻辑。
"""
from __future__ import annotations

import base64
import importlib.util
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "llm"))

_spec = importlib.util.spec_from_file_location(
    "openai_plugin_models", ROOT / "plugins" / "llm" / "openai" / "plugin.py")
oa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(oa)


def _reset_version_cache():
    oa._codex_version_cache["version"] = ""
    oa._codex_version_cache["expires_at"] = 0.0


def _jwt(claims: dict) -> str:
    def enc(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


def _chatgpt_data():
    token = _jwt({
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct-1",
            "chatgpt_plan_type": "plus",
        }
    })
    return {"auth_mode": "chatgpt", "access_token": token}, token


class _FakeClient:
    def __init__(self, routes: dict, calls: list):
        self.routes = routes
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        route = self.routes.get(url)
        if isinstance(route, Exception):
            raise route
        return route


def _fake_make_client(routes: dict, calls: list, factory_calls: list | None = None):
    def factory(*args, **kwargs):
        if factory_calls is not None:
            factory_calls.append({"args": args, **kwargs})
        return _FakeClient(routes, calls)
    return factory


def _codex_models_payload(*slugs_and_vis):
    return {
        "models": [
            {"slug": slug, "visibility": vis, "supported_in_api": True}
            for slug, vis in slugs_and_vis
        ]
    }


# ── 动态版本源与缓存 ──────────────────────────────────────

def test_latest_version_fetched_once_and_cached_with_ttl():
    _reset_version_cache()
    calls = []
    factory_calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.Response(200, json={"version": "0.179.0"}),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls, factory_calls)):
        with patch.object(oa.time, "time", return_value=1000.0):
            assert oa._codex_latest_version() == "0.179.0"
            assert oa._codex_latest_version() == "0.179.0"
        assert len(calls) == 1
        assert factory_calls[0]["request_timeout"] == oa._CODEX_LATEST_VERSION_TIMEOUT
        headers = calls[0].get("headers") or {}
        assert headers.get("Accept") == "application/json"
        assert not any(k.lower() == "authorization" for k in headers)
        with patch.object(oa.time, "time",
                          return_value=1000.0 + oa._CODEX_LATEST_VERSION_TTL - 1):
            assert oa._codex_latest_version() == "0.179.0"
        assert len(calls) == 1
        with patch.object(oa.time, "time",
                          return_value=1000.0 + oa._CODEX_LATEST_VERSION_TTL):
            assert oa._codex_latest_version() == "0.179.0"
        assert len(calls) == 2
        # force 穿透 TTL
        with patch.object(oa.time, "time", return_value=1001.0):
            assert oa._codex_latest_version(force=True) == "0.179.0"
        assert len(calls) == 3


def test_latest_version_failure_cached_and_rejected_values():
    _reset_version_cache()
    calls = []
    routes = {oa._CODEX_LATEST_VERSION_URL: httpx.Response(503, text="unavailable")}
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)):
        with patch.object(oa.time, "time", return_value=2000.0):
            assert oa._codex_latest_version() == ""
            assert oa._codex_latest_version() == ""
            assert len(calls) == 1
        with patch.object(oa.time, "time",
                          return_value=2000.0 + oa._CODEX_LATEST_VERSION_FAIL_TTL):
            assert oa._codex_latest_version() == ""
            assert len(calls) == 2

    for bad_route in (
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"version": "v0.179.0"}),
        httpx.Response(200, json={"version": "0.179"}),
        httpx.Response(200, json={"version": "garbage"}),
        httpx.ConnectError("boom"),
    ):
        calls = []
        with patch.object(oa, "make_client", _fake_make_client(
                {oa._CODEX_LATEST_VERSION_URL: bad_route}, calls)):
            assert oa._fetch_codex_latest_version() == ""


# ── client_version 选择 ───────────────────────────────────

def test_client_version_prefers_dynamic_latest_over_old_local():
    _reset_version_cache()
    with patch.object(oa, "_codex_latest_version", return_value="0.179.0"), \
            patch.object(oa, "_detect_local_codex_version", return_value="0.162.1"):
        assert oa._codex_client_version() == "0.179.0"


def test_client_version_old_local_and_source_failure_use_known_floor():
    _reset_version_cache()
    with patch.object(oa, "_fetch_codex_latest_version", return_value="") as fetch, \
            patch.object(oa, "_detect_local_codex_version", return_value="0.162.1"):
        with patch.object(oa.time, "time", return_value=3000.0):
            assert oa._codex_client_version() == "0.166.0"
            assert oa._codex_client_version() == "0.166.0"
        assert fetch.call_count == 1
        with patch.object(oa.time, "time",
                          return_value=3000.0 + oa._CODEX_LATEST_VERSION_FAIL_TTL):
            assert oa._codex_client_version() == "0.166.0"
        assert fetch.call_count == 2


def test_client_version_takes_max_of_dynamic_local_and_floor():
    _reset_version_cache()
    # 本地版本更新时用本地版本
    with patch.object(oa, "_codex_latest_version", return_value="0.160.0"), \
            patch.object(oa, "_detect_local_codex_version", return_value="0.170.0"):
        assert oa._codex_client_version() == "0.170.0"
    # 动态版本更新时用动态版本
    with patch.object(oa, "_codex_latest_version", return_value="0.190.0"), \
            patch.object(oa, "_detect_local_codex_version", return_value="0.170.0"):
        assert oa._codex_client_version() == "0.190.0"
    # 非法本机版本被忽略，仍落到下界
    with patch.object(oa, "_codex_latest_version", return_value=""), \
            patch.object(oa, "_detect_local_codex_version", return_value="dev"):
        assert oa._codex_client_version() == "0.166.0"


# ── list_models 集成 ──────────────────────────────────────

def test_list_models_chatgpt_returns_gpt_63_with_dynamic_version():
    _reset_version_cache()
    data, token = _chatgpt_data()
    calls = []
    factory_calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.Response(200, json={"version": "0.179.0"}),
        oa.CODEX_MODELS_URL: httpx.Response(200, json=_codex_models_payload(
            ("gpt-6.3-astra", "list"),
            ("gpt-6.2-sol", "list"),
            ("gpt-reserve", "hide"),
        )),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls, factory_calls)), \
            patch.object(oa, "_detect_local_codex_version", return_value="0.162.1"), \
            patch.object(oa, "_codex_models_from_cli_cache",
                         return_value=["stale-local"]) as cli_cache, \
            patch.object(oa.time, "time", return_value=4000.0):
        assert oa.list_models(data) == ["gpt-6.3-astra", "gpt-6.2-sol"]
    assert cli_cache.call_count == 0

    npm_call = next(c for c in calls if c["url"] == oa._CODEX_LATEST_VERSION_URL)
    assert not any(k.lower() == "authorization" for k in (npm_call.get("headers") or {}))
    codex_call = next(c for c in calls if c["url"] == oa.CODEX_MODELS_URL)
    assert codex_call["params"] == {"client_version": "0.179.0"}
    assert codex_call["headers"]["Authorization"] == f"Bearer {token}"
    assert codex_call["headers"]["chatgpt-account-id"] == "acct-1"


def test_list_models_uses_newer_dynamic_version_without_clamping():
    _reset_version_cache()
    data, _token = _chatgpt_data()
    calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.Response(200, json={"version": "0.200.0"}),
        oa.CODEX_MODELS_URL: httpx.Response(200, json=_codex_models_payload(
            ("gpt-6.4-future", "list"),
        )),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)), \
            patch.object(oa, "_detect_local_codex_version", return_value="0.162.1"), \
            patch.object(oa.time, "time", return_value=5000.0):
        assert oa.list_models(data) == ["gpt-6.4-future"]
    codex_call = next(c for c in calls if c["url"] == oa.CODEX_MODELS_URL)
    assert codex_call["params"] == {"client_version": "0.200.0"}


def test_list_models_force_bypasses_version_ttl_cache():
    _reset_version_cache()
    oa._codex_version_cache.update(version="0.179.0", expires_at=time.time() + 3600)
    data, _token = _chatgpt_data()
    calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.Response(200, json={"version": "0.181.0"}),
        oa.CODEX_MODELS_URL: httpx.Response(200, json=_codex_models_payload(
            ("gpt-6.3-astra", "list"),
        )),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)), \
            patch.object(oa, "_detect_local_codex_version", return_value="0.162.1"):
        assert oa.list_models(data) == ["gpt-6.3-astra"]
        assert [c["url"] for c in calls] == [oa.CODEX_MODELS_URL]
        codex_call = calls[0]
        assert codex_call["params"] == {"client_version": "0.179.0"}

        calls.clear()
        assert oa.list_models(data, force=True) == ["gpt-6.3-astra"]
        urls = [c["url"] for c in calls]
        assert urls == [oa._CODEX_LATEST_VERSION_URL, oa.CODEX_MODELS_URL]
        codex_call = calls[1]
        assert codex_call["params"] == {"client_version": "0.181.0"}


def test_list_models_falls_back_to_cli_cache_when_api_fails():
    _reset_version_cache()
    data, _token = _chatgpt_data()
    calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.Response(200, json={"version": "0.179.0"}),
        oa.CODEX_MODELS_URL: httpx.Response(500, text="down"),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)), \
            patch.object(oa, "_detect_local_codex_version", return_value="0.162.1"), \
            patch.object(oa, "_codex_models_from_cli_cache",
                         return_value=["gpt-6.1-sol", "gpt-6-astra"]) as cli_cache, \
            patch.object(oa.time, "time", return_value=6000.0):
        assert oa.list_models(data) == ["gpt-6.1-sol", "gpt-6-astra"]
    assert cli_cache.call_count == 1


def test_list_models_api_key_mode_does_not_use_codex_version_logic():
    _reset_version_cache()
    with patch.object(oa, "fetch_models", return_value=["gpt-6.3-astra"]) as fetch, \
            patch.object(oa, "_codex_models_from_api") as codex_api:
        result = oa.list_models({
            "auth_mode": "api_key",
            "api_key": "sk-test",
            "base_url": "https://api.openai.com/v1",
        }, force=True)
    assert result == ["gpt-6.3-astra"]
    fetch.assert_called_once_with("openai", "https://api.openai.com/v1", "sk-test", True)
    codex_api.assert_not_called()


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
