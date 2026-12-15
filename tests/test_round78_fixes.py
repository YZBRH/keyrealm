"""Round 78 回归：右键菜单权限探测 / 操作排序缺省 / 401·403 跨字段证据匹配。

覆盖缺陷：
1. 列表行右键菜单 ``openListContextMenu`` 用远端结果行 ``row.id`` 探测 capabilities，
   应改用当前凭据 ``actionDialog.credentialId``；``docs/FRONTEND.md`` 同步；
2. 共享 ``llm_protocols`` 的 401/403 JSON 证据把各字段拼接，跨字段拼出
   ``invalid api key`` 误判 invalid；
3. OpenRouter ``/auth/key`` 的 ``_invalid_key_evidence`` 同样跨字段误判；
4. 文心 OAuth ``_client_auth_evidence`` 跨字段拼出 ``invalid client`` 误判；
5. 短信网关 ``_json_auth_rejected`` 跨字段拼出 ``invalid token`` / ``invalid api key`` 等；
6. 操作排序 ``actionOrder`` 把 ``order: null`` / ``''`` 当作 0 而非缺省 999。

运行：.venv/bin/python tests/test_round78_fixes.py
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

import llm_protocols  # noqa: E402


def _load_plugin(rel: str, name: str):
    path = ROOT / rel
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_openrouter = _load_plugin("plugins/llm/openrouter/plugin.py", "r78_openrouter_plugin")
_wenxin = _load_plugin("plugins/llm/wenxin/plugin.py", "r78_wenxin_plugin")
_gateway = _load_plugin("plugins/mail/gateway/plugin.py", "r78_gateway_plugin")


# ── 缺陷 1：列表行右键菜单权限探测用当前凭据 id ─────────────

def test_list_context_menu_uses_current_credential_id():
    vue = (ROOT / "frontend" / "src" / "views" / "Credentials.vue").read_text(
        encoding="utf-8")
    start = vue.index("async function openListContextMenu")
    end = vue.index("function closeListContextMenu", start)
    body = vue[start:end]
    assert "loadCapabilities(actionDialog.value.credentialId)" in body
    assert "loadCapabilities(row.id)" not in body

    docs = (ROOT / "docs" / "FRONTEND.md").read_text(encoding="utf-8")
    idx = docs.index("右键时先")
    segment = docs[idx:idx + 220]
    assert "loadCapabilities(actionDialog.credentialId)" in segment
    assert "loadCapabilities(row.id)" not in segment


# ── 缺陷 2：llm_protocols 共享 401/403 JSON 证据逐值匹配 ────

def _resp(status: int, body: str) -> httpx.Response:
    return httpx.Response(
        status, text=body,
        request=httpx.Request("POST", "http://relay.example/v1/models"))


class _FakeClient:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **kwargs):
        return self._response


def _probe_responses(status: int, body: str):
    response = _resp(status, body)
    with patch.object(llm_protocols, "make_client",
                      lambda *a, **k: _FakeClient(response)), \
            patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
        return llm_protocols.probe_openai_responses(
            "http://relay.example/v1", "sk-test", "test-model")


def test_llm_protocol_cross_field_json_not_evidence():
    cross_field_bodies = (
        '{"error":"invalid","field":"api key"}',
        '{"error":"invalid","field":"api_key"}',
        '{"error":"invalid","details":{"reason":"api key"}}',
        '{"error":"please pass a valid","message":"api key"}',
        '{"error":"incorrect","message":"api key"}',
        '["invalid", "api key"]',
    )
    for status in (401, 403):
        for body in cross_field_bodies:
            for result in (
                llm_protocols._interpret_simple(_resp(status, body)),
                llm_protocols._interpret_chat(_resp(status, body)),
                _probe_responses(status, body),
            ):
                assert result.status == "error", (status, body, result.status)


def test_llm_protocol_single_value_evidence_still_invalid():
    for status in (401, 403):
        for body in (
            '{"error":"invalid_api_key"}',
            '{"error":"invalid api key"}',
            '{"error":{"message":"Incorrect API key provided"}}',
            '{"error":{"code":"invalid_client"}}',
            '{"errors":[{"reason":"invalid_credentials"}]}',
            '{"error":"authentication_error"}',
        ):
            for result in (
                llm_protocols._interpret_simple(_resp(status, body)),
                llm_protocols._interpret_chat(_resp(status, body)),
            ):
                assert result.status == "invalid", (status, body, result.status)
        for body in ('{"error":"invalid_api_key"}',
                     '{"error":{"code":"invalid_client"}}'):
            assert _probe_responses(status, body).status == "invalid", (status, body)


# ── 缺陷 3：OpenRouter /auth/key 跨字段不误判 ───────────────

class _FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = body

    def json(self):
        return json.loads(self.text)


class _GetClient:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, *args, **kwargs):
        return self._response

    def post(self, *args, **kwargs):
        return self._response


def _openrouter_probe(status, body):
    response = _FakeResponse(status, body)
    with patch.object(_openrouter, "make_client",
                      lambda *a, **k: _GetClient(response)):
        return _openrouter._probe_auth_key(
            "https://openrouter.ai/api/v1", "sk-test")


def test_openrouter_cross_field_json_not_evidence():
    for status in (401, 403):
        for body in (
            '{"error":"invalid","field":"api key"}',
            '{"error":"invalid","field":"token"}',
            '{"error":"invalid","details":{"reason":"api key"}}',
            '{"error":"no auth","message":"credentials found"}',
            '["invalid", "api key"]',
        ):
            result = _openrouter_probe(status, body)
            assert result.status == "error", (status, body, result.status)


def test_openrouter_single_value_evidence_still_invalid():
    for status in (401, 403):
        for body in (
            '{"error":"invalid_api_key"}',
            '{"error":"invalid api key"}',
            '{"error":{"message":"No auth credentials found"}}',
            '{"error":{"code":"invalid_token"}}',
            '{"error":"invalid_client"}',
        ):
            result = _openrouter_probe(status, body)
            assert result.status == "invalid", (status, body, result.status)


# ── 缺陷 4：文心 OAuth 跨字段不误判 ─────────────────────────

def _wenxin_probe(status, body):
    response = _FakeResponse(status, body)
    with patch.object(_wenxin, "make_client",
                      lambda *a, **k: _GetClient(response)):
        return _wenxin._probe(
            "https://aip.baidubce.com", "client-id", "client-secret")


def test_wenxin_cross_field_json_not_evidence():
    for status in (400, 401, 403):
        for body in (
            '{"error":"invalid","error_description":"client"}',
            '{"error":"invalid","message":"api key"}',
            '{"error_description":"invalid","message":"client"}',
            '{"error":"invalid","detail":"secret"}',
        ):
            result = _wenxin_probe(status, body)
            assert result.status == "error", (status, body, result.status)

    # _get_access_token 的同口径判定：跨字段不得报「鉴权失败」
    response = _FakeResponse(
        400, '{"error":"invalid","error_description":"client"}')
    with patch.object(_wenxin, "make_client",
                      lambda *a, **k: _GetClient(response)):
        token, error = _wenxin._get_access_token(
            "https://aip.baidubce.com", "client-id", "client-secret")
    assert token is None and error
    assert "鉴权失败" not in error, error


def test_wenxin_single_field_evidence_still_invalid():
    for status in (400, 401, 403):
        for body in (
            '{"error":"invalid_client"}',
            '{"error":"invalid client"}',
            '{"error_description":"invalid api key"}',
            '{"message":"invalid secret"}',
        ):
            result = _wenxin_probe(status, body)
            assert result.status == "invalid", (status, body, result.status)


# ── 缺陷 5：短信网关 _json_auth_rejected 跨字段不误判 ───────

class _GatewayClient:
    def __init__(self, response):
        self._response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, *args, **kwargs):
        self.calls.append((url, kwargs))
        return self._response


def _sms_data(vendor: str) -> dict:
    return {
        "vendor": vendor,
        "app_key": "k-secret",
        "app_secret": "s-secret",
        "extra_params": "",
    }


def _sms_call(vendor: str, status: int, body: str, action=None):
    response = _FakeResponse(status, body)
    with patch.object(_gateway, "make_client",
                      lambda *a, **k: _GatewayClient(response)):
        if action:
            return _gateway.run_action(action, {}, _sms_data(vendor))
        return _gateway.verify(_sms_data(vendor))


def test_sms_gateway_cross_field_json_not_evidence():
    cross_field_bodies = (
        '{"error":"invalid","field":"token"}',
        '{"error":"invalid","field":"api key"}',
        '{"error":"authentication","message":"failed"}',
        '{"error":"invalid","field":"login"}',
        '{"error":"invalid","details":{"reason":"token"}}',
    )
    for vendor in ("laaffic", "buka"):
        for status in (401, 403):
            for body in cross_field_bodies:
                result = _sms_call(vendor, status, body)
                assert result.status == "error", (vendor, status, body, result.status)
                action = _sms_call(vendor, status, body, action="account_info")
                assert action["ok"] is False, (vendor, status, body, action)
                assert "凭据无效" not in action["error"], (
                    vendor, status, body, action["error"])

    for body in ('["invalid", "token"]',
                 '["invalid", "api key"]',
                 '{"error":"invalid","field":"token"}'):
        assert _gateway._json_auth_rejected(json.loads(body)) is False, body

    # 2xx JSON 里的跨字段拆分同样不算凭据失效证据
    ok_body = '{"status":"0","balance":"5","error":"invalid","field":"token"}'
    result = _sms_call("laaffic", 200, ok_body)
    assert result.status == "valid", result


def test_sms_gateway_single_field_evidence_still_invalid():
    for vendor in ("laaffic", "buka"):
        for status in (401, 403):
            for body in (
                '{"reason":"invalid token"}',
                '{"reason":"Authentication error"}',
                '{"reason":"invalid api key"}',
                '{"reason":"invalid_api_key"}',
            ):
                result = _sms_call(vendor, status, body)
                assert result.status == "invalid", (vendor, status, body, result.status)
                action = _sms_call(vendor, status, body, action="account_info")
                assert action["ok"] is False and "凭据无效" in action["error"], (
                    vendor, status, body, action)
    assert _gateway._json_auth_rejected(
        {"error": "invalid", "reason": "invalid token"}) is True


# ── 缺陷 6：操作排序 order 缺省 999 ─────────────────────────

def _run_node(script: str) -> str:
    proc = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    assert proc.returncode == 0, f"node 执行失败：{proc.stderr}"
    return proc.stdout.strip()


def test_action_order_null_and_empty_default_to_999():
    vue = (ROOT / "frontend" / "src" / "views" / "Credentials.vue").read_text(
        encoding="utf-8")
    start = vue.index("/** 操作声明里的 order")
    end = vue.index("/** 点「操作」", start)
    code = vue[start:end]
    script = (
        f"const code = {json.dumps(code)};\n"
        "const api = new Function(code + '; return { actionOrder, groupActionItems }')();\n"
        "const vals = {\n"
        "  missing: api.actionOrder({}),\n"
        "  nullAction: api.actionOrder(null),\n"
        "  nullOrder: api.actionOrder({ order: null }),\n"
        "  empty: api.actionOrder({ order: '' }),\n"
        "  blank: api.actionOrder({ order: '   ' }),\n"
        "  abc: api.actionOrder({ order: 'abc' }),\n"
        "  bool: api.actionOrder({ order: false }),\n"
        "  arr: api.actionOrder({ order: [] }),\n"
        "  nan: api.actionOrder({ order: NaN }),\n"
        "  inf: api.actionOrder({ order: Infinity }),\n"
        "  zero: api.actionOrder({ order: 0 }),\n"
        "  neg: api.actionOrder({ order: -5 }),\n"
        "  numstr: api.actionOrder({ order: '10' }),\n"
        "};\n"
        "const grouped = api.groupActionItems([\n"
        "  { id: 'nullorder', group: 'A', order: null },\n"
        "  { id: 'empty', group: 'A', order: '' },\n"
        "  { id: 'normal', group: 'B', order: 10 },\n"
        "]).map(g => [g.name, g.items.map(i => i.id)]);\n"
        "const sameGroup = api.groupActionItems([\n"
        "  { id: 'n', group: 'G', order: null },\n"
        "  { id: 'o', group: 'G', order: 5 },\n"
        "]).map(g => g.items.map(i => i.id));\n"
        "console.log(JSON.stringify({ vals, grouped, sameGroup }));\n"
    )
    out = json.loads(_run_node(script))
    assert out["vals"] == {
        "missing": 999, "nullAction": 999, "nullOrder": 999,
        "empty": 999, "blank": 999, "abc": 999, "bool": 999,
        "arr": 999, "nan": 999, "inf": 999,
        "zero": 0, "neg": -5, "numstr": 10,
    }, out["vals"]
    assert out["grouped"] == [["B", ["normal"]], ["A", ["nullorder", "empty"]]], (
        out["grouped"])
    assert out["sameGroup"] == [["o", "n"]], out["sameGroup"]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {type(exc).__name__}: {exc}")
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
