"""百度 AI 开放平台插件：清单、认证分流、操作与权限探测（不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "api" / "baidu_ai" / "plugin.py"
_spec = importlib.util.spec_from_file_location("baidu_ai_plugin_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

TOKEN = "24.test-token"

FACE_GROUP = plugin._FACE_GROUP_PATH
FACE_USERS = plugin._FACE_USERS_PATH


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = "" if payload is None else json.dumps(payload, ensure_ascii=False)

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

    def post(self, url, headers=None, data=None):
        self.calls.append((url, headers or {}, data or {}))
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


def _patched(**values):
    """临时替换插件模块属性，返回 restore 函数。"""
    old = {name: getattr(plugin, name) for name in values}
    for name, value in values.items():
        setattr(plugin, name, value)

    def restore():
        for name, value in old.items():
            setattr(plugin, name, value)
    return restore


def _call_map(mapping):
    def fake(base, token, path, body):
        value = mapping.get(path)
        if isinstance(value, tuple):
            return value
        if value is None:
            return {"error_code": 6, "error_msg": "No permission to access data"}, 200, None
        return value, 200, None
    return fake


def test_manifest_identity_and_fields():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["name"] == "百度 AI 开放平台"
    assert manifest["credential_type"] == "api_baidu_ai"
    assert manifest["version"] == "1.2.3"
    auth = next(f for f in manifest["fields"] if f["key"] == "auth_mode")
    assert auth["default"] == "ak_sk"
    assert [o["value"] for o in auth["options"]] == ["ak_sk", "access_token", "bce_v3"]
    sensitive = {f["key"] for f in manifest["fields"] if f.get("sensitive")}
    assert sensitive == {"api_key", "secret_key", "access_token", "bce_v3_token"}
    shown = {f["key"]: f.get("show_if") for f in manifest["fields"]}
    assert shown["api_key"] == {"auth_mode": "ak_sk"}
    assert shown["access_token"] == {"auth_mode": "access_token"}
    assert shown["bce_v3_token"] == {"auth_mode": "bce_v3"}
    # 直填 token 模式不暴露任何探针配置字段
    assert "probe_path" not in shown and "probe_body" not in shown
    # 旧文心 V1 接口已下线，权限枚举不再探测它
    assert all(target[0] != "wenxin" for target in plugin._PROBE_TARGETS)


def test_mode_defaults_to_ak_sk():
    assert plugin._mode({}) == "ak_sk"
    assert plugin._mode({"auth_mode": "bogus"}) == "ak_sk"
    assert plugin._mode({"auth_mode": "access_token"}) == "access_token"


def test_validate_branches():
    assert plugin.validate({}) == ["API Key 不能为空", "Secret Key 不能为空"]
    assert plugin.validate({"auth_mode": "access_token"}) == [
        "密钥种类为 access_token 时必须填写 access_token"]
    assert plugin.validate({"auth_mode": "access_token", "access_token": TOKEN}) == []
    # 旧的探针字段不再要求填写；插件校验忽略它们（数据升级会清理）
    assert plugin.validate({
        "auth_mode": "access_token", "access_token": TOKEN,
        "probe_path": "https://old.example/x", "probe_body": "not-json",
    }) == []
    assert plugin.validate({"api_key": "ak", "secret_key": "sk", "base_url": "ftp://x"}) == [
        "Base URL 必须是 http(s) 地址"]


def test_classify_codes():
    expected = {
        0: plugin._PROBE_OK,
        6: plugin._PROBE_DENIED,
        14: plugin._PROBE_DENIED,
        110: plugin._PROBE_BAD_CRED,
        111: plugin._PROBE_BAD_CRED,
        4: plugin._PROBE_QUOTA,
        17: plugin._PROBE_QUOTA,
        18: plugin._PROBE_QUOTA,
        19: plugin._PROBE_QUOTA,
        216: plugin._PROBE_BUSINESS,
    }
    for code, state in expected.items():
        assert plugin._classify({"error_code": code}, 200) == state
    assert plugin._classify(None, 200) == plugin._PROBE_UNKNOWN


def test_classify_rejects_bool_and_non_2xx_zero():
    """布尔 error_code 与非 2xx 的 error_code:0 都不得判 OK。"""
    # False == 0：布尔不是合法业务码
    assert plugin._classify({"error_code": False}, 200) != plugin._PROBE_OK
    assert plugin._classify({"error_code": True}, 200) != plugin._PROBE_OK
    # 非 2xx + error_code 0：WAF/网关伪成功形状，不能证明探针通过
    for status in (403, 500):
        assert plugin._classify({"error_code": 0}, status) != plugin._PROBE_OK
    # 正常 200 语义不变
    assert plugin._classify({"error_code": 0}, 200) == plugin._PROBE_OK
    assert plugin._classify({"error_code": 17}, 200) == plugin._PROBE_QUOTA


def test_verify_ak_sk_exchange_only():
    restore = _patched(_get_access_token=lambda base, ak, sk: ("tok", "", False, 2592000))
    try:
        result = plugin.verify({"api_key": "ak", "secret_key": "sk"})
        assert result.status == "valid"
        assert result.account_info == {"auth_mode": "ak_sk",
                                       "access_token_expires_in": 2592000}

        plugin._get_access_token = lambda base, ak, sk: (None, "API Key 不正确或已被禁用", True, 0)
        assert plugin.verify({"api_key": "bad", "secret_key": "sk"}).status == "invalid"

        plugin._get_access_token = lambda base, ak, sk: (None, "请求超时（6 秒）", False, 0)
        assert plugin.verify({"api_key": "ak", "secret_key": "sk"}).status == "error"
    finally:
        restore()


def test_verify_token_mode_states():
    data = {"auth_mode": "access_token", "access_token": TOKEN}

    cases = [
        ("ok", ({"error_code": 0, "error_msg": "SUCCESS"}, 200, None), "valid"),
        ("denied", ({"error_code": 6, "error_msg": "No permission"}, 200, None), "valid"),
        ("quota", ({"error_code": 17, "error_msg": "limit"}, 200, None), "valid"),
        ("business", ({"error_code": 216201, "error_msg": "bad image"}, 200, None), "valid"),
        ("bad", ({"error_code": 110, "error_msg": "invalid token"}, 200, None), "invalid"),
        ("network", (None, 0, "网络请求失败（ConnectError）"), "error"),
        ("unknown", (None, 500, None), "error"),
        ("empty200", ({}, 200, None), "error"),
        ("portal200", ({"foo": "bar"}, 200, None), "error"),
    ]
    for name, response, expected in cases:
        restore = _patched(_call_api=lambda base, token, path, body, _r=response: _r)
        try:
            result = plugin.verify(dict(data))
            assert result.status == expected, (name, result.status, result.message)
            assert TOKEN not in result.message
        finally:
            restore()


def test_actions_by_mode():
    aksk = [a["id"] for a in plugin.actions({"api_key": "ak", "secret_key": "sk"})]
    token = [a["id"] for a in plugin.actions(
        {"auth_mode": "access_token", "access_token": TOKEN})]
    assert aksk == ["probe_permissions", "list_face_groups", "list_face_users",
                    "refresh_access_token"]
    assert token == ["probe_permissions", "list_face_groups", "list_face_users"]
    assert plugin.actions({}) == []


def test_probe_permissions_rows_align_columns():
    data = {"auth_mode": "access_token", "access_token": TOKEN}
    restore = _patched(
        _token_for=lambda d: (TOKEN, "", False, 0),
        _call_api=_call_map({FACE_GROUP: {"error_code": 0, "error_msg": "SUCCESS"}}),
    )
    try:
        result = plugin.run_action("probe_permissions", {}, data)
    finally:
        restore()
    assert result["ok"] is True
    keys = {c["key"] for c in plugin._PROBE_COLUMNS}
    assert all(set(row) == keys for row in result["rows"])
    states = {row["service"]: row["status"] for row in result["rows"]}
    assert states["百度人脸"] == "可用"
    assert states["文字识别 OCR"] == "无权限"


def test_face_actions_parse_nested_result():
    data = {"auth_mode": "access_token", "access_token": TOKEN}
    fake = _call_map({
        FACE_GROUP: {"error_code": 0, "result": {"group_id_list": ["g1", "g2"]}},
        FACE_USERS: {"error_code": 0, "result": {"user_id_list": ["u1"]}},
    })
    restore = _patched(_token_for=lambda d: (TOKEN, "", False, 0), _call_api=fake)
    try:
        groups = plugin.run_action("list_face_groups", {"start": 0, "length": 10}, data)
        users = plugin.run_action("list_face_users", {"group_id": "g1"}, data)
    finally:
        restore()
    assert groups == {
        "ok": True,
        "rows": [{"group_id": "g1"}, {"group_id": "g2"}],
        "columns": plugin._GROUP_COLUMNS,
        "total": 2,
        "empty_text": "该应用下没有人脸库分组",
    }
    assert users["rows"] == [{"user_id": "u1", "group_id": "g1"}]
    assert users["ok"] is True


def test_refresh_access_token_writes_updated_data_without_echo():
    data = {"api_key": "ak", "secret_key": "sk"}
    restore = _patched(_get_access_token=lambda base, ak, sk: ("new-secret-token", "", False, 2592000))
    try:
        result = plugin.run_action("refresh_access_token", {}, data)
    finally:
        restore()
    assert result["ok"] is True
    assert result["updated_data"] == {"access_token": "new-secret-token"}
    assert "new-secret-token" not in result["output"]
    assert plugin.run_action("refresh_access_token", {},
                             {"auth_mode": "access_token", "access_token": TOKEN})["ok"] is False


def test_capabilities_fail_open_and_hide():
    data = {"api_key": "ak", "secret_key": "sk"}

    restore = _patched(
        _token_for=lambda d: (TOKEN, "", False, 0),
        _call_api=_call_map({FACE_GROUP: {"error_code": 0}}),
    )
    try:
        cap = plugin.capabilities(data)
    finally:
        restore()
    assert cap["available"] == ["probe_permissions", "refresh_access_token",
                                "list_face_groups", "list_face_users"]
    assert cap["note"] == ""

    restore = _patched(
        _token_for=lambda d: (TOKEN, "", False, 0),
        _call_api=_call_map({FACE_GROUP: {"error_code": 6, "error_msg": "no permission"}}),
    )
    try:
        cap = plugin.capabilities(data)
    finally:
        restore()
    assert cap["available"] == ["probe_permissions", "refresh_access_token"]
    assert "人脸" in cap["note"]

    restore = _patched(
        _token_for=lambda d: (TOKEN, "", False, 0),
        _call_api=_call_map({FACE_GROUP: (None, 0, "网络请求失败（ConnectError）")}),
    )
    try:
        assert plugin.capabilities(data)["available"] is None
    finally:
        restore()

    restore = _patched(
        _token_for=lambda d: (TOKEN, "", False, 0),
        _call_api=_call_map({FACE_GROUP: {"error_code": 110}}),
    )
    try:
        assert plugin.capabilities(data)["available"] == []
    finally:
        restore()


def test_capabilities_token_invalid_returns_empty():
    data = {"auth_mode": "access_token", "access_token": TOKEN}
    restore = _patched(_token_for=lambda d: (None, "access_token 被拒绝", True, 0))
    try:
        assert plugin._has_credentials(data)
        cap = plugin.capabilities(data)
    finally:
        restore()
    assert cap["available"] == []


def test_old_credential_without_auth_mode_still_validates():
    assert plugin.validate({"api_key": "ak", "secret_key": "sk"}) == []
    assert "refresh_access_token" in [a["id"] for a in plugin.actions(
        {"api_key": "ak", "secret_key": "sk"})]


def test_get_access_token_requires_2xx_and_token():
    """换 token 成功必须同时满足 2xx + 非空 access_token。"""
    fake, restore = _patch_client(
        FakeResponse({"access_token": "TOK", "expires_in": 2592000}, 200))
    try:
        result = plugin._get_access_token("https://x.example", "ak", "sk")
    finally:
        restore()
    assert result == ("TOK", "", False, 2592000)
    url, _headers, data = fake.calls[0]
    assert url == "https://x.example/oauth/2.0/token"
    assert data["grant_type"] == "client_credentials"

    # 非 2xx 即使响应体带 access_token，也绝不返回 token / 判 valid
    for status in (403, 500):
        _, restore = _patch_client(FakeResponse({"access_token": "TOK"}, status))
        try:
            token, _err, rejected, _ttl = plugin._get_access_token(
                "https://x.example", "ak", "sk")
        finally:
            restore()
        assert token is None, status
        assert rejected is False, status

    # 2xx 但没有 token → error，不是 valid
    for payload in ({}, {"foo": "bar"}, {"access_token": ""}, {"access_token": 123}):
        _, restore = _patch_client(FakeResponse(payload, 200))
        try:
            token, err, rejected, _ttl = plugin._get_access_token(
                "https://x.example", "ak", "sk")
        finally:
            restore()
        assert token is None, payload
        assert rejected is False, payload
        assert "access_token" in err, (payload, err)


def test_get_access_token_5xx_is_error_not_invalid():
    """5xx 是服务端故障：即使错误体写着 invalid_client，也不能判凭据无效。"""
    for payload in (
        {"error": "internal_server_error"},
        {"error": "invalid_client", "error_description": "unknown client id"},
        {"access_token": "TOK"},
        {},
    ):
        _, restore = _patch_client(FakeResponse(payload, 500))
        try:
            token, err, rejected, _ttl = plugin._get_access_token(
                "https://x.example", "ak", "sk")
        finally:
            restore()
        assert token is None, payload
        assert rejected is False, payload
        assert "服务端" in err, (payload, err)
        assert "TOK" not in err


def test_get_access_token_4xx_needs_explicit_auth_evidence():
    cases = [
        ({"error": "invalid_client"}, 403, True),
        ({"error": "invalid_iam_token"}, 401, True),
        ({"error": "invalid_grant", "error_description": "token expired"}, 400, True),
        ({"error": "invalid_request"}, 400, False),
        ({"error": "rate_limit_exceeded"}, 429, False),
        ({"access_token": "TOK"}, 403, False),
        ({}, 404, False),
    ]
    for payload, status, expected_rejected in cases:
        _, restore = _patch_client(FakeResponse(payload, status))
        try:
            token, err, rejected, _ttl = plugin._get_access_token(
                "https://x.example", "ak", "sk")
        finally:
            restore()
        assert token is None, (payload, status)
        assert rejected is expected_rejected, (payload, status, rejected)
        assert "TOK" not in err


def test_verify_ak_sk_http_status_gates():
    # 500 + access_token：error，不得假绿
    _, restore = _patch_client(FakeResponse({"access_token": "TOK"}, 500))
    try:
        result = plugin.verify({"api_key": "ak", "secret_key": "sk"})
    finally:
        restore()
    assert result.status == "error"

    # 500 + internal_server_error：error，不得假红（invalid）
    _, restore = _patch_client(FakeResponse({"error": "internal_server_error"}, 500))
    try:
        result = plugin.verify({"api_key": "ak", "secret_key": "sk"})
    finally:
        restore()
    assert result.status == "error"

    # 403 + 明确 invalid_client：invalid
    _, restore = _patch_client(FakeResponse({"error": "invalid_client"}, 403))
    try:
        result = plugin.verify({"api_key": "ak", "secret_key": "sk"})
    finally:
        restore()
    assert result.status == "invalid"

    # 200 + access_token：valid
    _, restore = _patch_client(FakeResponse({"access_token": "TOK"}, 200))
    try:
        result = plugin.verify({"api_key": "ak", "secret_key": "sk"})
    finally:
        restore()
    assert result.status == "valid"


def test_classify_http_status_first():
    # 正常 200 语义保留
    assert plugin._classify({"error_code": 0}, 200) == plugin._PROBE_OK
    assert plugin._classify({"error_code": 0}, 201) == plugin._PROBE_OK
    assert plugin._classify({"error_code": 6}, 200) == plugin._PROBE_DENIED
    assert plugin._classify({"error_code": 14}, 200) == plugin._PROBE_DENIED
    assert plugin._classify({"error_code": 17}, 200) == plugin._PROBE_QUOTA
    assert plugin._classify({"error_code": 216}, 200) == plugin._PROBE_BUSINESS
    assert plugin._classify({"error_code": 110}, 200) == plugin._PROBE_BAD_CRED

    # 布尔 error_code 不是合法业务码
    assert plugin._classify({"error_code": False}, 200) == plugin._PROBE_UNKNOWN
    assert plugin._classify({"error_code": True}, 200) == plugin._PROBE_UNKNOWN

    # 非 2xx + error_code 0 不得判 OK / DENIED
    for status in (401, 403, 429):
        assert plugin._classify({"error_code": 0}, status) == plugin._PROBE_UNKNOWN
    # 5xx 一律服务端错误（先于业务码/错误体）
    assert plugin._classify({"error_code": 0}, 500) == plugin._PROBE_SERVER
    assert plugin._classify({"error": "internal_server_error"}, 502) == plugin._PROBE_SERVER

    # 非 2xx 的无权限/限额业务码不得映射为 DENIED/QUOTA（否则会被当成 valid）
    assert plugin._classify({"error_code": 6}, 403) == plugin._PROBE_UNKNOWN
    assert plugin._classify({"error_code": 14}, 403) == plugin._PROBE_UNKNOWN
    assert plugin._classify({"error_code": 17}, 403) == plugin._PROBE_UNKNOWN

    # 非 2xx + 明确 token 失效证据 → invalid
    assert plugin._classify({"error_code": 110}, 403) == plugin._PROBE_BAD_CRED
    assert plugin._classify({"error_code": "111"}, 401) == plugin._PROBE_BAD_CRED
    assert plugin._classify({"error": "InvalidAccessKeyId"}, 403) == plugin._PROBE_BAD_CRED
    assert plugin._classify({"error": "InvalidCredential"}, 401) == plugin._PROBE_BAD_CRED

    # 权限/作用域类 403 不是鉴权失败证据，不能假红
    assert plugin._classify({"error": "AccessDenied"}, 403) == plugin._PROBE_UNKNOWN
    assert plugin._classify(
        {"error": "invalid token scope"}, 403) == plugin._PROBE_UNKNOWN


def test_verify_token_http_status_first():
    data = {"auth_mode": "access_token", "access_token": TOKEN}
    cases = [
        # 正常 200 语义
        (({"error_code": 0, "error_msg": "SUCCESS"}, 200, None), "valid"),
        (({"error_code": 6, "error_msg": "No permission"}, 200, None), "valid"),
        (({"error_code": 17, "error_msg": "limit"}, 200, None), "valid"),
        (({"error_code": 216201, "error_msg": "bad image"}, 200, None), "valid"),
        (({"error_code": 110, "error_msg": "invalid token"}, 200, None), "invalid"),
        # 非 2xx 永不 valid，即使 error_code 为 0
        (({"error_code": 0}, 403, None), "error"),
        (({"error_code": 0}, 500, None), "error"),
        (({"error": "internal_server_error"}, 500, None), "error"),
        # 布尔 error_code 不得判 valid
        (({"error_code": False}, 200, None), "error"),
        (({"error_code": True}, 200, None), "error"),
        # 非 2xx 只有明确鉴权失败证据才 invalid
        (({"error_code": 110}, 403, None), "invalid"),
        (({"error": "InvalidAccessKeyId"}, 403, None), "invalid"),
        (({"error": "InvalidCredential"}, 401, None), "invalid"),
        # 权限类 401/403 无法判定，按 error
        (({"error": "AccessDenied"}, 403, None), "error"),
        (({"error_code": 6}, 403, None), "error"),
        (({"error_code": 14}, 401, None), "error"),
        # 既有网络异常分支
        ((None, 0, "网络请求失败（ConnectError）"), "error"),
        ((None, 500, None), "error"),
        (({}, 200, None), "error"),
    ]
    for response, expected in cases:
        restore = _patched(_call_api=lambda base, token, path, body, _r=response: _r)
        try:
            result = plugin.verify(dict(data))
        finally:
            restore()
        assert result.status == expected, (response, result.status, result.message)
        assert TOKEN not in result.message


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
