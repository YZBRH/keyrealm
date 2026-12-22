"""OpenAI ChatGPT 登录态（Codex）模型清单测试（不联网、不用真实 token）。

覆盖：默认高版本哨兵且普通路径零外部请求、手动 codex_client_version 覆盖与校验、
仅在 force=True 时可选查询 npm 最新版本（短超时、失败/超时忽略、不缓存）、
高版本哨兵被 400 拒绝时回退 max(本机版本, 0.166.0) 重试、API 目录返回 gpt-6.3、
API 失败回退 CLI 缓存，以及 API Key 模式不经过 Codex 版本逻辑。
"""
from __future__ import annotations

import base64
import importlib.util
import json
import sys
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


def _jwt(claims: dict) -> str:
    def enc(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


def _chatgpt_data(**extra):
    token = _jwt({
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct-1",
            "chatgpt_plan_type": "plus",
        }
    })
    data = {"auth_mode": "chatgpt", "access_token": token, **extra}
    return data, token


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
        if isinstance(route, list):
            route = route.pop(0) if route else httpx.Response(500, text="no more route")
        if isinstance(route, Exception):
            raise route
        if route is None:
            raise AssertionError(f"unexpected network request: {url}")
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


# ── manifest / 字段校验 ───────────────────────────────────

def test_manifest_version_and_manual_client_version_field():
    manifest = json.loads(
        (ROOT / "plugins" / "llm" / "openai" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["version"] == "1.0.14"
    fields = {f["key"]: f for f in manifest["fields"]}
    field = fields["codex_client_version"]
    assert field["type"] == "text"
    assert field["required"] is False
    assert field["show_if"] == {"auth_mode": "chatgpt"}
    assert "99.0.0" in field["hint"]


def test_validate_accepts_empty_or_xyz_and_rejects_bad_manual_version():
    data, _token = _chatgpt_data()
    assert oa.validate(data) == []
    assert oa.validate({**data, "codex_client_version": ""}) == []
    assert oa.validate({**data, "codex_client_version": "0.166.0"}) == []
    assert oa.validate({**data, "codex_client_version": " 0.179.0 "}) == []
    errors = oa.validate({**data, "codex_client_version": "v0.179.0"})
    assert len(errors) == 1 and "codex_client_version" in errors[0]


# ── 可选 npm 最新版本源（仅 force 使用）────────────────────

def test_fetch_latest_version_success_and_rejected_values():
    calls = []
    factory_calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.Response(200, json={"version": "0.179.0"}),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls, factory_calls)):
        assert oa._fetch_codex_latest_version() == "0.179.0"
    assert factory_calls[0]["request_timeout"] == oa._CODEX_LATEST_VERSION_TIMEOUT
    headers = calls[0].get("headers") or {}
    assert headers.get("Accept") == "application/json"
    assert not any(k.lower() == "authorization" for k in headers)

    for bad_route in (
        httpx.Response(503, text="unavailable"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"version": "v0.179.0"}),
        httpx.Response(200, json={"version": "0.179"}),
        httpx.Response(200, json={"version": "garbage"}),
        httpx.ConnectError("boom"),
        httpx.TimeoutException("slow"),
    ):
        calls = []
        with patch.object(oa, "make_client", _fake_make_client(
                {oa._CODEX_LATEST_VERSION_URL: bad_route}, calls)):
            assert oa._fetch_codex_latest_version() == ""


# ── client_version 选择：手动覆盖 / 高版本哨兵 / force ────

def test_client_version_defaults_to_high_sentinel_without_network_or_local_reads():
    with patch.object(oa, "_fetch_codex_latest_version") as fetch, \
            patch.object(oa, "_detect_local_codex_version") as local:
        assert oa._codex_client_version() == "99.0.0"
        assert oa._codex_client_version(force=False) == "99.0.0"
        assert oa._codex_client_version({"auth_mode": "chatgpt"}) == "99.0.0"
    fetch.assert_not_called()
    local.assert_not_called()


def test_client_version_manual_override_wins_over_force():
    with patch.object(oa, "_fetch_codex_latest_version") as fetch:
        assert oa._codex_client_version(
            {"codex_client_version": "0.166.0"}) == "0.166.0"
        assert oa._codex_client_version(
            {"codex_client_version": " 0.179.0 "}, force=True) == "0.179.0"
        # 非法手填值被忽略，回到自动路径
        assert oa._codex_client_version(
            {"codex_client_version": "v0.179.0"}) == "99.0.0"
    fetch.assert_not_called()


