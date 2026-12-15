"""Round 82 回归：通用 JSON 错误词不再误判凭据无效（国信 / 微信 iLink / 秘塔 + 同类 sweep）。

覆盖缺陷：
1. 国信证券 401/403 顶层 JSON 证据把 ``invalid`` / ``invalid parameter`` /
   跨字段 ``{"error":"invalid","field":"api key"}`` 判 invalid；
2. 微信 iLink Bot 401/403 把 ``token rate limit`` / ``authentication service unavailable`` /
   ``session cache miss`` 等泛化 JSON 判登录态失效；
3. 秘塔 401/403 顶层 JSON 字符串/数组 ``invalid request`` 被裸 ``invalid`` 误判 invalid，
   并同步收紧 200 业务错误路径的同类宽泛关键词；
4. 同类 sweep：b1e7346 同步过的其他 JSON 证据匹配辅助函数对泛化错误词保持 error。

运行：.venv/bin/python tests/test_round82_fixes.py
"""
from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(LLM_DIR))

import llm_protocols  # noqa: E402


def _load_plugin(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_guosen = _load_plugin("plugins/exchange/guosen/plugin.py", "r82_guosen")
_ilink = _load_plugin("plugins/im/wechat_ilink/plugin.py", "r82_ilink")
_metaso = _load_plugin("plugins/api/metaso/plugin.py", "r82_metaso")
_baidu = _load_plugin("plugins/api/baidu_ai/plugin.py", "r82_baidu")
_coze = _load_plugin("plugins/api/coze/plugin.py", "r82_coze")
_tikhub = _load_plugin("plugins/api/tikhub/plugin.py", "r82_tikhub")
_ctyun = _load_plugin("plugins/cloud/ctyun/plugin.py", "r82_ctyun")
_wandb = _load_plugin("plugins/dev/wandb/plugin.py", "r82_wandb")
_okx = _load_plugin("plugins/exchange/okx/plugin.py", "r82_okx")
_dingtalk = _load_plugin("plugins/im/dingtalk/plugin.py", "r82_dingtalk")
_openrouter = _load_plugin("plugins/llm/openrouter/plugin.py", "r82_openrouter")
_wenxin = _load_plugin("plugins/llm/wenxin/plugin.py", "r82_wenxin")
_gateway = _load_plugin("plugins/mail/gateway/plugin.py", "r82_gateway")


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


GENERIC_BODIES = (
    '{"error":"invalid request"}',
    '{"message":"invalid parameter"}',
    '{"error":"invalid","field":"api key"}',
    '{"error":"invalid"}',
    '{"error":"token rate limit"}',
    '{"message":"authentication service unavailable"}',
    '{"error":"session cache miss"}',
)


# ── 缺陷 1：国信证券 401/403 明确凭据短语 ────────────────────

def _guosen_verify(status: int, body: str):
    resp = JsonResponse(status, body)
    with _patched_client(_guosen, resp, attr="_legacy_client"):
        return _guosen.verify({"kind": "skill_gateway", "api_key": "k",
                               "soft_name": "tx_skills"})


def test_guosen_generic_json_errors_are_error():
    for status in (401, 403):
        for body in GENERIC_BODIES:
            result = _guosen_verify(status, body)
            assert result.status == "error", (status, body, result)
    assert _guosen._credential_rejected_evidence(
        "", "", {"error": "invalid", "field": "api key"}) is False


def test_guosen_credential_specific_evidence_still_invalid():
    for status in (401, 403):
        for body in (
            '["invalid api key"]',
            '"invalid api key"',
            '{"msg":"invalid api key"}',
            '{"error":"invalid_api_key"}',
            '{"message":"API密钥无效"}',
        ):
            result = _guosen_verify(status, body)
            assert result.status == "invalid", (status, body, result)
        # 业务码 197001 仍明确判 invalid
        assert _guosen_verify(status, '{"result":{"code":197001}}').status == "invalid"


# ── 缺陷 2：微信 iLink 登录态失效证据收紧 ────────────────────

ILINK_DATA = {"account": "botid@im.bot", "credential": "secret1234567890"}


def _ilink_verify(status: int, body: str):
    resp = JsonResponse(status, body)
    with _patched_client(_ilink, resp):
        return _ilink.verify(ILINK_DATA)


def _ilink_action(status: int, body: str):
    resp = JsonResponse(status, body)
    with _patched_client(_ilink, resp):
        return _ilink.run_action("messages", {"wait": 0}, ILINK_DATA)


def test_ilink_generic_json_errors_are_error():
    bodies = (
        '{"error":"token rate limit"}',
        '{"message":"authentication service unavailable"}',
        '{"error":"session cache miss"}',
        '{"error":"session","detail":"expired"}',
    )
    for status in (401, 403):
        for body in bodies:
            result = _ilink_verify(status, body)
            assert result.status == "error", (status, body, result)
            assert "登录态已失效" not in result.message
            action = _ilink_action(status, body)
            assert action["ok"] is False, (status, body, action)
            assert "登录态已失效" not in action["error"]
    assert _ilink._auth_failed({"error": "session", "detail": "expired"}, None, "") is False


def test_ilink_explicit_session_expired_evidence_still_invalid():
    for status in (401, 403):
        for body in (
            '{"ret":-14,"errmsg":"session expired"}',
            '"session expired"',
            '["\\u0073ession expired"]',
            '{"error":"token expired"}',
            '{"message":"登录态已失效"}',
        ):
            result = _ilink_verify(status, body)
            assert result.status == "invalid", (status, body, result)
            action = _ilink_action(status, body)
            assert action["ok"] is False and "登录态已失效" in action["error"], (
                status, body, action)


# ── 缺陷 3：秘塔顶层 JSON / 业务错误泛化词 ───────────────────

def _metaso_verify(status: int, body: str):
    resp = JsonResponse(status, body)
    with _patched_client(_metaso, resp):
        return _metaso.verify({"api_key": "mk_test"})


def test_metaso_generic_json_errors_are_error():
    for status in (401, 403):
        for body in (
            '"invalid request"',
            '["invalid request"]',
            '{"message":"invalid request"}',
            '{"error":"invalid","field":"api key"}',
            '{"message":"authentication service unavailable"}',
            '{"error":"token rate limit"}',
        ):
            result = _metaso_verify(status, body)
            assert result.status == "error", (status, body, result)
    # 200 业务错误码路径同样不因泛化 invalid 判凭据无效
    for body in (
        '{"errCode":4000,"errMsg":"invalid request"}',
        '{"errCode":4001,"errMsg":"invalid parameter"}',
    ):
        result = _metaso_verify(200, body)
        assert result.status == "error", (body, result)


def test_metaso_credential_evidence_still_invalid():
    for status in (401, 403):
        for body in (
            '"invalid api key"',
            '["invalid api key"]',
            '"\\u0069nvalid api key"',
            '{"message":"Unauthorized"}',
            '{"message":"invalid token"}',
        ):
            result = _metaso_verify(status, body)
            assert result.status == "invalid", (status, body, result)
    for body in (
        '{"errCode":2005,"errMsg":"API密钥无效"}',
        '{"errCode":4000,"errMsg":"invalid api key"}',
    ):
        result = _metaso_verify(200, body)
        assert result.status == "invalid", (body, result)


# ── 同类 sweep：b1e7346 其他 JSON 证据辅助函数不误伤泛化词 ────

def test_sweep_other_json_evidence_helpers_ignore_generic_words():
    generic_payloads = [
        json.loads(body) for body in GENERIC_BODIES if not body.startswith("[")
    ]
    for payload in generic_payloads:
        assert _baidu._probe_auth_failed_text(payload) is False, payload
        assert _baidu._oauth_auth_rejected(payload) is False, payload
        assert _baidu._bce_auth_failed(payload) is False, payload
        assert _coze._json_has_hint(payload, _coze._INVALID_KEY_HINTS) is False, payload
        assert _okx._body_auth_evidence(payload, None) == "", payload
        assert _openrouter._invalid_key_evidence(payload) is False, payload
        assert _wenxin._client_auth_evidence(payload) is False, payload
        assert _gateway._json_auth_rejected(payload) is False, payload
        assert _wandb._explicit_auth_error(payload) is False, payload
        assert _tikhub._strings_have_hint(
            _tikhub._payload_texts(payload, None), _tikhub._INVALID_KEY_HINTS
        ) is False, payload
        assert _ctyun._classify(401, json.dumps(payload), "AKx", "sk")[0] == "error", payload
        assert _dingtalk._any_invalid_credentials(
            _dingtalk._collect_strings(payload)) is False, payload
        assert llm_protocols._credential_invalid_evidence(
            payload, json.dumps(payload)) is False, payload

    # 非 JSON 字符串也不靠泛化词判 invalid
    for text in ("invalid request", "token rate limit",
                 "authentication service unavailable", "session cache miss"):
        assert llm_protocols._credential_invalid_evidence(None, text) is False, text
        assert _openrouter._invalid_key_evidence(None) is False
        assert _metaso._json_auth_failure(None, text) is False, text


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
