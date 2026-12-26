"""FOFA 插件单测：新增只读操作（账号信息 / 资产搜索）与 verify 回归。

全部用 FakeClient / FakeResponse，不联网。
"""
import base64
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "fofa_plugin_test", ROOT / "plugins" / "api" / "fofa" / "plugin.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

_NOT_JSON = object()
KEY = "0123456789abcdef0123456789abcdef"
EMAIL = "owner@example.com"


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self._payload = payload
        self.status_code = status
        if text is not None:
            self.text = text
        elif payload is _NOT_JSON:
            self.text = "upstream returned non-JSON body"
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is _NOT_JSON:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None, params=None):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        for fragment, resp in self.responses.items():
            if fragment in url:
                return resp
        return FakeResponse({"error": True, "errmsg": "not found"}, status=404)


def with_client(client, fn):
    original = plugin.make_client
    plugin.make_client = lambda: client
    try:
        return fn()
    finally:
        plugin.make_client = original


def _data(**extra):
    data = {"api_key": KEY}
    data.update(extra)
    return data


def _run(action_id, params, data=None, responses=None):
    responses = responses or {}
    client = FakeClient(responses)
    result = with_client(client, lambda: plugin.run_action(action_id, params, data or _data()))
    return result, client


# ── actions 声明 ────────────────────────────────────────

def test_actions_empty_without_key():
    assert plugin.actions({}) == []
    assert plugin.actions({"api_key": "   "}) == []


def test_actions_declares_account_and_search():
    items = plugin.actions(_data())
    ids = [item["id"] for item in items]
    assert ids == ["account_info", "search"]
    for item in items:
        assert item["kind"] == "list"
        assert item["columns"]
    search = items[1]
    fields = {field["key"]: field for field in search["fields"]}
    assert fields["query"]["required"] is True
    assert fields["page"]["default"] == "1"
    assert fields["size"]["default"] == "20"
    assert "消耗" in fields["size"]["hint"]
    assert [column["key"] for column in search["columns"]] == ["host", "ip", "port", "title"]


# ── 账号信息 ────────────────────────────────────────────

def test_account_info_rows_and_request():
    payload = {
        "error": False,
        "username": "tester",
        "email": "3****n",
        "vip_level": 22,
        "isvip": True,
        "fcoin": 0,
        "remain_api_query": 79504,
        "remain_api_data": 666983,
        "remain_free_point": 8000,
        "expiration": "2026-12-24",
    }
    result, client = _run("account_info", {}, responses={"info/my": FakeResponse(payload)})
    assert result["ok"] is True
    assert result["total"] == len(result["rows"])
    items = {row["item"]: row["value"] for row in result["rows"]}
    assert items["用户名"] == "tester"
    assert items["会员等级"] == "22"
    assert items["F 币"] == "0"
    assert items["剩余 API 查询次数"] == "79504"
    assert items["是否会员"] == "是"
    call = client.calls[0]
    assert call["url"] == plugin.INFO_URL
    assert call["params"] == {"key": KEY}


def test_account_info_sends_email_only_when_present():
    payload = {"error": False, "username": "tester"}
    _, client = _run("account_info", {}, data=_data(email=EMAIL),
                     responses={"info/my": FakeResponse(payload)})
    assert client.calls[0]["params"] == {"key": KEY, "email": EMAIL}


def test_account_info_business_error_is_sanitized():
    payload = {"error": True, "errmsg": f"invalid key {KEY} for {EMAIL}"}
    result, _ = _run("account_info", {}, data=_data(email=EMAIL),
                     responses={"info/my": FakeResponse(payload)})
    assert result["ok"] is False
    assert KEY not in result["error"]
    assert EMAIL not in result["error"]


def test_account_info_http_403_layered():
    result, _ = _run("account_info", {},
                     responses={"info/my": FakeResponse({"msg": "forbidden"}, status=403)})
    assert result["ok"] is False
    assert "鉴权" in result["error"] or "权限" in result["error"]


def test_account_info_non_json_is_error_without_secret():
    result, _ = _run("account_info", {},
                     responses={"info/my": FakeResponse(_NOT_JSON, status=200)})
    assert result["ok"] is False
    assert KEY not in result["error"]


# ── 资产搜索 ────────────────────────────────────────────