def test_client_version_force_uses_npm_latest_once_per_call_without_cache():
    calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.Response(200, json={"version": "0.181.0"}),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)):
        assert oa._codex_client_version(force=True) == "0.181.0"
        assert oa._codex_client_version(force=True) == "0.181.0"
        # 普通路径仍未受影响，且 force 结果不缓存
        assert oa._codex_client_version() == "99.0.0"
    assert len(calls) == 2


def test_client_version_force_failure_or_timeout_falls_back_to_sentinel():
    for route in (httpx.ConnectError("boom"), httpx.TimeoutException("slow")):
        calls = []
        with patch.object(oa, "make_client", _fake_make_client(
                {oa._CODEX_LATEST_VERSION_URL: route}, calls)):
            assert oa._codex_client_version(force=True) == "99.0.0"
        assert len(calls) == 1


def test_fallback_client_version_uses_max_of_local_and_floor():
    with patch.object(oa, "_detect_local_codex_version", return_value="0.162.1"):
        assert oa._codex_fallback_client_version() == "0.166.0"
    with patch.object(oa, "_detect_local_codex_version", return_value="0.170.0"):
        assert oa._codex_fallback_client_version() == "0.170.0"
    with patch.object(oa, "_detect_local_codex_version", return_value="dev"):
        assert oa._codex_fallback_client_version() == "0.166.0"


# ── list_models 集成 ──────────────────────────────────────

def test_list_models_chatgpt_normal_path_uses_sentinel_and_never_calls_npm():
    data, token = _chatgpt_data()
    calls = []
    factory_calls = []
    routes = {
        oa.CODEX_MODELS_URL: httpx.Response(200, json=_codex_models_payload(
            ("gpt-6.3-astra", "list"),
            ("gpt-6.2-astra", "list"),
            ("gpt-reserve", "hide"),
        )),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls, factory_calls)), \
            patch.object(oa, "_fetch_codex_latest_version") as npm, \
            patch.object(oa, "_detect_local_codex_version", return_value="0.162.1") as local, \
            patch.object(oa, "_codex_models_from_cli_cache",
                         return_value=["stale-local"]) as cli_cache:
        assert oa.list_models(data) == ["gpt-6.3-astra", "gpt-6.2-astra"]
    assert [c["url"] for c in calls] == [oa.CODEX_MODELS_URL]
    assert factory_calls == [{"args": ()}]
    npm.assert_not_called()
    local.assert_not_called()
    cli_cache.assert_not_called()
    call = calls[0]
    assert call["params"] == {"client_version": "99.0.0"}
    assert call["headers"]["Authorization"] == f"Bearer {token}"
    assert call["headers"]["chatgpt-account-id"] == "acct-1"


def test_list_models_chatgpt_manual_version_override_applies_even_with_force():
    data, _token = _chatgpt_data(codex_client_version="0.179.0")
    calls = []
    routes = {
        oa.CODEX_MODELS_URL: httpx.Response(200, json=_codex_models_payload(
            ("gpt-6.3-astra", "list"),
        )),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)), \
            patch.object(oa, "_fetch_codex_latest_version") as npm:
        assert oa.list_models(data, force=True) == ["gpt-6.3-astra"]
    npm.assert_not_called()
    assert [c["url"] for c in calls] == [oa.CODEX_MODELS_URL]
    assert calls[0]["params"] == {"client_version": "0.179.0"}


def test_list_models_chatgpt_force_fetches_npm_latest_and_uses_it_for_that_call():
    data, _token = _chatgpt_data()
    calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.Response(200, json={"version": "0.181.0"}),
        oa.CODEX_MODELS_URL: httpx.Response(200, json=_codex_models_payload(
            ("gpt-6.3-astra", "list"),
        )),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)):
        assert oa.list_models(data, force=True) == ["gpt-6.3-astra"]
    assert [c["url"] for c in calls] == [oa._CODEX_LATEST_VERSION_URL, oa.CODEX_MODELS_URL]
    assert calls[1]["params"] == {"client_version": "0.181.0"}

    # 下一次普通请求不使用 force 的结果，回到哨兵
    calls.clear()
    routes = {
        oa.CODEX_MODELS_URL: httpx.Response(200, json=_codex_models_payload(
            ("gpt-6.3-astra", "list"),
        )),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)):
        assert oa.list_models(data) == ["gpt-6.3-astra"]
    assert [c["url"] for c in calls] == [oa.CODEX_MODELS_URL]
    assert calls[0]["params"] == {"client_version": "99.0.0"}


