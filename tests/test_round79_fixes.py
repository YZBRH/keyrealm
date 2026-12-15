"""Round 79 回归：操作菜单权限探测竞态 / 顶层非对象 JSON 证据 / 状态枚举文档。

覆盖缺陷：
1. Credentials.vue 操作菜单 capabilities 回调缺序号/行校验，旧行迟到响应覆盖新行菜单；
2. OpenRouter / 文心 / 短信网关 / 共享 LLM（及相关插件）401·403 证据解析丢弃顶层
   JSON 数组 / 字符串（含 Unicode 转义）；
3. docs/DATABASE.md 与 docs/MCP_API.md 的状态枚举注释遗漏 restricted。

运行：.venv/bin/python tests/test_round79_fixes.py
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

import llm_protocols  # noqa: E402


def _load_plugin(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_openrouter = _load_plugin("plugins/llm/openrouter/plugin.py", "r79_openrouter")
_wenxin = _load_plugin("plugins/llm/wenxin/plugin.py", "r79_wenxin")
_gateway = _load_plugin("plugins/mail/gateway/plugin.py", "r79_gateway")
_baidu = _load_plugin("plugins/api/baidu_ai/plugin.py", "r79_baidu")
_coze = _load_plugin("plugins/api/coze/plugin.py", "r79_coze")
_tikhub = _load_plugin("plugins/api/tikhub/plugin.py", "r79_tikhub")
_metaso = _load_plugin("plugins/api/metaso/plugin.py", "r79_metaso")
_okx = _load_plugin("plugins/exchange/okx/plugin.py", "r79_okx")
_wandb = _load_plugin("plugins/dev/wandb/plugin.py", "r79_wandb")
_ctyun = _load_plugin("plugins/cloud/ctyun/plugin.py", "r79_ctyun")
_ilink = _load_plugin("plugins/im/wechat_ilink/plugin.py", "r79_ilink")
_guosen = _load_plugin("plugins/exchange/guosen/plugin.py", "r79_guosen")
_dingtalk = _load_plugin("plugins/im/dingtalk/plugin.py", "r79_dingtalk")


class JsonResponse:
    def __init__(self, status: int, body: str):
        self.status_code = status
        self.text = body
        self.headers = {}

    def json(self):
        return json.loads(self.text)


class _CM:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, *args, **kwargs):
        return self.response

    def post(self, *args, **kwargs):
        return self.response

    def request(self, *args, **kwargs):
        return self.response


def _patched_client(module, response, attr="make_client"):
    @contextmanager
    def cm():
        old = getattr(module, attr)
        setattr(module, attr, lambda *a, **k: _CM(response))
        try:
            yield
        finally:
            setattr(module, attr, old)
    return cm()


# ── 缺陷 1：操作菜单 capabilities 过期响应 ──────────────────

def _run_node(script: str) -> str:
    proc = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    assert proc.returncode == 0, f"node 执行失败：{proc.stderr}"
    return proc.stdout.strip()


def test_action_menu_stale_capabilities_are_dropped():
    vue = (ROOT / "frontend" / "src" / "views" / "Credentials.vue").read_text(
        encoding="utf-8")

    def slice_between(start: str, end: str) -> str:
        i = vue.index(start)
        j = vue.index(end, i)
        return vue[i:j]

    filter_code = slice_between(
        "function filterActions(actions, caps) {",
        "/**\n * 找出「只该被行内下钻调用」")
    row_only_code = slice_between(
        "function rowOnlyActionIds(actions) {", "const actionMenu = ref(")
    open_code = slice_between(
        "async function openActions(row, event) {", "function pickFromMenu(action) {")
    pick_code = slice_between("function pickFromMenu(action) {", "/** 统一入口")

    harness = f"""
{filter_code}
{row_only_code}
{open_code}
{pick_code}
const actionMenu = {{ value: {{ visible: false, x: 0, y: 0, row: null, items: [], all: [], note: '', pending: false }} }};
const calls = {{ opened: [], alerts: [], placed: 0 }};
function closeActionMenu() {{ actionMenu.value.visible = false; }}
async function placeActionMenu(rect) {{ calls.placed += 1; }}
function openAction(cred, action, seed, extra) {{
  calls.opened.push({{ cred: cred.id, action: action.id, actions: (extra && extra.actions || []).map(a => a.id) }});
}}
const ElMessage = {{ error: () => {{}}, info: () => {{}} }};
const ElMessageBox = {{ alert: (m) => {{ calls.alerts.push(String(m)); return Promise.resolve(); }} }};
const actions = [{{ id: 'x', name: 'X', kind: 'form' }}, {{ id: 'y', name: 'Y', kind: 'form' }}];
const api = {{ listCredentialActions: async () => actions.map(a => ({{ ...a }})) }};
let resolveA = null;
const loadCapabilities = (id) => {{
  if (id === 1) return new Promise((resolve) => {{ resolveA = resolve; }});
  return Promise.resolve({{ available: ['x'], note: 'B note', error: false }});
}};
const ev = {{ currentTarget: {{ getBoundingClientRect: () => ({{ left: 10, top: 10, bottom: 30 }}) }}, clientX: 10, clientY: 10 }};
const tick = () => new Promise(r => setImmediate(r));
await openActions({{ id: 1, name: 'A' }}, ev);
await tick();
const afterA = {{ visible: actionMenu.value.visible, row: actionMenu.value.row.id, items: actionMenu.value.items.map(i => i.id) }};
closeActionMenu();
await openActions({{ id: 2, name: 'B' }}, ev);
await tick();
const afterB = {{ visible: actionMenu.value.visible, row: actionMenu.value.row.id, items: actionMenu.value.items.map(i => i.id), note: actionMenu.value.note }};
resolveA({{ available: ['x', 'y'], note: 'A note', error: false }});
await tick();
const afterLate = {{ visible: actionMenu.value.visible, row: actionMenu.value.row.id, items: actionMenu.value.items.map(i => i.id), note: actionMenu.value.note }};
const menu = actionMenu.value;
if (menu.items.some(i => i.id === 'y')) {{
  pickFromMenu(menu.items.find(i => i.id === 'y'));
}}
const openedAfterLate = calls.opened.slice();
// 关闭菜单后旧响应也不得重新打开提示或修改状态
closeActionMenu();
await openActions({{ id: 1, name: 'A' }}, ev);
await tick();
closeActionMenu();
resolveA({{ available: [], note: 'stale', error: false }});
await tick();
const afterClosedLate = {{ visible: actionMenu.value.visible, alerts: calls.alerts.length }};
console.log(JSON.stringify({{ afterA, afterB, afterLate, openedAfterLate, afterClosedLate }}));
"""
    out = json.loads(_run_node(
        "const code = " + json.dumps(harness) + ";\n"
        "(new (Object.getPrototypeOf(async function(){}).constructor)(code))();\n"
        "// placeholder"))
    assert out["afterA"] == {"visible": True, "row": 1, "items": ["x", "y"]}
    assert out["afterB"] == {
        "visible": True, "row": 2, "items": ["x"], "note": "B note"}
    assert out["afterLate"] == {
        "visible": True, "row": 2, "items": ["x"], "note": "B note"}
    assert out["openedAfterLate"] == []
    assert out["afterClosedLate"] == {"visible": False, "alerts": 0}


# ── 缺陷 2：顶层非对象 JSON 证据（OpenRouter / 文心 / 网关 / LLM）──

def _openrouter_probe(status: int, body: str):
    resp = JsonResponse(status, body)
    with patch.object(_openrouter, "make_client", lambda *a, **k: _CM(resp)):
        return _openrouter._probe_auth_key("https://openrouter.ai/api/v1", "sk-test")


def test_openrouter_top_level_json_evidence():
    for status in (401, 403):
        for body in ('["invalid_api_key"]', '"invalid_api_key"',
                     '"\\u0069nvalid_api_key"', '["\\u0069nvalid_api_key"]',
                     '"invalid api key"', '["invalid api key"]'):
            result = _openrouter_probe(status, body)
            assert result.status == "invalid", (status, body, result.status)
        # 非 JSON 与跨字段仍不判 invalid
        for body in ("invalid api key", '["invalid", "api key"]',
                     '{"error":"invalid","field":"api key"}'):
            assert _openrouter_probe(status, body).status == "error", (status, body)


def _wenxin_probe(status: int, body: str):
    resp = JsonResponse(status, body)
    with patch.object(_wenxin, "make_client", lambda *a, **k: _CM(resp)):
        return _wenxin._probe("https://aip.baidubce.com", "client-id", "client-secret")


def test_wenxin_top_level_json_evidence():
    for status in (400, 401, 403):
        for body in ('["invalid_client"]', '"invalid_client"',
                     '"\\u0069nvalid_client"', '["\\u0069nvalid_client"]',
                     '"invalid api key"'):
            result = _wenxin_probe(status, body)
            assert result.status == "invalid", (status, body, result.status)
        for body in ("invalid client", "<html>invalid client</html>",
                     '["invalid", "client"]',
                     '{"error":"invalid","error_description":"client"}'):
            assert _wenxin_probe(status, body).status == "error", (status, body)

    # _get_access_token 同口径
    for body in ('["invalid_client"]', '"\\u0069nvalid_client"'):
        resp = JsonResponse(401, body)
        with patch.object(_wenxin, "make_client", lambda *a, **k: _CM(resp)):
            token, error = _wenxin._get_access_token(
                "https://aip.baidubce.com", "client-id", "client-secret")
        assert token is None and "鉴权失败" in (error or ""), (body, error)


def _sms_call(vendor: str, status: int, body: str, action=None):
    resp = JsonResponse(status, body)
    with patch.object(_gateway, "make_client", lambda *a, **k: _CM(resp)):
        data = {"vendor": vendor, "app_key": "k-secret",
                "app_secret": "s-secret", "extra_params": ""}
        if action:
            return _gateway.run_action(action, {}, data)
        return _gateway.verify(data)


def test_sms_gateway_top_level_json_evidence():
    for vendor in ("laaffic", "buka"):
        for status in (401, 403):
            for body in ('["invalid token"]', '"invalid token"',
                         '"\\u0069nvalid token"', '["\\u0069nvalid token"]'):
                result = _sms_call(vendor, status, body)
                assert result.status == "invalid", (vendor, status, body, result.status)
                action = _sms_call(vendor, status, body, action="account_info")
                assert action["ok"] is False and "凭据无效" in action["error"], (
                    vendor, status, body, action)
            for body in ('["invalid", "token"]', "invalid token",
                         "<html>invalid token</html>"):
                result = _sms_call(vendor, status, body)
                assert result.status == "error", (vendor, status, body, result.status)
                action = _sms_call(vendor, status, body, action="account_info")
                assert action["ok"] is False and "凭据无效" not in action["error"], (
                    vendor, status, body, action)


def _resp(status: int, body: str) -> httpx.Response:
    return httpx.Response(
        status, text=body,
        request=httpx.Request("POST", "http://relay.example/v1/models"))


class _RespClient:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, *args, **kwargs):
        return self.response


def test_llm_protocols_top_level_json_evidence():
    for status in (401, 403):
        for body in ('"\\u0069nvalid_api_key"', '["\\u0069nvalid_api_key"]',
                     '"invalid api key"', '["invalid api key"]'):
            for result in (
                llm_protocols._interpret_simple(_resp(status, body)),
                llm_protocols._interpret_chat(_resp(status, body)),
            ):
                assert result.status == "invalid", (status, body, result.status)
        for body in ("invalid api key", "<html>invalid api key</html>",
                     '["invalid", "api key"]',
                     '{"error":"invalid","field":"api key"}'):
            for result in (
                llm_protocols._interpret_simple(_resp(status, body)),
                llm_protocols._interpret_chat(_resp(status, body)),
            ):
                assert result.status == "error", (status, body, result.status)
    body = '"\\u0069nvalid_api_key"'
    response = _resp(401, body)
    with patch.object(llm_protocols, "make_client",
                      lambda *a, **k: _RespClient(response)), \
            patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
        result = llm_protocols.probe_openai_responses(
            "http://relay.example/v1", "sk-test", "test-model")
    assert result.status == "invalid", result.status


# ── 同类 sweep：其他 JSON 证据匹配辅助函数 ───────────────────

def test_baidu_ai_top_level_json_and_cross_field():
    for payload in (["invalid_client"], "invalid_client"):
        assert _baidu._oauth_auth_rejected(payload) is True
    for payload in ({"error": "invalid", "error_description": "client"},
                    ["invalid", "client"]):
        assert _baidu._oauth_auth_rejected(payload) is False
    assert _baidu._probe_auth_failed_text(["invalid token"]) is True
    assert _baidu._probe_auth_failed_text({"error": "invalid", "code": "api key"}) is False
    for body in ('["invalid_client"]', '"\\u0069nvalid_client"'):
        resp = JsonResponse(401, body)
        with patch.object(_baidu, "make_client", lambda *a, **k: _CM(resp)):
            token, error, rejected, _ttl = _baidu._get_access_token(
                "https://x.example", "ak", "sk")
        assert token is None and rejected is True, (body, error, rejected)


def test_coze_top_level_json_and_cross_field():
    def verify(status, body):
        resp = JsonResponse(status, body)
        with patch.object(_coze, "make_client", lambda *a, **k: _CM(resp)):
            return _coze.verify({"api_key": "pat", "base_url": "https://api.coze.cn"})

    for body in ('["invalid token"]', '"invalid token"',
                 '"\\u0069nvalid token"', '["\\u0069nvalid token"]'):
        assert verify(403, body).status == "invalid", body
    assert verify(403, '["permission denied"]').status == "restricted"
    for body in ('{"error":"invalid","field":"token"}',
                 '["invalid", "token"]',
                 '"<html>403 Forbidden</html>"',
                 "<html>403 Forbidden</html>"):
        assert verify(403, body).status == "error", body


def test_tikhub_top_level_json_and_cross_field():
    def verify(status, body):
        resp = JsonResponse(status, body)
        with patch.object(_tikhub, "make_client", lambda *a, **k: _CM(resp)):
            return _tikhub.verify({"api_key": "k-secret"})

    for status in (401, 403):
        for body in ('["invalid token"]', '"invalid token"',
                     '"\\u0069nvalid token"'):
            assert verify(status, body).status == "invalid", (status, body)
        for body in ('{"error":"invalid","field":"token"}',
                     '["invalid", "token"]',
                     '"<html>invalid token</html>"'):
            assert verify(status, body).status == "error", (status, body)
    assert verify(403, '["forbidden"]').status == "restricted"


def test_metaso_top_level_json_evidence():
    def verify(status, body):
        resp = JsonResponse(status, body)
        with patch.object(_metaso, "make_client", lambda *a, **k: _CM(resp)):
            return _metaso.verify({"api_key": "mk_test"})

    for status in (401, 403):
        for body in ('["Unauthorized"]', '"Unauthorized"',
                     '"invalid api key"', '"\\u0069nvalid api key"'):
            assert verify(status, body).status == "invalid", (status, body)
        for body in ("Unauthorized", "<html>Unauthorized</html>",
                     '{"message":"Forbidden"}', '"invalid request"',
                     '["invalid request"]'):
            assert verify(status, body).status == "error", (status, body)


def test_okx_top_level_json_evidence():
    data = {"api_key": "key-123456", "secret_key": "secret-abcdef",
            "passphrase": "pass-xyz"}

    def verify(status, body):
        resp = JsonResponse(status, body)
        with patch.object(_okx, "make_client", lambda *a, **k: _CM(resp)):
            return _okx.verify(data)

    for status in (401, 403):
        for body in ('["invalid api key"]', '"invalid api key"',
                     '"\\u0069nvalid api key"', '["invalid_api_key"]'):
            assert verify(status, body).status == "invalid", (status, body)
        for body in ('["invalid", "api key"]', "invalid api key",
                     "<html>invalid api key</html>"):
            assert verify(status, body).status == "error", (status, body)


def test_wandb_top_level_json_and_cross_field():
    data = {"api_key": "wandb_v1_test_key_1234567890"}

    def verify(status, body):
        resp = JsonResponse(status, body)
        with patch.object(_wandb, "make_client", lambda *a, **k: _CM(resp)):
            return _wandb.verify(data)

    for body in ('["permission denied"]', '"\\u0066orbidden"'):
        assert verify(403, body).status == "restricted", body
    for body in ('{"errors":[{"message":"invalid",'
                 '"extensions":{"code":"api key"}}]}',
                 "<html>403 Forbidden</html>"):
        assert verify(403, body).status == "error", body


def test_ctyun_cross_field_and_top_level_json():
    for body in ('["invalid app id"]', '"invalid app id"',
                 '"\\u0069nvalid app id"'):
        assert _ctyun._classify(401, body, "AKx", "sk")[0] == "invalid", body
    for body in ('{"errorCode":"SomeBusinessError","message":"quota exceeded"}',
                 '{"a":"invalid app","b":"id"}',
                 '["invalid", "app id"]',
                 "invalid app id"):
        assert _ctyun._classify(401, body, "AKx", "sk")[0] == "error", body


def test_ilink_top_level_json_auth_evidence():
    assert _ilink._auth_failed(json.loads('"session expired"'), None, "") is True
    assert _ilink._auth_failed(json.loads('["\\u0073ession expired"]'), None, "") is True
    assert _ilink._auth_failed(None, None, "") is False


def test_guosen_top_level_json_auth_evidence():
    def verify(status, body):
        resp = JsonResponse(status, body)
        with patch.object(_guosen, "_legacy_client", lambda: _CM(resp)):
            return _guosen.verify({"kind": "skill_gateway",
                                   "api_key": "V2V-test-key",
                                   "soft_name": "tx_skills"})

    assert verify(401, '["invalid api key"]').status == "invalid"
    assert verify(403, '"invalid api key"').status == "invalid"
    assert verify(401, "<html>invalid api key</html>").status == "error"


def test_dingtalk_top_level_json_auth_evidence():
    resp = JsonResponse(401, '"\\u0069nvalidAppKey"')
    with patch.object(_dingtalk, "make_client", lambda *a, **k: _CM(resp)):
        token, expires, failure = _dingtalk._gettoken_raw("k", "s")
    assert token is None and expires is None and failure is not None
    assert failure.status == "invalid", failure


# ── 缺陷 3：状态枚举文档 ───────────────────────────────────

def test_status_enum_docs_include_restricted():
    db_doc = (ROOT / "docs" / "DATABASE.md").read_text(encoding="utf-8")
    assert "valid / restricted / invalid / error / unknown" in db_doc
    mcp_doc = (ROOT / "docs" / "MCP_API.md").read_text(encoding="utf-8")
    assert "valid / restricted / invalid / error / unknown" in mcp_doc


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
