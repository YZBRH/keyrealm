"""Round 34 回归：Cloudflare / GoDaddy 操作层加固（离线、不联网）。

覆盖：
- Cloudflare 所有操作先判 HTTP 2xx，非 2xx 即使正文 success:true 也 ok:false；
- Cloudflare record_id 拼路径前只允许 ``[A-Za-z0-9_-]+``，非法不发请求；
- GoDaddy verify：200 非空 dict 不得判 valid；空数组合法（0 域名）；
- GoDaddy domain / type / name 路径段拒绝 ``/``、``?``、``#``、``..``，不污染请求 URL。

运行：.venv/bin/python tests/test_round34_cloudflare_godaddy_hardening.py
（亦兼容 .venv/bin/python -m pytest tests/test_round34_cloudflare_godaddy_hardening.py -q）
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CF_PATH = ROOT / "plugins" / "cloud" / "cloudflare" / "plugin.py"
GD_PATH = ROOT / "plugins" / "dns" / "godaddy" / "plugin.py"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CF = _load("round34_cloudflare", CF_PATH)
GD = _load("round34_godaddy", GD_PATH)

CF_DATA = {"auth_mode": "token", "api_token": "test-token"}
GD_DATA = {"api_key": "key", "api_secret": "secret"}
ZONE_ID = "0123456789abcdef0123456789abcdef"


class FakeResponse:
    def __init__(self, status=200, payload=None, text=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload, ensure_ascii=False)
        else:
            self.text = ""

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeClient:
    """记录每次调用；按固定响应返回，绝不发真实请求。"""

    def __init__(self, response):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _call(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.response

    def get(self, url, **kwargs):
        return self._call("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._call("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self._call("PUT", url, **kwargs)

    def request(self, method, url, **kwargs):
        return self._call(method, url, **kwargs)


def _run(module, action_id, params, data, response):
    client = FakeClient(response)
    original = module.make_client
    module.make_client = lambda *a, **kw: client
    try:
        result = module.run_action(action_id, params, data)
    finally:
        module.make_client = original
    return result, client


def _verify(module, data, response):
    client = FakeClient(response)
    original = module.make_client
    module.make_client = lambda *a, **kw: client
    try:
        return module.verify(data)
    finally:
        module.make_client = original


def _cf_params(**overrides):
    params = {
        "zone": ZONE_ID,
        "record_type": "A",
        "name": "www.example.com",
        "content": "1.2.3.4",
        "ttl": "1",
    }
    params.update(overrides)
    return params


# ── Cloudflare：非 2xx 一律失败 ──────────────────────────

def test_cloudflare_set_dns_record_500_success_true_is_not_ok():
    result, client = _run(
        CF,
        "set_dns_record",
        _cf_params(),
        CF_DATA,
        FakeResponse(500, {"success": True, "result": {"id": "rec"}}),
    )
    assert result["ok"] is False, result
    assert client.calls and client.calls[0]["method"] == "POST"


def test_cloudflare_update_dns_record_500_success_true_is_not_ok():
    result, client = _run(
        CF,
        "set_dns_record",
        _cf_params(record_id="abc123"),
        CF_DATA,
        FakeResponse(503, {"success": True, "result": {"id": "abc123"}}),
    )
    assert result["ok"] is False, result
    assert client.calls and client.calls[0]["method"] == "PUT"


def test_cloudflare_list_zones_500_success_true_is_not_ok():
    result, _ = _run(
        CF,
        "list_zones",
        {},
        CF_DATA,
        FakeResponse(500, {"success": True, "result": [{"name": "example.com"}]}),
    )
    assert result["ok"] is False, result


def test_cloudflare_zone_resolve_500_success_true_is_not_ok():
    result, _ = _run(
        CF,
        "list_dns_records",
        {"zone": "example.com"},
        CF_DATA,
        FakeResponse(500, {"success": True, "result": [{"id": ZONE_ID}]}),
    )
    assert result["ok"] is False, result


def test_cloudflare_list_dns_records_500_success_true_is_not_ok():
    result, _ = _run(
        CF,
        "list_dns_records",
        {"zone": ZONE_ID},
        CF_DATA,
        FakeResponse(500, {"success": True, "result": [{"id": "r"}]}),
    )
    assert result["ok"] is False, result


# ── Cloudflare：record_id 路径安全 ───────────────────────

def test_cloudflare_record_id_traversal_is_rejected_without_request():
    for bad in ("../zones", "a/b", "a?x=1", "a#frag", "abc def", "..", ""):
        if not bad:
            continue
        result, client = _run(
            CF,
            "set_dns_record",
            _cf_params(record_id=bad),
            CF_DATA,
            FakeResponse(200, {"success": True, "result": {"id": bad}}),
        )
        assert result["ok"] is False, (bad, result)
        assert client.calls == [], (bad, client.calls)


def test_cloudflare_valid_record_id_stays_unchanged():
    result, client = _run(
        CF,
        "set_dns_record",
        _cf_params(record_id="Abc-123_XYZ"),
        CF_DATA,
        FakeResponse(200, {"success": True, "result": {"id": "Abc-123_XYZ"}}),
    )
    assert result["ok"] is True, result
    assert client.calls[0]["method"] == "PUT"
    assert client.calls[0]["url"].endswith("/dns_records/Abc-123_XYZ")


# ── Cloudflare：上游返回的 zone_id 路径安全 ──────────────

def test_cloudflare_invalid_upstream_zone_id_is_rejected_without_dns_request():
    """站点解析返回非 32 位十六进制 id 时，不得把它拼进后续 URL。"""
    bad_zone = "../../evil?x=1"
    result, client = _run(
        CF,
        "list_dns_records",
        {"zone": "example.com"},
        CF_DATA,
        FakeResponse(200, {"success": True,
                           "result": [{"id": bad_zone, "name": "example.com"}]}),
    )
    assert result["ok"] is False, result
    assert len(client.calls) == 1, client.calls
    assert client.calls[0]["url"].endswith("/zones")
    assert bad_zone not in client.calls[0]["url"]


def test_cloudflare_valid_upstream_zone_id_is_used():
    result, client = _run(
        CF,
        "list_dns_records",
        {"zone": "example.com"},
        CF_DATA,
        FakeResponse(200, {"success": True,
                           "result": [{"id": ZONE_ID, "name": "example.com"}]}),
    )
    assert result["ok"] is True, result
    assert any(f"/zones/{ZONE_ID}/dns_records" in call["url"] for call in client.calls), \
        client.calls


# ── GoDaddy verify：成功形状只有数组 ─────────────────────

def test_godaddy_200_nonempty_dict_is_error():
    result = _verify(GD, GD_DATA, FakeResponse(200, {"message": "Unauthorized"}))
    assert result.status == "error", result


def test_godaddy_200_empty_list_is_valid_zero_domains():
    result = _verify(GD, GD_DATA, FakeResponse(200, []))
    assert result.status == "valid", result
    assert result.account_info == {"domain_count": 0}


def test_godaddy_200_list_is_valid():
    result = _verify(GD, GD_DATA, FakeResponse(200, [{"domain": "example.com"}]))
    assert result.status == "valid", result
    assert result.account_info == {"domain_count": 1}


# ── GoDaddy：路径段安全 ─────────────────────────────────

def test_godaddy_list_records_rejects_path_injection_without_request():
    for bad in ("example.com/evil", "example.com?x=1", "example.com#frag",
                "example.com/../evil", ".."):
        result, client = _run(
            GD,
            "list_records",
            {"domain": bad},
            GD_DATA,
            FakeResponse(200, []),
        )
        assert result["ok"] is False, (bad, result)
        assert client.calls == [], (bad, client.calls)


def test_godaddy_add_record_rejects_path_injection_without_request():
    for bad in ("example.com/evil", "example.com?x=1", "example.com/../evil"):
        result, client = _run(
            GD,
            "add_record",
            {"domain": bad, "record_type": "A", "name": "www", "data": "1.2.3.4"},
            GD_DATA,
            FakeResponse(200, {}),
        )
        assert result["ok"] is False, (bad, result)
        assert client.calls == [], (bad, client.calls)


def test_godaddy_edit_record_rejects_type_or_name_injection():
    cases = (
        {"record_type": "A/evil"},
        {"record_type": "A?x=1"},
        {"name": "www/evil"},
        {"name": "www?x=1"},
        {"name": "www#frag"},
        {"name": "../evil"},
    )
    for overrides in cases:
        params = {"domain": "example.com", "record_type": "A", "name": "www",
                  "data": "1.2.3.4"}
        params.update(overrides)
        result, client = _run(
            GD,
            "edit_record",
            params,
            GD_DATA,
            FakeResponse(200, {}),
        )
        assert result["ok"] is False, (overrides, result)
        assert client.calls == [], (overrides, client.calls)


def test_godaddy_valid_paths_are_unchanged():
    result, client = _run(
        GD,
        "edit_record",
        {"domain": "example.com", "record_type": "A", "name": "www",
         "data": "1.2.3.4", "ttl": "600"},
        GD_DATA,
        FakeResponse(200, [{"type": "A", "name": "www", "data": "1.2.3.4", "ttl": 600}]),
    )
    assert result["ok"] is True, result
    assert client.calls[0]["method"] == "PUT"
    assert client.calls[0]["url"] == \
        "https://api.godaddy.com/v1/domains/example.com/records/A/www"


def test_godaddy_apex_record_name_is_unchanged():
    result, client = _run(
        GD,
        "edit_record",
        {"domain": "example.com", "record_type": "TXT", "name": "@",
         "data": "v=spf1 -all", "ttl": "600"},
        GD_DATA,
        FakeResponse(200, [{"type": "TXT", "name": "@", "data": "v=spf1 -all", "ttl": 600}]),
    )
    assert result["ok"] is True, result
    assert client.calls[0]["url"] == \
        "https://api.godaddy.com/v1/domains/example.com/records/TXT/@"


def test_godaddy_list_records_valid_domain_unchanged():
    result, client = _run(
        GD,
        "list_records",
        {"domain": "example.com"},
        GD_DATA,
        FakeResponse(200, [{"name": "www", "type": "A", "data": "1.2.3.4", "ttl": 600}]),
    )
    assert result["ok"] is True, result
    assert client.calls[0]["url"] == \
        "https://api.godaddy.com/v1/domains/example.com/records"


# ── GoDaddy 写操作：2xx + 空正文是官方成功契约 ──────────
# record-add（PATCH）/ record-replace（PUT）成功时回空正文（204，或 200 Empty），
# 不产生可解析的 JSON；不能因此判「响应不是预期的 JSON」。

_GD_WRITE_PARAMS = {"domain": "example.com", "record_type": "A", "name": "www",
                    "data": "1.2.3.4", "ttl": "600"}


def test_godaddy_add_record_2xx_empty_body_is_ok():
    for status in (200, 201, 204, 205):
        result, client = _run(GD, "add_record", _GD_WRITE_PARAMS, GD_DATA,
                              FakeResponse(status=status))
        assert result["ok"] is True, (status, result)
        assert client.calls[0]["method"] == "PATCH"
        assert "新增记录成功" in result["output"], result


def test_godaddy_edit_record_2xx_empty_body_is_ok():
    for status in (200, 201, 204, 205):
        result, client = _run(GD, "edit_record", _GD_WRITE_PARAMS, GD_DATA,
                              FakeResponse(status=status))
        assert result["ok"] is True, (status, result)
        assert client.calls[0]["method"] == "PUT"
        assert "修改记录成功" in result["output"], result


def test_godaddy_add_record_2xx_whitespace_body_counts_as_empty():
    # 正文只有空白/换行（去空白后为空）同样视为空正文。
    result, _ = _run(GD, "add_record", _GD_WRITE_PARAMS, GD_DATA,
                     FakeResponse(status=204, text=" \r\n\t "))
    assert result["ok"] is True, result


def test_godaddy_write_2xx_record_shapes_still_ok():
    record = {"type": "A", "name": "www", "data": "1.2.3.4", "ttl": 600}
    for action in ("add_record", "edit_record"):
        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(200, [record]))
        assert result["ok"] is True, (action, "list", result)
        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(200, dict(record)))
        assert result["ok"] is True, (action, "object", result)


def test_godaddy_write_2xx_nonempty_nonrecord_still_fails():
    for action in ("add_record", "edit_record"):
        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(status=200, text="<html>portal</html>"))
        assert result["ok"] is False, (action, "html", result)
        assert "响应不是预期的 JSON" in result["error"], result

        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(200, {"code": "UNAUTHORIZED",
                                            "message": "Unauthorized"}))
        assert result["ok"] is False, (action, "business-error", result)


def test_godaddy_write_2xx_error_envelopes_are_not_records():
    """错误信封即使带 code/message/data 或 name，也不能判写成功。"""
    envelopes = (
        {"code": 401, "message": "Unauthorized", "data": None},
        {"success": False, "name": "UnauthorizedError", "message": "bad key"},
        {"code": "INVALID_BODY", "message": "bad", "data": []},
        # 只有 data / name，缺 type；不是 DNSRecord。
        {"name": "www", "data": "1.2.3.4"},
        {"data": "1.2.3.4"},
    )
    for action in ("add_record", "edit_record"):
        for payload in envelopes:
            result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                             FakeResponse(200, payload))
            assert result["ok"] is False, (action, payload, result)


def test_godaddy_write_2xx_required_record_keys_shape():
    """记录对象必须同时有 type/name/data；ttl 可选；空数组合法。"""
    for action in ("add_record", "edit_record"):
        # 完整记录对象（带 ttl）与记录数组仍成功。
        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(200, {"type": "A", "name": "www",
                                            "data": "1.2.3.4", "ttl": 600}))
        assert result["ok"] is True, (action, "full-record", result)

        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(200, [{"type": "A", "name": "www",
                                             "data": "1.2.3.4", "ttl": 600}]))
        assert result["ok"] is True, (action, "record-array", result)

        # ttl 可选；空数组合法。
        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(200, {"type": "TXT", "name": "@",
                                            "data": "v=spf1 -all"}))
        assert result["ok"] is True, (action, "no-ttl", result)

        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(200, []))
        assert result["ok"] is True, (action, "empty-array", result)


def test_godaddy_write_non_2xx_empty_body_stays_error():
    for action in ("add_record", "edit_record"):
        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(status=500))
        assert result["ok"] is False, (action, result)
        assert "失败" in result["error"], result


# ── GoDaddy 写操作：name 必填且非空白 / success:false 不是记录 ──

def test_godaddy_write_2xx_blank_record_name_is_not_ok():
    """2xx 回显的记录若 name 为空 / 全空白，不是合法 DNSRecord，不得判写成功。"""
    for name in ("", "   ", "\t"):
        record = {"type": "A", "name": name, "data": "1.2.3.4"}
        for action in ("add_record", "edit_record"):
            result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                             FakeResponse(200, dict(record)))
            assert result["ok"] is False, (action, name, result)


def test_godaddy_write_2xx_valid_record_names_still_ok():
    for name in ("@", "www"):
        record = {"type": "A", "name": name, "data": "1.2.3.4", "ttl": 600}
        for action in ("add_record", "edit_record"):
            result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                             FakeResponse(200, [record]))
            assert result["ok"] is True, (action, name, result)


def test_godaddy_write_2xx_success_false_record_like_is_not_ok():
    """错误信封即便凑齐 type/name/data，只要 ``success`` 显式为 false 就不是记录。"""
    envelope = {"success": False, "type": "A", "name": "www", "data": "1.2.3.4"}
    for action in ("add_record", "edit_record"):
        result, _ = _run(GD, action, _GD_WRITE_PARAMS, GD_DATA,
                         FakeResponse(200, envelope))
        assert result["ok"] is False, (action, result)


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
    if failed == 0:
        print("ALL PASSED")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
