"""百度 AI 开放平台插件：千帆 v2（bce-v3）认证、验证与模型列表（不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "api" / "baidu_ai" / "plugin.py"
_spec = importlib.util.spec_from_file_location("baidu_ai_bce_v3_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

TOKEN = "bce-v3/ALTAK-testaccess/secretvalue1234"

MODELS = {
    "object": "list",
    "data": [
        {"id": "deepseek-v3.2", "object": "model", "owned_by": "DeepSeek",
         "type": "chat", "status": "active", "context_length": 131072},
        {"id": "bge-large-en", "object": "model", "owned_by": "BAAI",
         "type": "embeddings", "status": "active", "context_length": 512},
    ],
}


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        if payload is None:
            self.text = ""
        elif isinstance(payload, str):
            self.text = payload
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeClient:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None):
        self.calls.append((url, headers or {}))
        if self.exc is not None:
            raise self.exc
        return self.response


def _patch_client(response=None, exc=None):
    fake = FakeClient(response, exc)
    old = plugin.make_client
    plugin.make_client = lambda **kwargs: fake

    def restore():
        plugin.make_client = old
    return fake, restore


def _bce_data(**extra):
    data = {"auth_mode": "bce_v3", "bce_v3_token": TOKEN}
    data.update(extra)
    return data


def test_manifest_bce_v3_fields():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["version"] == "1.2.0"
    auth = next(f for f in manifest["fields"] if f["key"] == "auth_mode")
    assert {"value": "bce_v3"} in [{"value": o["value"]} for o in auth["options"]]
    token = next(f for f in manifest["fields"] if f["key"] == "bce_v3_token")
    assert token["type"] == "password"
    assert token["sensitive"] is True
    assert token["required"] is True
    assert token["show_if"] == {"auth_mode": "bce_v3"}
    assert token["placeholder"] == "bce-v3/ALTAK-..."
    base = next(f for f in manifest["fields"] if f["key"] == "base_url")
    presets = {p["value"] for p in base["presets"]}
    assert "https://qianfan.baidubce.com" in presets
    assert "https://aip.baidubce.com" in presets


def test_mode_and_mode_aware_base():
    assert plugin._mode({"auth_mode": "bce_v3"}) == "bce_v3"
    # 千帆 v2 默认走千帆地址（含表单残留的旧平台默认值）
    assert plugin._base({"auth_mode": "bce_v3"}) == "https://qianfan.baidubce.com"
    assert plugin._base({"auth_mode": "bce_v3", "base_url": ""}) == "https://qianfan.baidubce.com"
    assert plugin._base({
        "auth_mode": "bce_v3", "base_url": "https://aip.baidubce.com",
    }) == "https://qianfan.baidubce.com"
    assert plugin._base({
        "auth_mode": "bce_v3", "base_url": "https://proxy.example.com",
    }) == "https://proxy.example.com"
    # 老模式不受影响
    assert plugin._base({}) == "https://aip.baidubce.com"
    assert plugin._base({"auth_mode": "access_token"}) == "https://aip.baidubce.com"
    assert plugin._base({"base_url": "https://custom.example.com/"}) == "https://custom.example.com"


def test_validate_bce_v3_branch():
    assert plugin.validate({"auth_mode": "bce_v3"}) == [
        "密钥种类为千帆 v2 API Key 时必须填写 bce-v3 API Key"]
    assert plugin.validate({"auth_mode": "bce_v3", "bce_v3_token": TOKEN}) == []
    assert plugin.validate({
        "auth_mode": "bce_v3", "bce_v3_token": TOKEN,
        "base_url": "ftp://x",
    }) == ["Base URL 必须是 http(s) 地址"]
    # 老模式校验不变
    assert plugin.validate({"api_key": "ak", "secret_key": "sk"}) == []
    assert plugin.validate({"auth_mode": "bogus"}) == [
        "密钥种类只能是 API Key + Secret Key、access_token 或千帆 v2 API Key（bce-v3）"]


def test_verify_valid_without_model_count():
    fake, restore = _patch_client(FakeResponse(MODELS, 200))
    try:
        result = plugin.verify(_bce_data())
    finally:
        restore()
    assert result.status == "valid"
    assert result.account_info == {"auth_mode": "bce_v3"}
    assert "模型" not in json.dumps(result.account_info, ensure_ascii=False)
    url, headers = fake.calls[0]
    assert url == "https://qianfan.baidubce.com/v2/models"
    assert headers["Authorization"] == "Bearer " + TOKEN
    assert TOKEN not in result.message


def test_verify_200_unparseable_is_error():
    _, restore = _patch_client(FakeResponse({"object": "list"}, 200))
    try:
        result = plugin.verify(_bce_data())
    finally:
        restore()
    assert result.status == "error"
    assert "无法解析" in result.message


def test_verify_401_is_invalid():
    payload = {"code": "InvalidApiKey", "message": "Invalid API key."}
    _, restore = _patch_client(FakeResponse(payload, 401))
    try:
        result = plugin.verify(_bce_data())
    finally:
        restore()
    assert result.status == "invalid"
    assert TOKEN not in result.message


def test_verify_403_access_denied_is_error():
    # 千帆 /v2/models 对无效/缺失 Bearer 也返回 403 AccessDenied，
    # 因此该响应不能证明 Key 已通过认证，只能判 error。
    payload = {"code": "AccessDenied", "message": "Access denied."}
    _, restore = _patch_client(FakeResponse(payload, 403))
    try:
        result = plugin.verify(_bce_data())
    finally:
        restore()
    assert result.status == "error"
    assert "403" in result.message
    assert "无法确认" in result.message
    assert "已通过认证" not in result.message
    assert result.account_info is None


def test_verify_403_html_and_empty_body_are_error():
    for response in (
        FakeResponse("<html><body>403 Forbidden</body></html>", 403),
        FakeResponse(None, 403),
        FakeResponse("", 403),
    ):
        _, restore = _patch_client(response)
        try:
            result = plugin.verify(_bce_data())
        finally:
            restore()
        assert result.status == "error", (response.text, result.status)
        assert "403" in result.message
        assert result.account_info is None
        assert TOKEN not in result.message


def test_verify_403_auth_failure_is_invalid():
    payload = {"code": "InvalidCredential", "message": "invalid api key"}
    _, restore = _patch_client(FakeResponse(payload, 403))
    try:
        result = plugin.verify(_bce_data())
    finally:
        restore()
    assert result.status == "invalid"


def test_verify_403_with_api_key_word_but_permission_is_error():
    # 文案里出现 "api key"/"credential"/"signature" 但语义是权限范围受限：
    # 只按精确鉴权短语判 invalid，权限类 403 既不能判 invalid，也不能判 valid。
    for payload in (
        {"code": "AccessDenied", "message": "API key is not allowed to access this resource"},
        {"code": "AccessDenied", "message": "The credential has no permission on this scope"},
        {"code": "AccessDenied", "message": "signature scope permission denied"},
        {"code": "AccessDenied", "message": "Invalid token scope"},
    ):
        _, restore = _patch_client(FakeResponse(payload, 403))
        try:
            result = plugin.verify(_bce_data())
        finally:
            restore()
        assert result.status == "error", (payload, result.status)
        assert result.status != "valid"
        assert "403" in result.message
        assert result.account_info is None


def test_verify_403_explicit_auth_phrases_are_invalid():
    for payload in (
        {"code": "InvalidAccessKey", "message": "invalid access key"},
        {"code": "SignatureError", "message": "signature mismatch"},
        {"code": "AuthFailed", "message": "authentication failed"},
    ):
        _, restore = _patch_client(FakeResponse(payload, 403))
        try:
            result = plugin.verify(_bce_data())
        finally:
            restore()
        assert result.status == "invalid", (payload, result.status)


def test_verify_403_invalid_access_key_id_real_response_is_invalid():
    """百度千帆真实的 403 鉴权失败：InvalidAccessKeyId + 不在记录中的说明。"""
    payload = {
        "code": "InvalidAccessKeyId",
        "message": "The Access Key ID you provided does not exist in our records.",
    }
    _, restore = _patch_client(FakeResponse(payload, 403))
    try:
        result = plugin.verify(_bce_data())
    finally:
        restore()
    assert result.status == "invalid"
    assert "403" in result.message
    assert "InvalidAccessKeyId" in result.message
    assert TOKEN not in result.message


def test_verify_429_5xx_and_network_are_error():
    for response, exc in (
        (FakeResponse({"code": "OverRateLimit", "message": "Over rate limit."}, 429), None),
        (FakeResponse({"code": "InternalError", "message": "internal"}, 500), None),
        (None, plugin.httpx.ConnectError("boom")),
        (None, plugin.httpx.ReadTimeout("slow")),
    ):
        _, restore = _patch_client(response, exc)
        try:
            result = plugin.verify(_bce_data())
        finally:
            restore()
        assert result.status == "error", (response, exc, result.status)
        assert TOKEN not in result.message


def test_verify_missing_token_is_invalid_without_request():
    fake, restore = _patch_client(FakeResponse(MODELS, 200))
    try:
        result = plugin.verify({"auth_mode": "bce_v3"})
    finally:
        restore()
    assert result.status == "invalid"
    assert fake.calls == []


def test_actions_bce_v3_only_models():
    items = plugin.actions(_bce_data())
    assert [a["id"] for a in items] == ["list_models"]
    assert items[0]["kind"] == "list"
    assert [c["key"] for c in items[0]["columns"]] == [
        "id", "owned_by", "type", "status", "context_length"]
    assert plugin.actions({"auth_mode": "bce_v3"}) == []
    # 老模式的 actions 保持不变
    aksk = [a["id"] for a in plugin.actions({"api_key": "ak", "secret_key": "sk"})]
    assert aksk == ["probe_permissions", "list_face_groups", "list_face_users",
                    "refresh_access_token"]
    token = [a["id"] for a in plugin.actions(
        {"auth_mode": "access_token", "access_token": "24.t"})]
    assert token == ["probe_permissions", "list_face_groups", "list_face_users"]


def test_capabilities_bce_v3_only_models():
    assert plugin.capabilities(_bce_data()) == {"available": ["list_models"], "note": ""}
    assert plugin.capabilities({"auth_mode": "bce_v3"})["available"] == []


def test_run_action_list_models_rows():
    fake, restore = _patch_client(FakeResponse(MODELS, 200))
    try:
        result = plugin.run_action("list_models", {}, _bce_data())
    finally:
        restore()
    assert result["ok"] is True
    assert result["total"] == 2
    assert result["columns"] is plugin._MODEL_COLUMNS
    assert result["rows"][0] == {
        "id": "deepseek-v3.2", "owned_by": "DeepSeek", "type": "chat",
        "status": "active", "context_length": 131072,
    }
    assert result["rows"][1]["id"] == "bge-large-en"
    url, headers = fake.calls[0]
    assert url.endswith("/v2/models")
    assert headers["Authorization"] == "Bearer " + TOKEN
    assert TOKEN not in json.dumps(result, ensure_ascii=False)


def test_run_action_explicit_base_used():
    fake, restore = _patch_client(FakeResponse(MODELS, 200))
    try:
        plugin.run_action("list_models", {},
                          _bce_data(base_url="https://proxy.example.com/base/"))
    finally:
        restore()
    assert fake.calls[0][0] == "https://proxy.example.com/base/v2/models"


def test_run_action_error_branches():
    cases = [
        (FakeResponse({"code": "AccessDenied", "message": "Access denied."}, 403), "无权访问"),
        (FakeResponse({"code": "OverRateLimit", "message": "Over rate limit."}, 429), "429"),
        (FakeResponse({"object": "list"}, 200), "无法解析"),
        (None, "网络请求失败"),
    ]
    for response, needle in cases:
        exc = plugin.httpx.ConnectError("boom") if response is None else None
        _, restore = _patch_client(response, exc)
        try:
            result = plugin.run_action("list_models", {}, _bce_data())
        finally:
            restore()
        assert result["ok"] is False
        assert needle in result["error"], (needle, result["error"])
        assert TOKEN not in result["error"]


def test_run_action_unknown_and_missing_token():
    result = plugin.run_action("list_face_groups", {}, _bce_data())
    assert result["ok"] is False and "不支持" in result["error"]

    fake, restore = _patch_client(FakeResponse(MODELS, 200))
    try:
        result = plugin.run_action("list_models", {}, {"auth_mode": "bce_v3"})
    finally:
        restore()
    assert result["ok"] is False
    assert "bce-v3" in result["error"] or "API Key" in result["error"]
    assert fake.calls == []


def test_display_summary_mentions_bce_v3():
    summary = plugin.get_display_summary(_bce_data())
    assert "千帆 v2" in summary
    assert "https://qianfan.baidubce.com" in summary
    assert TOKEN not in summary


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
