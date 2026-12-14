"""Round 48：GoDaddy api_key 纳入敏感字段，verify 错误正文不回显完整凭据（离线）。

背景：GoDaddy 的 ``Authorization`` 是 ``sso-key <api_key>:<api_secret>``，key 属于
凭据材料。此前 manifest 只把 ``api_secret`` 标为 ``sensitive``，框架的
``redact.secrets_of`` 不会把 ``api_key`` 列入净化集合，于是 403 / 未知状态的
``body_snippet`` 若回显 Authorization，完整 api_key 会穿过 message 落日志 / 落库。
插件 action 出口 ``_secrets()`` 早已把 key + secret 都当秘密，两处口径不一致。

修法：manifest 的 ``api_key`` 标 ``sensitive: true``（框架净化覆盖它），并让
verify 出口自身也走 ``_redact``（与 action 出口一致，直连调用也安全）。

运行：.venv/bin/python tests/test_round48_godaddy_verify_redaction.py
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import redact  # noqa: E402

GD = None


def _load():
    global GD
    spec = importlib.util.spec_from_file_location(
        "r48_godaddy", ROOT / "plugins" / "dns" / "godaddy" / "plugin.py"
    )
    GD = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(GD)
    return GD


API_KEY = "MY-SECRET-API-KEY-123456"
API_SECRET = "secret-value"
DATA = {"api_key": API_KEY, "api_secret": API_SECRET}
BODY = (f'{{"message":"Forbidden for sso-key {API_KEY}:{API_SECRET}"}}')


class FakeResponse:
    def __init__(self, status=403, text=BODY):
        self.status_code = status
        self.text = text

    def json(self):
        raise ValueError("not json")


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return self.response


def _verify(status=403, text=BODY):
    module = _load()
    client = FakeClient(FakeResponse(status=status, text=text))
    original = module.make_client
    module.make_client = lambda *a, **k: client
    try:
        return module.verify(dict(DATA))
    finally:
        module.make_client = original


# ── manifest：api_key 必须声明 sensitive ────────────────

def test_manifest_marks_api_key_sensitive():
    manifest = json.loads(
        (ROOT / "plugins" / "dns" / "godaddy" / "manifest.json").read_text(encoding="utf-8")
    )
    fields = {f["key"]: f for f in manifest["fields"]}
    assert fields["api_key"].get("sensitive") is True, fields["api_key"]
    assert fields["api_secret"].get("sensitive") is True, fields["api_secret"]


def test_secrets_of_collects_both_key_and_secret():
    manifest = json.loads(
        (ROOT / "plugins" / "dns" / "godaddy" / "manifest.json").read_text(encoding="utf-8")
    )
    secrets = redact.secrets_of(manifest["fields"], DATA, credential_type="dns_godaddy")
    assert API_KEY in secrets, secrets
    assert API_SECRET in secrets, secrets


# ── verify 出口：403 / 未知状态正文不回显凭据 ─────────────

def test_verify_403_message_redacts_key_and_secret():
    result = _verify(status=403)
    assert result.status == "error", result
    assert API_KEY not in result.message, result.message
    assert API_SECRET not in result.message, result.message
    assert "***" in result.message, result.message
    # 非秘密部分仍可读，便于排障
    assert "Forbidden" in result.message, result.message


def test_verify_unknown_status_message_redacts_key_and_secret():
    result = _verify(status=418)
    assert result.status == "error", result
    assert API_KEY not in result.message, result.message
    assert API_SECRET not in result.message, result.message
    assert "***" in result.message, result.message


def test_verify_benign_body_not_over_redacted():
    result = _verify(status=403, text='{"message":"Forbidden"}')
    assert result.status == "error", result
    assert "Forbidden" in result.message, result.message
    assert "***" not in result.message, result.message


def test_plugin_secrets_tuple_includes_both():
    module = _load()
    secrets = module._secrets(DATA)
    assert API_KEY in secrets, secrets
    assert API_SECRET in secrets, secrets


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
