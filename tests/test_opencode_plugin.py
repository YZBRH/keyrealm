"""OpenCode Console（原 OpenCode Zen）插件单测：validate / verify / headers / actions / quota_probe。

全部使用 FakeClient，不联网、不使用真实 Key。

运行：.venv/bin/python tests/test_opencode_plugin.py
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

import llm_protocols  # noqa: E402
from backend.plugin_sdk import VerifyResult  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "opencode_plugin_test", LLM_DIR / "opencode" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

API_KEY = "oc_sk_test_SECRET_0123456789"
BASE_URL = "https://opencode.ai/inference/openai/v1"
DATA = {"api_key": API_KEY}

VALID_MODELS = {
    "object": "list",
    "data": [
        {"id": "deepseek-v4.1-flash", "object": "model", "owned_by": "opencode"},
        {"id": "glm-5.3", "object": "model", "owned_by": "opencode"},
    ],
}
ME_OK = {
    "workspace": {"id": "org_01TEST", "name": "Acme Workspace"},
    "credential": {
        "kind": "personal_key",
        "user": {"id": "user_01TEST", "email": "dev@example.com"},
        "key_id": "sk_test",
        "key_prefix": "oc_sk_test123456",
        "expires_at": "2027-03-18T08:49:12.000Z",
    },
    "effective_role": "owner",
    "permissions": "restricted",
    "scopes": ["models:read", "models:request"],
    "links": {"index": "https://opencode.ai/console/api/v2"},
}
USAGE_OK = {
    "usage": {
        "rolling": {"status": "ok", "percent": 8, "resetsAt": "2026-12-18T13:52:13.000Z"},
        "weekly": {"status": "ok", "percent": 3, "resetsAt": "2026-12-21T00:00:00.000Z"},
        "monthly": {"status": "rate-limited", "percent": 100, "resetsAt": "2027-01-18T08:48:08.000Z"},
    }
}


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        if isinstance(body, str):
            self.text = body
            self._payload = body
        else:
            self.text = json.dumps(body, ensure_ascii=False)
            self._payload = body
        self.headers = {"content-type": "application/json"}

    def json(self):
        if isinstance(self._payload, str):
            return json.loads(self._payload)
        return self._payload


class FakeClient:
    """按 URL 片段路由响应，并记录每次请求的 URL / 请求头。"""

    def __init__(self, routes=None, *, response=None, default_status=404):
        self.routes = list(routes or [])
        self.response = response
        self.calls = []
        self.default_status = default_status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def _pick(self, url):
        if self.response is not None:
            return self.response
        for fragment, resp in self.routes:
            if fragment in url:
                return resp
        return FakeResponse(self.default_status, '{"error":"not found"}')

    def _handle(self, method, url, **kwargs):
        self.calls.append({
            "method": method,
            "url": url,
            "headers": kwargs.get("headers") or {},
            "json": kwargs.get("json"),
            "params": kwargs.get("params"),
        })
        resp = self._pick(url)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def get(self, url, **kwargs):
        return self._handle("GET", url, **kwargs)

    def request(self, method, url, **kwargs):
        return self._handle(method, url, **kwargs)

    def post(self, url, **kwargs):
        return self._handle("POST", url, **kwargs)


@contextmanager
def _fake_http(client):
    with patch.object(llm_protocols, "make_client", lambda *a, **k: client), \
            patch.object(plugin, "make_client", lambda *a, **k: client), \
            patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
        yield client


def _verify(routes=None, data=None, *, response=None):
    client = FakeClient(routes, response=response)
    with _fake_http(client):
        result = plugin.verify(data if data is not None else DATA)
    return result, client


def _calls_for(client, fragment):
    return [c for c in client.calls if fragment in c["url"]]


# ── validate ─────────────────────────────────────────────

def test_validate():
    assert plugin.validate(None) == ["配置数据为空"]
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"api_key": "  "}) == ["API Key 不能为空"]
    assert plugin.validate({**DATA, "base_url": "opencode.ai"}) == [
        "Base URL 需为 http:// 或 https:// 开头的有效地址"]
    assert plugin.validate({**DATA, "base_url": "ftp://x"}) == [
        "Base URL 需为 http:// 或 https:// 开头的有效地址"]
    assert plugin.validate({**DATA, "base_url": "https://"}) == [
        "Base URL 需为 http:// 或 https:// 开头的有效地址"]
    # 前缀仅作提示，不硬拒
    assert plugin.validate({"api_key": "legacy-key"}) == []
    assert plugin.validate(DATA) == []
    assert plugin.validate({**DATA, "base_url": BASE_URL}) == []


def test_manifest_basics():
    mf = json.loads((LLM_DIR / "opencode" / "manifest.json").read_text(encoding="utf-8"))
    assert mf["name"] == "OpenCode Console"
    assert mf["version"] == "1.0.0"
    assert mf["credential_type"] == "llm_opencode"
    assert mf["icon"] == "logo.png"
    fields = {f["key"]: f for f in mf["fields"]}
    assert fields["api_key"]["required"] is True
    assert fields["api_key"]["sensitive"] is True
    assert fields["api_key"]["type"] == "password"
    assert fields["base_url"]["default"] == BASE_URL
    assert fields["base_url"]["required"] is False
    assert {p["value"] for p in fields["base_url"]["presets"]} >= {
        "https://opencode.ai/inference/openai/v1",
        "https://opencode.ai/inference/go/openai/v1",
        "https://opencode.ai/zen/v1",
    }
    assert fields["probe_chat"]["type"] == "checkbox"
    assert fields["probe_model"]["type"] == "model"
    assert fields["session"]["required"] is False
    assert fields["notes"]["type"] == "textarea"


# ── 请求头 / 会话 ID ────────────────────────────────────

def test_extra_headers_parsing():
    headers = plugin._extra_headers({
        "extra_headers": "# comment\nx-opencode-session: abc\nX-Test: 1:2\nbad line\n\n",
    })
    assert headers == {"x-opencode-session": "abc", "X-Test": "1:2"}


def test_request_headers_default_session_is_stable():
    data = {"api_key": API_KEY, "extra_headers": "X-Custom: 1"}
    headers = plugin._request_headers(data, API_KEY)
    assert headers["Authorization"] == f"Bearer {API_KEY}"
    assert headers["Accept"] == "application/json"
    assert headers["User-Agent"] == "Keyrealm"
    assert headers["X-Custom"] == "1"
    session = headers["x-opencode-session"]
    assert session.startswith("ses_") and len(session) > 10
    assert plugin._request_headers(data, API_KEY)["x-opencode-session"] == session
    assert API_KEY not in session


def test_request_headers_session_precedence():
    # 显式 session 字段优先于额外头里的同名头
    headers = plugin._request_headers({
        "api_key": API_KEY,
        "session": "ses_explicit",
        "extra_headers": "x-opencode-session: ses_from_extra\nUser-Agent: MyAgent/1.0\n",
    }, API_KEY)
    assert headers["x-opencode-session"] == "ses_explicit"
    assert headers["User-Agent"] == "MyAgent/1.0"
    # 无 session 字段时尊重额外头里的同名头
    headers = plugin._request_headers({
        "api_key": API_KEY,
        "extra_headers": "X-OpenCode-Session: ses_extra_only",
    }, API_KEY)
    assert headers["x-opencode-session"] == "ses_extra_only"


# ── verify：成功与附加信息 ───────────────────────────────

def test_verify_valid_enriches_profile_and_go_usage():
    data = {
        "api_key": API_KEY,
        "base_url": BASE_URL,
        "session": "ses_conv_1",
        "extra_headers": "X-Custom: abc",
    }
    routes = [
        ("/models", FakeResponse(200, VALID_MODELS)),
        ("/console/api/v2/me", FakeResponse(200, ME_OK)),
        ("/inference/go/v1/usage", FakeResponse(200, USAGE_OK)),
    ]
    result, client = _verify(routes, data)
    assert result.status == "valid", result
    assert result.account_info == {
        "organization": "Acme Workspace",
        "email": "dev@example.com",
        "account_type": "个人 API Key",
        "scopes": "models:read, models:request",
        "plan": "OpenCode Go",
        "usage_label": "Go 用量：5 小时 8% · 本周 3% · 本月 100%（已限流）",
    }, result.account_info

    model_calls = _calls_for(client, "/models")
    assert model_calls and model_calls[0]["url"] == f"{BASE_URL}/models"
    headers = model_calls[0]["headers"]
    assert headers["Authorization"] == f"Bearer {API_KEY}"
    assert headers["Accept"] == "application/json"
    assert headers["User-Agent"] == "Keyrealm"
    assert headers["x-opencode-session"] == "ses_conv_1"
    assert headers["X-Custom"] == "abc"
    assert _calls_for(client, "/console/api/v2/me")[0]["url"] == (
        "https://opencode.ai/console/api/v2/me")
    assert _calls_for(client, "/inference/go/v1/usage")[0]["url"] == (
        "https://opencode.ai/inference/go/v1/usage")


def test_verify_go_base_url_and_default_headers():
    data = {"api_key": API_KEY, "base_url": "https://opencode.ai/inference/go/openai/v1/"}
    routes = [
        ("/models", FakeResponse(200, VALID_MODELS)),
        ("/console/api/v2/me", FakeResponse(404, '{"error":{"code":"not_found"}}')),
        ("/inference/go/v1/usage", FakeResponse(403, {
            "type": "error",
            "error": {"type": "EntitlementError",
                      "message": "OpenCode Go subscription required."},
        })),
    ]
    result, client = _verify(routes, data)
    assert result.status == "valid", result
    assert result.account_info is None
    assert _calls_for(client, "/models")[0]["url"] == (
        "https://opencode.ai/inference/go/openai/v1/models")
    headers = _calls_for(client, "/models")[0]["headers"]
    assert headers["x-opencode-session"].startswith("ses_")
    assert headers["User-Agent"] == "Keyrealm"


def test_verify_enrichment_failures_do_not_break_valid():
    routes = [
        ("/models", FakeResponse(200, VALID_MODELS)),
        ("/console/api/v2/me", FakeResponse(200, "<html>portal</html>")),
        ("/inference/go/v1/usage", FakeResponse(500, '{"error":"upstream"}')),
    ]
    result, _ = _verify(routes)
    assert result.status == "valid", result
    assert result.account_info is None


def test_verify_missing_scope_falls_back_to_me():
    routes = [
        ("/models", FakeResponse(403, {
            "error": {
                "code": "missing_scope",
                "message": "This API key is missing the required scope: models:read.",
                "details": {"required_scope": "models:read"},
            },
        })),
        ("/console/api/v2/me", FakeResponse(200, ME_OK)),
        ("/inference/go/v1/usage", FakeResponse(403, '{"error":{"code":"forbidden"}}')),
    ]
    result, _ = _verify(routes)
    assert result.status == "valid", result
    assert "models:read" in result.message
    assert result.account_info["organization"] == "Acme Workspace"
    assert result.account_info["scopes"] == "models:read, models:request"


# ── verify：200 形状 / 401-403 / 5xx / 异常 ──────────────

def test_verify_200_non_expected_is_error():
    for body in ("<html>gateway</html>", "{}", '{"error":{"message":"upstream"}}',
                 json.dumps({"object": "list"})):
        result, _ = _verify(response=FakeResponse(200, body))
        assert result.status == "error", (body, result)


def test_verify_401_explicit_evidence_is_invalid():
    for body in (
        '{"error":{"type":"authentication_error","message":"Invalid credential"}}',
        '{"error":{"code":"invalid_api_key","message":"bad key"}}',
    ):
        result, _ = _verify(response=FakeResponse(401, body))
        assert result.status == "invalid", (body, result)


def test_verify_403_explicit_evidence_is_invalid():
    for body in (
        '{"error":"invalid_api_key"}',
        '{"error":{"code":"invalid_token"}}',
        '{"error":{"type":"authentication_error","message":"Invalid credential"}}',
    ):
        result, _ = _verify(response=FakeResponse(403, body))
        assert result.status == "invalid", (body, result)


def test_verify_bare_401_403_is_error():
    for status in (401, 403):
        for body in ("", "{}", "<html>403 Forbidden</html>",
                     '{"error":"Forbidden"}',
                     '{"error":"invalid credentials"}',
                     '{"error":{"message":"authentication failed"}}'):
            result, _ = _verify(response=FakeResponse(status, body))
            assert result.status == "error", (status, body, result)


def test_verify_5xx_is_error_even_with_balance_text():
    for status in (500, 502, 503):
        result, _ = _verify(response=FakeResponse(
            status, '{"error":{"message":"Insufficient account funds"}}'))
        assert result.status == "error", (status, result)
        assert "服务端故障" in result.message


def test_verify_timeout_and_network_errors_are_guarded():
    result, _ = _verify(response=httpx.ReadTimeout("timeout"))
    assert result.status == "error"
    assert "请求超时" in result.message

    result, _ = _verify(response=httpx.ConnectError("boom"))
    assert result.status == "error"
    assert "网络请求失败" in result.message


def test_verify_redacts_key_in_error_message():
    body = '{"error":{"message":"upstream rejected key %s"}}' % API_KEY
    result, _ = _verify(response=FakeResponse(500, body))
    assert result.status == "error"
    assert API_KEY not in result.message
    assert "…" in result.message


# ── list_models（含 24h 缓存）─────────────────────────────

def test_list_models_passes_base_url_force_and_headers():
    seen = []

    def fake_fetch(protocol, base_url, api_key, force=False, extra_headers=None):
        seen.append((protocol, base_url, api_key, force, extra_headers))
        return ["m1"]

    with patch.object(plugin, "fetch_models", fake_fetch):
        assert plugin.list_models({"api_key": API_KEY, "base_url": BASE_URL + "/"},
                                  force=True) == ["m1"]
        assert plugin.list_models({"api_key": API_KEY}) == ["m1"]
    assert seen[0][:4] == ("openai", BASE_URL, API_KEY, True)
    assert seen[0][4]["Authorization"] == f"Bearer {API_KEY}"
    assert seen[0][4]["x-opencode-session"].startswith("ses_")
    assert seen[1][:4] == ("openai", BASE_URL, API_KEY, False)


def test_list_models_uses_cache_and_force_bypasses_it():
    client = FakeClient(response=FakeResponse(200, VALID_MODELS))
    with tempfile.TemporaryDirectory(prefix="keyrealm-oc-cache-") as tmp:
        cache_file = Path(tmp) / "model_cache.json"
        with patch.object(llm_protocols, "_MODEL_CACHE_FILE", cache_file), \
                patch.object(llm_protocols, "make_client", lambda *a, **k: client):
            first = plugin.list_models(DATA)
            second = plugin.list_models(DATA)
            forced = plugin.list_models(DATA, force=True)
        assert first == ["deepseek-v4.1-flash", "glm-5.3"]
        assert second == first
        assert forced == first
        assert len(client.calls) == 2, client.calls
        assert client.calls[0]["headers"]["x-opencode-session"].startswith("ses_")
        assert client.calls[0]["url"] == f"{BASE_URL}/models"
        assert cache_file.exists()


# ── actions / chat ───────────────────────────────────────

def test_actions_declaration():
    assert plugin.actions({}) == []
    assert plugin.actions({"api_key": API_KEY}) == [
        {"id": "chat", "name": "简单对话", "kind": "chat", "model": ""}]


def test_run_action_chat_success_forwards_headers():
    calls = []

    def fake_chat(base_url, api_key, model, messages, protocol="openai",
                  extra_headers=None):
        calls.append((base_url, api_key, model, messages, protocol, extra_headers))
        return {"ok": True, "output": "hello"}

    data = {
        "api_key": API_KEY,
        "base_url": BASE_URL,
        "session": "ses_chat_1",
        "extra_headers": "X-Trace: t-1",
    }
    with patch.object(plugin, "chat_completion", fake_chat):
        result = plugin.run_action("chat", {
            "model": "deepseek-v4.1-flash",
            "messages": [{"role": "user", "content": "hi"}],
        }, data)
    assert result == {"ok": True, "output": "hello"}
    assert len(calls) == 1
    base_url, api_key, model, messages, protocol, headers = calls[0]
    assert (base_url, api_key, model, protocol) == (
        BASE_URL, API_KEY, "deepseek-v4.1-flash", "openai")
    assert messages == [{"role": "user", "content": "hi"}]
    assert headers["x-opencode-session"] == "ses_chat_1"
    assert headers["Authorization"] == f"Bearer {API_KEY}"
    assert headers["X-Trace"] == "t-1"


def test_run_action_errors_and_redaction():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    assert plugin.run_action("chat", {}, {}) == {"ok": False, "error": "缺少 API Key"}
    bad = plugin.run_action("chat", {}, {"api_key": API_KEY, "base_url": "ftp://x"})
    assert bad["ok"] is False and "Base URL" in bad["error"]

    with patch.object(plugin, "list_models", lambda data, force=False: []):
        result = plugin.run_action("chat", {}, DATA)
    assert result["ok"] is False and "无法确定模型" in result["error"]

    def fake_chat(*args, **kwargs):
        return {"ok": False, "error": f"鉴权或请求错误 (HTTP 401): key {API_KEY}"}

    with patch.object(plugin, "chat_completion", fake_chat):
        result = plugin.run_action("chat", {"model": "m"}, DATA)
    assert result["ok"] is False
    assert API_KEY not in result["error"]
    assert "…" in result["error"]


def test_stream_action_success_and_unknown():
    calls = []
    deltas = []

    def fake_stream(base_url, api_key, model, messages, protocol="openai",
                    on_delta=None, extra_headers=None):
        calls.append((base_url, api_key, model, extra_headers))
        on_delta("你")
        on_delta("好")
        return {"ok": True, "output": "你好"}

    data = {"api_key": API_KEY, "session": "ses_stream"}
    with patch.object(plugin, "chat_completion_stream", fake_stream):
        result = plugin.stream_action("chat", {"model": "glm-5.3", "messages": []},
                                      data, deltas.append)
    assert result == {"ok": True, "output": "你好"}
    assert deltas == ["你", "好"]
    assert calls[0][0] == BASE_URL
    assert calls[0][3]["x-opencode-session"] == "ses_stream"
    assert plugin.stream_action("nope", {}, data, lambda _t: None) == {
        "ok": False, "error": "未知操作"}


# ── quota_probe（probe_chat 可选探测）────────────────────

def test_quota_probe_disabled_returns_none():
    assert plugin.quota_probe({"api_key": API_KEY, "probe_chat": False}) is None
    assert plugin.quota_probe({}) is None


def test_quota_probe_success_and_headers():
    seen = []

    def fake_probe(base_url, api_key, model, extra_headers=None):
        seen.append((base_url, api_key, model, extra_headers))
        return VerifyResult(status="valid", message="凭证有效")

    data = {"api_key": API_KEY, "probe_chat": True, "probe_model": "deepseek-v4.1-flash",
            "session": "ses_probe"}
    with patch.object(plugin, "probe_openai_chat", fake_probe):
        result = plugin.quota_probe(data)
    assert result == {"account_info": {"chat_probe": "可用"}}
    assert seen[0][0] == BASE_URL
    assert seen[0][2] == "deepseek-v4.1-flash"
    assert seen[0][3]["x-opencode-session"] == "ses_probe"


def test_quota_probe_insufficient_and_invalid():
    data = {"api_key": API_KEY, "probe_chat": True, "probe_model": "m"}
    with patch.object(plugin, "probe_openai_chat", lambda *a, **k: VerifyResult(
            status="valid", message="凭证有效，但账户欠费或无可用额度 (HTTP 402)")):
        result = plugin.quota_probe(data)
    assert result["account_info"]["chat_probe"] == "欠费"
    assert "欠费" in result["message"]

    with patch.object(plugin, "probe_openai_chat", lambda *a, **k: VerifyResult(
            status="invalid", message="凭证无效 (HTTP 401)")):
        result = plugin.quota_probe(data)
    assert result["status"] == "invalid"
    assert result["account_info"]["chat_probe"] == "鉴权失败"


def test_quota_probe_skips_rate_limited_free_model():
    data = {"api_key": API_KEY, "probe_chat": True}
    responses = [
        VerifyResult(status="valid", message="凭证有效，但触发速率限制 (HTTP 429)"),
        VerifyResult(status="valid", message="凭证有效"),
    ]
    models = []

    def fake_probe(base_url, api_key, model, extra_headers=None):
        models.append(model)
        return responses.pop(0)

    with patch.object(plugin, "probe_model_candidates",
                      lambda *a, **k: ["free-model", "paid-model"]), \
            patch.object(plugin, "probe_openai_chat", fake_probe):
        result = plugin.quota_probe(data)
    assert result == {"account_info": {"chat_probe": "可用"}}
    assert models == ["paid-model", "free-model"]


def test_quota_probe_server_error_is_unavailable():
    data = {"api_key": API_KEY, "probe_chat": True, "probe_model": "m"}
    with patch.object(plugin, "probe_openai_chat", lambda *a, **k: VerifyResult(
            status="error", message="服务端故障 (HTTP 500)")):
        result = plugin.quota_probe(data)
    assert result["status"] == "error"
    assert result["account_info"]["chat_probe"] == "不可用"


# ── 共享 chat 函数的 extra_headers 透传 ──────────────────

def test_shared_chat_completion_forwards_extra_headers():
    client = FakeClient(response=FakeResponse(200, {
        "choices": [{"message": {"content": "hi"}}],
    }))
    with _fake_http(client):
        result = llm_protocols.chat_completion(
            BASE_URL, API_KEY, "deepseek-v4.1-flash",
            [{"role": "user", "content": "hi"}],
            extra_headers={"x-opencode-session": "ses_shared"},
        )
    assert result == {"ok": True, "output": "hi"}
    headers = client.calls[0]["headers"]
    assert headers["x-opencode-session"] == "ses_shared"
    assert headers["Authorization"] == f"Bearer {API_KEY}"
    assert headers["Content-Type"] == "application/json"


def test_shared_probe_openai_chat_forwards_extra_headers():
    client = FakeClient(response=FakeResponse(200, {
        "choices": [{"message": {"content": "hi"}}],
    }))
    with _fake_http(client):
        result = llm_protocols.probe_openai_chat(
            "https://opencode.ai/inference/go/openai/v1", API_KEY,
            "deepseek-v4.1-flash",
            extra_headers={"x-opencode-session": "ses_probe_shared"},
        )
    assert result.status == "valid", result
    headers = client.calls[0]["headers"]
    assert headers["x-opencode-session"] == "ses_probe_shared"
    assert headers["Authorization"] == f"Bearer {API_KEY}"


def test_get_display_summary():
    assert plugin.get_display_summary({}) == f"OpenCode Console | {BASE_URL}"
    assert plugin.get_display_summary({"base_url": "https://opencode.ai/zen/v1"}) == (
        "OpenCode Console | https://opencode.ai/zen/v1")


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