def test_list_models_chatgpt_force_npm_timeout_ignored_and_sentinel_still_works():
    data, _token = _chatgpt_data()
    calls = []
    factory_calls = []
    routes = {
        oa._CODEX_LATEST_VERSION_URL: httpx.TimeoutException("slow"),
        oa.CODEX_MODELS_URL: httpx.Response(200, json=_codex_models_payload(
            ("gpt-6.3-astra", "list"),
        )),
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls, factory_calls)):
        assert oa.list_models(data, force=True) == ["gpt-6.3-astra"]
    assert [c["url"] for c in calls] == [oa._CODEX_LATEST_VERSION_URL, oa.CODEX_MODELS_URL]
    assert any(c.get("request_timeout") == oa._CODEX_LATEST_VERSION_TIMEOUT
               for c in factory_calls)
    assert calls[1]["params"] == {"client_version": "99.0.0"}


def test_list_models_returns_gpt63_on_sentinel_400_then_falls_back_to_floor():
    data, _token = _chatgpt_data()
    calls = []
    routes = {
        oa.CODEX_MODELS_URL: [
            httpx.Response(400, text="unsupported client_version"),
            httpx.Response(200, json=_codex_models_payload(
                ("gpt-6.3-astra", "list"),
                ("gpt-6.2-sol", "list"),
            )),
        ],
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)), \
            patch.object(oa, "_fetch_codex_latest_version") as npm, \
            patch.object(oa, "_detect_local_codex_version", return_value="0.162.1"):
        assert oa.list_models(data) == ["gpt-6.3-astra", "gpt-6.2-sol"]
    npm.assert_not_called()
    assert [c["url"] for c in calls] == [oa.CODEX_MODELS_URL, oa.CODEX_MODELS_URL]
    assert calls[0]["params"] == {"client_version": "99.0.0"}
    assert calls[1]["params"] == {"client_version": "0.166.0"}


def test_list_models_400_fallback_uses_newer_local_version():
    data, _token = _chatgpt_data()
    calls = []
    routes = {
        oa.CODEX_MODELS_URL: [
            httpx.Response(400, text="unsupported client_version"),
            httpx.Response(200, json=_codex_models_payload(("gpt-6.4-future", "list"))),
        ],
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)), \
            patch.object(oa, "_detect_local_codex_version", return_value="0.170.0"):
        assert oa.list_models(data) == ["gpt-6.4-future"]
    assert [c["params"] for c in calls] == [
        {"client_version": "99.0.0"},
        {"client_version": "0.170.0"},
    ]


def test_list_models_manual_override_400_does_not_silently_retry_other_version():
    data, _token = _chatgpt_data(codex_client_version="0.179.0")
    calls = []
    routes = {oa.CODEX_MODELS_URL: httpx.Response(400, text="bad version")}
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)), \
            patch.object(oa, "_codex_models_from_cli_cache", return_value=[]):
        assert oa.list_models(data) == []
    assert len(calls) == 1
    assert calls[0]["params"] == {"client_version": "0.179.0"}


def test_list_models_falls_back_to_cli_cache_when_api_fails():
    data, _token = _chatgpt_data()
    calls = []
    routes = {oa.CODEX_MODELS_URL: httpx.Response(500, text="down")}
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)), \
            patch.object(oa, "_fetch_codex_latest_version") as npm, \
            patch.object(oa, "_codex_models_from_cli_cache",
                         return_value=["gpt-6.1-sol", "gpt-6-astra"]) as cli_cache:
        assert oa.list_models(data) == ["gpt-6.1-sol", "gpt-6-astra"]
    npm.assert_not_called()
    assert [c["url"] for c in calls] == [oa.CODEX_MODELS_URL]
    assert calls[0]["params"] == {"client_version": "99.0.0"}
    assert cli_cache.call_count == 1


def test_list_models_api_key_mode_does_not_use_codex_version_logic():
    with patch.object(oa, "fetch_models", return_value=["gpt-6.3-astra"]) as fetch, \
            patch.object(oa, "_codex_models_from_api") as codex_api, \
            patch.object(oa, "_codex_client_version") as version:
        result = oa.list_models({
            "auth_mode": "api_key",
            "api_key": "sk-test",
            "base_url": "https://api.openai.com/v1",
        }, force=True)
    assert result == ["gpt-6.3-astra"]
    fetch.assert_called_once_with("openai", "https://api.openai.com/v1", "sk-test", True)
    codex_api.assert_not_called()
    version.assert_not_called()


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
