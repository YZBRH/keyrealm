"""Round 84 回归：LLM 400 证据一致性、CLI restricted 计数、前端 last_valid_at、CodeBuddy 候选证据。

覆盖缺陷：
1. ``_interpret_simple`` 的 HTTP 400 分支未走 ``_credential_invalid_evidence``，与
   ``_interpret_chat`` 结论不一致；同类 sweep 覆盖 Responses 探针 400、Gemini `/models`
   与 Ultramsg 4xx 的 JSON 字符串证据匹配；
2. CLI ``verify`` 把 ``restricted`` 计为失败（标记 ``!`` / 汇总失败 / 退出码 1），与调度器 /
   界面批量验证口径不一致；
3. 前端单条验证 ``verifyCredential`` 仅在 ``valid`` 时刷新 ``last_valid_at``，``restricted``
   不刷新；同类 sweep 覆盖开发模式 Mock 的单条 / 批量验证；
4. CodeBuddy 额度探测在首个 X-Domain 候选收到明确 401/403 无效证据后，后续候选的 5xx /
   网络异常 / 非预期 200 丢弃该证据并回退本地 JWT 判有效。

运行：.venv/bin/python tests/test_round84_fixes.py
"""
from __future__ import annotations

import base64
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "llm"))
sys.path.insert(0, str(ROOT / "tests"))

import llm_protocols  # noqa: E402
from _testutil import run_cli  # noqa: E402

PASSWORD = "TestPass!123"


