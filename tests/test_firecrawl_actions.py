"""Firecrawl 插件：清单、抓取 / 站点地图 / 搜索操作（FakeClient，不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "api" / "firecrawl" / "plugin.py"
spec = importlib.util.spec_from_file_location("firecrawl_actions_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {"api_key": "fc-test", "base_url": "https://api.firecrawl.dev"}


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def _pick(self, url):
        for key, value in self.responses.items():
            if key in url:
                return value
        return FakeResponse({"success": True, "data": {}})

    def post(self, url, headers=None, json=None):
        self.calls.append({"method": "POST", "url": url, "headers": headers or {},
                           "json": json})
        return self._pick(url)

    def get(self, url, headers=None):
        self.calls.append({"method": "GET", "url": url, "headers": headers or {}})
        return self._pick(url)


def use_client(client):
    plugin.make_client = lambda *a, **k: client


def test_manifest_identity_and_quota_hint():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["credential_type"] == "api_firecrawl"
    assert manifest["version"] == "1.2.1"
    api_key = next(f for f in manifest["fields"] if f["key"] == "api_key")
    assert "额度" in api_key["hint"]


def test_actions_are_local_and_well_formed():
    assert plugin.actions({}) == []
    items = plugin.actions(DATA)
    ids = [item["id"] for item in items]
    assert ids == ["scrape", "map", "search"]
    by_id = {item["id"]: item for item in items}
    assert by_id["scrape"]["kind"] == "form"
    assert by_id["map"]["kind"] == "list"
    assert by_id["search"]["kind"] == "list"
    assert [c["key"] for c in by_id["search"]["columns"]] == ["title", "url", "description"]
    assert [c["key"] for c in by_id["map"]["columns"]] == ["url"]
    # 计费提示写在操作说明里
    assert all("额度" in item["description"] for item in items)


def test_scrape_success():
    client = FakeClient({"/v2/scrape": FakeResponse({
        "success": True, "data": {"markdown": "# hello"}})})
    use_client(client)
    result = plugin.run_action("scrape", {"url": "https://example.com"}, DATA)
    assert result["ok"] is True
    assert "# hello" in result["output"]
    assert client.calls[0]["json"]["url"] == "https://example.com"


def test_map_rows_and_limit_clamped_to_100():
    client = FakeClient({"/v2/map": FakeResponse({
        "success": True,
        "links": [{"url": "https://a.com/x"}, {"url": "https://a.com/y"}, {"url": ""}],
    })})
    use_client(client)
    result = plugin.run_action("map", {"url": "https://a.com", "limit": "999"}, DATA)
    assert result["ok"] is True
    assert result["rows"] == [{"url": "https://a.com/x"}, {"url": "https://a.com/y"}]
    assert client.calls[0]["json"] == {"url": "https://a.com", "limit": 100}
    assert client.calls[0]["url"].endswith("/v2/map")


def test_map_default_limit_and_failure():
    client = FakeClient({"/v2/map": FakeResponse({"success": True, "links": []})})
    use_client(client)
    result = plugin.run_action("map", {"url": "https://a.com"}, DATA)
    assert result["ok"] is True and result["rows"] == []
    assert client.calls[0]["json"]["limit"] == 100

    use_client(FakeClient({"/v2/map": FakeResponse({"success": False})}))
    result = plugin.run_action("map", {"url": "https://a.com"}, DATA)
    assert result["ok"] is False
    assert "success=false" in result["error"]


def test_search_rows_and_limit_clamped_to_20():
    client = FakeClient({"/v2/search": FakeResponse({
        "success": True,
        "data": {"web": [{"title": "T", "url": "https://x.com", "description": "D"}]},
    })})
    use_client(client)
    result = plugin.run_action("search", {"query": "ai", "limit": "999"}, DATA)
    assert result["ok"] is True
    assert result["rows"] == [{"title": "T", "url": "https://x.com", "description": "D"}]
    assert client.calls[0]["json"] == {"query": "ai", "limit": 20}
    assert client.calls[0]["url"].endswith("/v2/search")


def test_search_requires_query_and_http_error():
    use_client(FakeClient({}))
    result = plugin.run_action("search", {}, DATA)
    assert result["ok"] is False and "搜索词" in result["error"]

    use_client(FakeClient({"/v2/search": FakeResponse({"error": "boom"}, 500)}))
    result = plugin.run_action("search", {"query": "ai"}, DATA)
    assert result["ok"] is False and "500" in result["error"]


def test_verify_uses_v2_scrape_and_handles_401():
    client = FakeClient({"/v2/scrape": FakeResponse({"success": True, "data": {"markdown": "x"}})})
    use_client(client)
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert client.calls[0]["url"].endswith("/v2/scrape")

    use_client(FakeClient({
        "/v2/scrape": FakeResponse({"success": False, "error": "unauthorized"}, 401)}))
    assert plugin.verify(DATA).status == "invalid"


def test_verify_200_success_without_data_is_error():
    """200 + success=true 但没有 data（网关/代理页）不能判有效。"""
    use_client(FakeClient({"/v2/scrape": FakeResponse({"success": True})}))
    assert plugin.verify(DATA).status == "error"


def test_verify_402_is_valid_with_quota_message_and_balance():
    client = FakeClient({
        "/v2/scrape": FakeResponse({"success": False, "error": "Payment Required"}, 402),
        "/v2/team/credit-usage": FakeResponse({
            "success": True, "data": {"remainingCredits": 0, "planCredits": 100}}),
    })
    use_client(client)
    result = plugin.verify(DATA)
    assert result.status == "valid", result
    assert "欠费" in result.message and "402" in result.message
    assert result.account_info["balance"] == 0
    urls = [call["url"] for call in client.calls]
    assert any(url.endswith("/v2/team/credit-usage") for url in urls)


def test_verify_explicit_quota_exhaustion_is_valid_but_plain_403_is_not():
    use_client(FakeClient({"/v2/scrape": FakeResponse(
        {"success": False, "error": "insufficient credits"}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert "额度" in result.message or "欠费" in result.message

    use_client(FakeClient({"/v2/scrape": FakeResponse(
        {"success": False, "error": "forbidden"}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "error", result
    assert "403" in result.message
    assert "无法确认" in result.message


def test_verify_bare_403_is_error_not_invalid():
    """403 空体 / HTML / 无额度证据的 JSON 可能是 WAF/代理拦截，不能判无效。"""
    for payload in (None, {}, "<html><body>403 Forbidden</body></html>",
                    {"success": False, "error": "forbidden"}):
        use_client(FakeClient({"/v2/scrape": FakeResponse(payload, 403)}))
        result = plugin.verify(DATA)
        assert result.status == "error", (payload, result)
        assert "403" in result.message
        assert "无法确认" in result.message


def test_verify_reports_v2_credit_usage():
    client = FakeClient({
        "/v2/scrape": FakeResponse({"success": True, "data": {"markdown": "x"}}),
        "/v2/team/credit-usage": FakeResponse({
            "success": True, "data": {"remainingCredits": 42, "planCredits": 100}}),
    })
    use_client(client)
    result = plugin.verify(DATA)
    assert result.status == "valid"
    assert result.account_info["balance"] == 42
    assert result.account_info["usage_rate"] == 0.58
    assert any(call["method"] == "GET" and call["url"].endswith("/v2/team/credit-usage")
               for call in client.calls)


def test_credit_usage_invalid_remaining_falls_back_to_v1():
    for value in (True, False, "NaN", float("inf"), "-Infinity", 10**400, -1):
        use_client(FakeClient({
            "/v2/team/credit-usage": FakeResponse({"data": {"remainingCredits": value}}),
            "/v1/team/credit-usage": FakeResponse({"data": {
                "remaining_credits": "0", "plan_credits": "100"}}),
        }))
        assert plugin._fetch_credit_usage("https://example.com", "k") == {
            "balance": 0, "currency": "credits", "usage_rate": 1.0}


def test_credit_usage_invalid_plan_preserves_remaining():
    for value in (True, False, float("nan"), "Infinity", 10**400, 0, "0"):
        use_client(FakeClient({
            "/v2/team/credit-usage": FakeResponse({"data": {
                "remainingCredits": "42.5", "planCredits": value}}),
        }))
        assert plugin._fetch_credit_usage("https://example.com", "k") == {
            "balance": 42.5, "currency": "credits"}


def test_unknown_action_and_missing_key():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    assert plugin.run_action("map", {"url": "https://a.com"}, {}) == {
        "ok": False, "error": "缺少 API Key"}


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
