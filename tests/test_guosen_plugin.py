"""国信证券插件：清单、签名算法与验证分支（不联网）。"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "exchange" / "guosen" / "plugin.py"


def _load_plugin():
    spec = importlib.util.spec_from_file_location("guosen_plugin", PLUGIN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


plugin = _load_plugin()

SKILL_DATA = {"kind": "skill_gateway", "api_key": "V2V-test-key", "soft_name": "tx_skills"}

VALID_PAYLOAD = {
    "result": {"code": 0, "msg": "请求成功"},
    "object": {"code": "600519", "name": "贵州茅台", "now": "1542.00"},
}


class FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, resp):
        self._resp = resp

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, *args, **kwargs):
        return self._resp


def _verify_with(payload, status_code):
    """把网关客户端替换成固定响应，调用 verify（不联网）。"""
    old = plugin._legacy_client
    plugin._legacy_client = lambda: _FakeClient(FakeResponse(payload, status_code))
    try:
        return plugin.verify(SKILL_DATA)
    finally:
        plugin._legacy_client = old


def test_manifest_identity():
    import json
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["name"] == "国信证券"
    assert manifest["credential_type"] == "exchange_guosen"
    kinds = next(f for f in manifest["fields"] if f["key"] == "kind")
    values = [o["value"] for o in kinds["options"]]
    assert values == ["skill_gateway", "openapi_aksk"]
    sensitive = {f["key"] for f in manifest["fields"] if f.get("sensitive")}
    assert sensitive == {"api_key", "access_key", "secret_key"}


def test_openapi_signature_matches_official_vector():
    signature = plugin.openapi_signature(
        "GET", "/index.html", "name=james&age=36", "user-key", "my-secret-key",
        "Tue, 19 Jan 2021 11:33:20 GMT",
        {"User-Agent": "curl/7.29.0", "x-custom-a": "test"},
    )
    assert signature == "8XV1GB7Tq23OJcoz6wjqTs4ZLxr9DiLoY4PxzScWGYg="


def test_openapi_signature_sorts_query():
    a = plugin.openapi_signature("GET", "/x", "b=2&a=1", "ak", "sk", "date")
    b = plugin.openapi_signature("GET", "/x", "a=1&b=2", "ak", "sk", "date")
    assert a == b


def test_validate_requires_kind_specific_fields():
    assert plugin.validate({"kind": "skill_gateway"}) == [
        "GS_API_KEY 不能为空", "接入渠道（softName）不能为空",
    ]
    assert plugin.validate({"kind": "openapi_aksk"}) == [
        "Access Key（AK）不能为空", "Secret Key（SK）不能为空",
    ]
    assert plugin.validate({
        "kind": "skill_gateway", "api_key": "V2V-x", "soft_name": "tx_skills",
    }) == []
    assert plugin.validate({
        "kind": "openapi_aksk", "access_key": "ak", "secret_key": "sk",
    }) == []


def test_openapi_without_verify_url_is_unconfirmed():
    result = plugin.verify({"kind": "openapi_aksk", "access_key": "ak", "secret_key": "sk"})
    assert result.status == "error"
    assert "验证接口 URL" in result.message


def test_result_of_accepts_object_and_list():
    assert plugin._result_of({"result": {"code": 0, "msg": "ok"}})["code"] == 0
    assert plugin._result_of({"result": [{"code": 197001}]})["code"] == 197001
    assert plugin._result_of({"result": []}) == {}


def test_verify_skill_2xx_code_zero_with_object_is_valid():
    result = _verify_with(VALID_PAYLOAD, 200)
    assert result.status == "valid"
    assert "有效" in result.message


def test_verify_skill_2xx_code_zero_without_object_is_error():
    """2xx + code==0 但缺 object/data：结构不合理，不能判 valid。"""
    result = _verify_with({"result": {"code": 0, "msg": "请求成功"}}, 200)
    assert result.status == "error"
    assert "缺少" in result.message


def test_verify_skill_http_401_with_code_zero_and_no_evidence_is_error():
    """HTTP 401 + 正文 code==0：不得判 valid；无凭据无效证据时归 error。"""
    result = _verify_with(VALID_PAYLOAD, 401)
    assert result.status == "error"
    assert "HTTP 401" in result.message


def test_verify_skill_http_401_with_invalid_evidence_is_invalid():
    """HTTP 401 + 正文明确写凭据无效：判 invalid。"""
    result = _verify_with(
        {"result": {"code": 0, "msg": "invalid api key"}}, 401
    )
    assert result.status == "invalid"


def test_verify_skill_http_403_with_code_zero_is_error():
    """HTTP 403 + 正文 code==0：不得判 valid；无明确证据时归 error（可能只是权限不足）。"""
    result = _verify_with(VALID_PAYLOAD, 403)
    assert result.status == "error"
    assert "HTTP 403" in result.message


def test_verify_skill_http_404_with_code_zero_is_error():
    result = _verify_with(VALID_PAYLOAD, 404)
    assert result.status == "error"
    assert "404" in result.message


def test_verify_skill_http_429_with_code_zero_is_error():
    result = _verify_with(VALID_PAYLOAD, 429)
    assert result.status == "error"
    assert "429" in result.message


def test_verify_skill_http_500_with_code_zero_is_error():
    result = _verify_with(VALID_PAYLOAD, 500)
    assert result.status == "error"
    assert "500" in result.message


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