def _load_plugin(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_gemini = _load_plugin("plugins/llm/gemini/plugin.py", "r84_gemini")
_gateway = _load_plugin("plugins/mail/gateway/plugin.py", "r84_gateway")
_codebuddy = _load_plugin("plugins/llm/codebuddy/plugin.py", "r84_codebuddy")


def _resp(status: int, body: str, url: str = "http://relay.example/v1/models"):
    return httpx.Response(status, text=body,
                          request=httpx.Request("GET", url))


# ── 缺陷 1：LLM 400 鉴权证据一致性 + 同类 sweep ───────────

_400_AUTH_EVIDENCE = (
    '{"error":"\\u0069nvalid_api_key"}',
    '["\\u0069nvalid_api_key"]',
    '"\\u0069nvalid_api_key"',
    '{"error":{"code":"invalid_client"}}',
)


def test_simple_400_auth_evidence_matches_chat():
    for body in _400_AUTH_EVIDENCE:
        simple = llm_protocols._interpret_simple(_resp(400, body))
        chat = llm_protocols._interpret_chat(_resp(
            400, body, "http://relay.example/v1/chat/completions"))
        assert simple.status == "invalid", (body, simple)
        assert chat.status == "invalid", (body, chat)
        assert "HTTP 400 鉴权失败" in simple.message, simple.message

    # 既有 400 鉴权文案仍判 invalid；无证据 / 跨字段泛化文案仍判 error
    for body in ('{"error":{"message":"Please pass a valid API key"}}',
                 '{"error":{"message":"invalid_iam_token"}}'):
        assert llm_protocols._interpret_simple(_resp(400, body)).status == "invalid", body
    for body in ('{"error":"Unauthorized"}',
                 '{"error":{"message":"model not found"}}',
                 '{"error":"invalid","field":"api key"}',
                 '["invalid","api_key"]'):
        result = llm_protocols._interpret_simple(_resp(400, body))
        assert result.status == "error", (body, result)


class _FakeClient:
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

    def request(self, *args, **kwargs):
        return self._response


def _probe_responses(status: int, body: str):
    response = httpx.Response(
        status, text=body,
        request=httpx.Request("POST", "http://relay.example/v1/responses"))
    with patch.object(llm_protocols, "make_client",
                      lambda *a, **k: _FakeClient(response)), \
            patch.object(llm_protocols, "_TRANSIENT_STATUS", ()):
        return llm_protocols.probe_openai_responses(
            "http://relay.example/v1", "sk-test", "test-model")


def test_responses_400_auth_evidence_is_invalid():
    for body in _400_AUTH_EVIDENCE:
        result = _probe_responses(400, body)
        assert result.status == "invalid", (body, result)
    model = _probe_responses(400, '{"error":{"message":"model not found"}}')
    assert model.status == "error", model
    assert "验证模型不可用" in model.message, model.message
    generic = _probe_responses(400, '{"error":"Unauthorized"}')
    assert generic.status == "error", generic


def _gemini_probe(status: int, body: str):
    response = httpx.Response(
        status, text=body,
        request=httpx.Request(
            "GET", "https://generativelanguage.googleapis.com/v1beta/models?key=test"))
    with patch.object(_gemini, "make_client", lambda *a, **k: _FakeClient(response)):
        return _gemini._probe(
            "https://generativelanguage.googleapis.com/v1beta", "test-key")


def test_sweep_gemini_json_evidence_handles_escapes_and_top_level():
    for status in (400, 401, 403):
        for body in (
            '{"error":{"code":403,"message":"\\u0041PI key not valid"}}',
            '["\\u0041PI key not valid"]',
            '"\\u0041PI key not valid"',
            '{"error":{"message":"This API key was reported as leaked."}}',
        ):
            result = _gemini_probe(status, body)
            assert result.status == "invalid", (status, body, result)
        for body in (
            '{"error":{"message":"Unauthorized"}}',
            '{"error":{"a":"API key","b":"not valid"}}',
            '{"api key not valid": false}',
        ):
            result = _gemini_probe(status, body)
            assert result.status == "error", (status, body, result)


class _TextResponse:
    def __init__(self, status: int, body: str):
        self.status_code = status
        self.text = body

    def json(self):
        return json.loads(self.text)


def _ultramsg_verify(status: int, body: str):
    response = _TextResponse(status, body)
    with patch.object(_gateway, "make_client", lambda *a, **k: _FakeClient(response)):
        return _gateway._verify_ultramsg("123", "token")


def test_sweep_ultramsg_json_evidence_per_value():
    for body in (
        '{"error":"unauthorized"}',
        '{"error":"\\u0075nauthorized"}',
        '["\\u0069nvalid_token"]',
        '"\\u0069nvalid login"',
    ):
        result = _ultramsg_verify(401, body)
        assert result.status == "invalid", (body, result)
    for body in (
        '{"unauthorized": false}',
        '{"error":"ok"}',
        '{"error":"invalid","field":"token"}',
        "<html>unauthorized</html>",
        "",
    ):
        result = _ultramsg_verify(401, body)
        assert result.status == "error", (body, result)


# ── 缺陷 2：CLI verify 将 restricted 计入有效 ─────────────

def _fake_plugin_dir(tmp: Path) -> Path:
    plugins_dir = tmp / "plugins"
    (plugins_dir / "api").mkdir(parents=True)
    shutil.copy2(ROOT / "plugins" / "api" / "category.json",
                 plugins_dir / "api" / "category.json")
    for ptype, status in (
        ("test_offline_valid", "valid"),
        ("test_offline_restricted", "restricted"),
        ("test_offline_invalid", "invalid"),
    ):
        pdir = plugins_dir / ptype
        pdir.mkdir()
        (pdir / "manifest.json").write_text(json.dumps({
            "name": f"离线测试插件 {status}",
            "version": "1.0.0",
            "credential_type": ptype,
            "fields": [{
                "key": "token", "label": "Token", "type": "password",
                "required": True, "sensitive": True,
            }],
        }, ensure_ascii=False), encoding="utf-8")
        (pdir / "plugin.py").write_text(
            "from backend.plugin_sdk import VerifyResult\n\n\n"
            "def verify(data):\n"
            f"    return VerifyResult(status={status!r}, message='离线校验 {status}')\n",
            encoding="utf-8",
        )
    return plugins_dir


def test_cli_verify_restricted_counts_as_valid():
    with tempfile.TemporaryDirectory(prefix="kr-r84-cli-") as td:
        tmp = Path(td)
        state = tmp / "state.json"
        plugins_dir = _fake_plugin_dir(tmp)

        def cli(*args):
            return run_cli(tmp, *args, password=PASSWORD, state_file=state,
                           plugins_dir=plugins_dir)

        assert cli("init").returncode == 0
        for ptype, name in (("test_offline_valid", "valid-one"),
                            ("test_offline_restricted", "limited-one")):
            res = cli("--json", "add", "--type", ptype, "--name", name,
                      "-f", "token=dummy-token", "--no-verify")
            assert res.returncode == 0, res.stderr

        human = cli("verify", "--all")
        assert human.returncode == 0, (human.stdout, human.stderr)
        assert "共 2 条：有效 2，失败 0" in human.stdout, human.stdout
        assert "失败 1" not in human.stdout, human.stdout
        restricted_line = next(
            line for line in human.stdout.splitlines() if "limited-one" in line)
        assert restricted_line.startswith("✓"), restricted_line
        assert "受限" in restricted_line, restricted_line

        res = cli("--json", "add", "--type", "test_offline_invalid",
                  "--name", "bad-one", "-f", "token=dummy-token", "--no-verify")
        assert res.returncode == 0, res.stderr
        mixed = cli("verify", "--all")
        assert mixed.returncode == 1, (mixed.stdout, mixed.stderr)
        assert "共 3 条：有效 2，失败 1" in mixed.stdout, mixed.stdout
        bad_line = next(
            line for line in mixed.stdout.splitlines() if "bad-one" in line)
        assert bad_line.startswith("✗"), bad_line


# ── 缺陷 3：前端 restricted 刷新 last_valid_at ────────────

def _vault_verify_result(status: str) -> dict:
    src = (ROOT / "frontend" / "src" / "stores" / "vault.js").read_text(
        encoding="utf-8")
    m = re.search(r"async verifyCredential\(id\)\s*\{(.*?)\n    \},", src, re.S)
    assert m, "未找到 vault.js verifyCredential 方法"
    body = m.group(1)
    with tempfile.TemporaryDirectory(prefix="kr-r84-vault-") as td:
        runner = Path(td) / "runner.mjs"
        runner.write_text(
            f"const api = {{ verifyCredential: async () => ({{ status: {json.dumps(status)}, message: 'msg' }}) }}\n"
            "const store = {\n"
            "  credentials: [{ id: 7, status: 'unknown', status_detail: {},\n"
            "    last_valid_at: null, last_verified_at: null }],\n"
            f"  async verifyCredential(id) {{{body}\n  }},\n"
            "}\n"
            "await store.verifyCredential(7)\n"
            "console.log(JSON.stringify(store.credentials[0]))\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            ["node", str(runner)], cwd=str(Path(td)), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        assert proc.returncode == 0, f"node 运行失败：{proc.stderr}\n{proc.stdout}"
        return json.loads(proc.stdout.strip().splitlines()[-1])


def test_vault_verify_restricted_updates_last_valid_at():
    for status in ("valid", "restricted"):
        row = _vault_verify_result(status)
        assert row["status"] == status, row
        assert row["last_verified_at"], row
        assert row["last_valid_at"] == row["last_verified_at"], (status, row)
    row = _vault_verify_result("invalid")
    assert row["status"] == "invalid", row
    assert row["last_verified_at"], row
    assert row["last_valid_at"] is None, row


def test_sweep_mock_verify_last_valid_at_includes_restricted():
    vault = (ROOT / "frontend" / "src" / "stores" / "vault.js").read_text(
        encoding="utf-8")
    mock = (ROOT / "frontend" / "src" / "api" / "mock.js").read_text(
        encoding="utf-8")
    assert ("if (result.status === 'valid' || result.status === 'restricted') "
            "target.last_valid_at = now") in vault
    assert mock.count(
        "if (status === 'valid' || status === 'restricted') target.last_valid_at = now"
    ) == 2, "mock.js 单条 / 批量验证均应在 restricted 时刷新 last_valid_at"


# ── 缺陷 4：CodeBuddy 候选证据不被后续异常覆盖 ──────────

class _SeqClient:
    def __init__(self, actions):
        self.actions = list(actions)
        self.domains: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, headers=None, json=None, **kwargs):
        self.domains.append((headers or {}).get("X-Domain", ""))
        action = self.actions.pop(0)
        if isinstance(action, Exception):
            raise action
        return action


class _CBResponse:
    def __init__(self, status: int, body: str):
        self.status_code = status
        self.text = body

    def json(self):
        return json.loads(self.text)


def _jwt(exp: int) -> str:
    raw = base64.urlsafe_b64encode(
        json.dumps({"exp": exp}).encode("utf-8")).decode("ascii").rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{raw}."


def _cb_probe(actions, candidates=("test.local", "127.0.0.1:1234")):
    client = _SeqClient(actions)
    with patch.object(_codebuddy, "make_client", lambda *a, **k: client):
        result = _codebuddy._probe_quota(
            "http://127.0.0.1:1234", "access-token", "uid-1", "", list(candidates))
    return result, client.domains


def test_codebuddy_auth_evidence_survives_later_candidate_failures():
    cases = (
        ("502", _CBResponse(502, "<html>bad gateway</html>")),
        ("500-json", _CBResponse(500, '{"code":500,"message":"upstream"}')),
        ("200-shape", _CBResponse(200, "{}")),
        ("network", httpx.ConnectError("boom")),
    )
    for label, second in cases:
        probe, _domains = _cb_probe([
            _CBResponse(401, '{"code":401,"message":"invalid_token"}'),
            second,
        ])
        verdict, _quota, _domain, code = probe
        assert verdict == "auth_failed", (label, verdict)
        assert code == 401, (label, code)

    # 无任何 401/403 证据时仍保持 unknown（5xx / 200 异常不误判）
    for second in (_CBResponse(502, "<html>bad</html>"),
                   _CBResponse(200, "{}"),
                   httpx.ConnectError("boom")):
        probe, _domains = _cb_probe([second])
        assert probe[0] == "unknown", (second, probe)


def test_codebuddy_verify_does_not_fall_back_to_local_valid():
    unexpired = _jwt(4102444800)
    data = {"access_token": unexpired, "uid": "uid-1", "domain": "test.local"}
    cases = (
        _CBResponse(502, "<html>bad gateway</html>"),
        _CBResponse(500, '{"code":500,"message":"upstream"}'),
        _CBResponse(200, "{}"),
        httpx.ConnectError("boom"),
    )
    for second in cases:
        client = _SeqClient([
            _CBResponse(401, '{"code":401,"message":"invalid_token"}'),
            second,
        ])
        with patch.object(_codebuddy, "make_client", lambda *a, **k: client), \
                patch.object(_codebuddy, "_endpoint_for",
                             lambda domain: "http://127.0.0.1:1234"):
            result = _codebuddy.verify(data)
        assert result.status == "invalid", (second, result)
        assert "上游返回 401" in result.message, result.message
        assert client.domains == ["test.local", "127.0.0.1:1234"], client.domains

    # 后续候选明确成功（200 + 业务码 0）时仍可判 valid
    ok = _CBResponse(200, '{"code":0,"data":{"Response":{"Data":{"Accounts":[]}}}}')
    client = _SeqClient([
        _CBResponse(401, '{"code":401,"message":"invalid_token"}'),
        ok,
    ])
    with patch.object(_codebuddy, "make_client", lambda *a, **k: client), \
            patch.object(_codebuddy, "_endpoint_for",
                         lambda domain: "http://127.0.0.1:1234"):
        result = _codebuddy.verify(data)
    assert result.status == "valid", result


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