def test_search_builds_qbase64_and_maps_rows():
    payload = {
        "error": False,
        "size": 81982,
        "page": 1,
        "results": [["portales.itba.edu.ar:8880", "1.1.1.1", "8880", "403 Forbidden"]],
    }
    result, client = _run("search", {"query": 'ip="1.1.1.1"'},
                          responses={"search/all": FakeResponse(payload)})
    assert result["ok"] is True
    assert result["rows"] == [{
        "host": "portales.itba.edu.ar:8880",
        "ip": "1.1.1.1",
        "port": "8880",
        "title": "403 Forbidden",
    }]
    assert result["total"] == 81982
    assert result["has_more"] is True
    call = client.calls[0]
    assert call["url"] == plugin.SEARCH_URL
    assert base64.b64decode(call["params"]["qbase64"]).decode("utf-8") == 'ip="1.1.1.1"'
    assert call["params"]["page"] == 1
    assert call["params"]["size"] == 20
    assert call["params"]["fields"] == "host,ip,port,title"
    assert call["params"]["key"] == KEY


def test_search_clamps_size_and_normalizes_page():
    payload = {"error": False, "size": 1, "results": []}
    _, client = _run("search", {"query": "app=\"x\"", "page": "abc", "size": "9999"},
                     responses={"search/all": FakeResponse(payload)})
    assert client.calls[0]["params"]["page"] == 1
    assert client.calls[0]["params"]["size"] == 100


def test_search_short_row_is_padded():
    payload = {"error": False, "size": 1, "results": [["only-host"]]}
    result, _ = _run("search", {"query": "x"}, responses={"search/all": FakeResponse(payload)})
    assert result["rows"] == [{"host": "only-host", "ip": "", "port": "", "title": ""}]


def test_search_empty_query_does_not_network():
    def explode():
        raise AssertionError("不应发起请求")

    original = plugin.make_client
    plugin.make_client = explode
    try:
        result = plugin.run_action("search", {"query": "  "}, _data())
    finally:
        plugin.make_client = original
    assert result["ok"] is False
    assert "查询语句" in result["error"]


def test_search_business_error_is_sanitized():
    payload = {"error": True, "errmsg": f"语法错误 near {KEY}"}
    result, _ = _run("search", {"query": "bad syntax"},
                     responses={"search/all": FakeResponse(payload)})
    assert result["ok"] is False
    assert KEY not in result["error"]


def test_search_http_500_is_error():
    result, _ = _run("search", {"query": "x"},
                     responses={"search/all": FakeResponse({"err": "boom"}, status=500)})
    assert result["ok"] is False
    assert "500" in result["error"]


# ── 通用边界 ────────────────────────────────────────────

def test_unknown_action():
    def explode():
        raise AssertionError("不应发起请求")

    original = plugin.make_client
    plugin.make_client = explode
    try:
        result = plugin.run_action("nope", {}, _data())
    finally:
        plugin.make_client = original
    assert result == {"ok": False, "error": "未知操作"}


def test_missing_key_rejected():
    result = plugin.run_action("account_info", {}, {"api_key": "  "})
    assert result == {"ok": False, "error": "缺少 API Key"}


def test_exception_only_exposes_type_name():
    class BoomClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            raise RuntimeError(f"leak {KEY}")

    original = plugin.make_client
    plugin.make_client = lambda: BoomClient()
    try:
        result = plugin.run_action("account_info", {}, _data())
    finally:
        plugin.make_client = original
    assert result["ok"] is False
    assert "RuntimeError" in result["error"]
    assert KEY not in result["error"]


# ── verify 回归（保持原判定） ────────────────────────────

def test_verify_valid_still_works():
    client = FakeClient({"info/my": FakeResponse(
        {"error": False, "fcoin": 0, "vip_level": 22})})
    result = with_client(client, lambda: plugin.verify(_data()))
    assert result.status == "valid"
    assert result.account_info == {"fcoin": 0, "vip_level": 22}


def test_verify_invalid_still_works():
    client = FakeClient({"info/my": FakeResponse(
        {"error": True, "errmsg": "invalid"})})
    result = with_client(client, lambda: plugin.verify(_data()))
    assert result.status == "invalid"


def test_verify_quota_error_is_restricted_not_invalid():
    # 200 + error:true，但 errmsg 是额度/限流语义：Key 已被接受，只是暂时用不了。
    for errmsg in (
        "F点不足，无法查询",
        "账号余额不足",
        "积分不足",
        "配额已用完",
        "quota exceeded",
        "API limit reached",
        "请求过于频繁",
        "请求频率超限",
        "too many requests",
        "rate limit exceeded",
        "触发限流",
        # Round 20 用户侧实测到的 FOFA 中文额度/频率提示
        "调用超过限制",
        "API调用超过限制",
        "请求超限",
        "已达到使用上限",
    ):
        client = FakeClient({"info/my": FakeResponse(
            {"error": True, "errmsg": errmsg})})
        result = with_client(client, lambda: plugin.verify(_data()))
        assert result.status == "restricted", (errmsg, result.status)
        assert "额度/频率" in result.message, (errmsg, result.message)

    # 无效 / 封禁语义的错误仍然是 invalid
    for errmsg in (
        "invalid key",
        "参数错误，key 无效",
        "账号已被封禁",
        "account banned",
    ):
        client = FakeClient({"info/my": FakeResponse(
            {"error": True, "errmsg": errmsg})})
        result = with_client(client, lambda: plugin.verify(_data()))
        assert result.status == "invalid", (errmsg, result.status)


def test_verify_quota_error_does_not_leak_key():
    client = FakeClient({"info/my": FakeResponse(
        {"error": True, "errmsg": f"余额不足 {KEY}"})})
    result = with_client(client, lambda: plugin.verify(_data()))
    assert result.status == "restricted"
    assert KEY not in result.message


def test_verify_http_403_body_is_sanitized():
    """非 200 分支把响应正文带进提示前，必须净化上游回显的 key / email。"""
    body = f"forbidden: key={KEY} email={EMAIL}"
    client = FakeClient({"info/my": FakeResponse(None, status=403, text=body)})
    result = with_client(client, lambda: plugin.verify(_data(email=EMAIL)))
    assert result.status == "error"
    assert "403" in result.message
    assert KEY not in result.message
    assert EMAIL not in result.message


# ── 自定义站点 base_url ────────────────────────────────

def test_manifest_base_url_defaults_to_official():
    manifest = json.loads((ROOT / "plugins" / "api" / "fofa" / "manifest.json").read_text(encoding="utf-8"))
    fields = {field["key"]: field for field in manifest["fields"]}
    assert fields["base_url"]["default"] == "https://fofa.info"
    assert any(preset["value"] == "https://fofa.info" for preset in fields["base_url"]["presets"])
    assert manifest["version"] == "1.2.0"


def test_validate_accepts_custom_http_https_and_rejects_invalid():
    assert plugin.validate(_data()) == []
    assert plugin.validate(_data(base_url="https://mirror.example.com")) == []
    assert plugin.validate(_data(base_url="http://192.0.2.10:8080/fofa/api/v1")) == []
    for bad in ("ftp://example.com", "example.com", "https://", "https://example.com/?x=1",
                "https://example.com/#frag", "javascript:alert(1)",
                "https://example.com:bad", "https://example.com/a b"):
        errors = plugin.validate(_data(base_url=bad))
        assert any("Base URL" in error for error in errors), bad


def test_verify_uses_custom_base_url_and_normalizes_paths():
    payload = {"error": False, "fcoin": 1, "vip_level": 1}
    cases = [
        ("https://mirror.example.com", "https://mirror.example.com/api/v1/info/my"),
        ("http://192.0.2.10:8080/fofa", "http://192.0.2.10:8080/fofa/api/v1/info/my"),
        ("https://mirror.example.com/api/v1", "https://mirror.example.com/api/v1/info/my"),
        ("https://mirror.example.com/fofa/api", "https://mirror.example.com/fofa/api/v1/info/my"),
    ]
    for base, expected in cases:
        client = FakeClient({"info/my": FakeResponse(payload)})
        result = with_client(client, lambda base=base: plugin.verify(_data(base_url=base)))
        assert result.status == "valid", (base, result)
        assert client.calls[0]["url"] == expected


def test_verify_invalid_base_url_rejects_without_network():
    def explode():
        raise AssertionError("不应发起请求")

    original = plugin.make_client
    plugin.make_client = explode
    try:
        result = plugin.verify(_data(base_url="ftp://example.com"))
    finally:
        plugin.make_client = original
    assert result.status == "error"
    assert "Base URL" in result.message


def test_account_info_and_search_use_custom_base_url():
    client = FakeClient({
        "info/my": FakeResponse({"error": False, "username": "mirror-user"}),
        "search/all": FakeResponse({"error": False, "size": 0, "results": []}),
    })
    data = _data(base_url="https://mirror.example.com/proxy/api/v1")
    with_client(client, lambda: (
        plugin.run_action("account_info", {}, data),
        plugin.run_action("search", {"query": 'ip="1.1.1.1"'}, data),
    ))
    assert [call["url"] for call in client.calls] == [
        "https://mirror.example.com/proxy/api/v1/info/my",
        "https://mirror.example.com/proxy/api/v1/search/all",
    ]


def test_run_action_rejects_invalid_base_url_without_network():
    def explode():
        raise AssertionError("不应发起请求")

    original = plugin.make_client
    plugin.make_client = explode
    try:
        for action, params in (("account_info", {}), ("search", {"query": "x"})):
            result = plugin.run_action(action, params, _data(base_url="not-a-url"))
            assert result["ok"] is False
            assert "Base URL" in result["error"]
    finally:
        plugin.make_client = original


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
