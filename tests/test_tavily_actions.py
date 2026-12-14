"""Tavily 插件：清单、搜索 / 网页抽取 / 站点地图操作（FakeClient，不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "api" / "tavily" / "plugin.py"
spec = importlib.util.spec_from_file_location("tavily_actions_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {"api_key": "tvly-test", "base_url": "https://api.tavily.com"}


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
        return FakeResponse({})

    def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers or {}, "json": json})
        return self._pick(url)


def use_client(client):
    plugin.make_client = lambda *a, **k: client


def test_manifest_identity_and_quota_hint():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["credential_type"] == "api_tavily"
    assert manifest["version"] == "1.2.0"
    api_key = next(f for f in manifest["fields"] if f["key"] == "api_key")
    assert "额度" in api_key["hint"]


def test_actions_are_local_and_well_formed():
    assert plugin.actions({}) == []
    items = plugin.actions(DATA)
    ids = [item["id"] for item in items]
    assert ids == ["search", "extract", "map"]
    by_id = {item["id"]: item for item in items}
    assert by_id["search"]["kind"] == "form"
    assert by_id["extract"]["kind"] == "form"
    assert by_id["map"]["kind"] == "list"
    assert [c["key"] for c in by_id["map"]["columns"]] == ["url"]
    assert all("额度" in item["description"] for item in items)


def test_search_output_and_count_clamped():
    client = FakeClient({"/search": FakeResponse({"results": [
        {"title": "T", "url": "https://x.com", "content": "hello"},
    ]})})
    use_client(client)
    result = plugin.run_action("search", {"query": "ai", "max_results": "99"}, DATA)
    assert result["ok"] is True
    assert "T" in result["output"] and "https://x.com" in result["output"]
    assert client.calls[0]["json"] == {"query": "ai", "max_results": 20}


def test_extract_success_truncates_and_reports_failures():
    long_text = "x" * 2000
    client = FakeClient({"/extract": FakeResponse({
        "results": [{"url": "https://a.com", "raw_content": long_text}],
        "failed_results": [{"url": "https://b.com", "error": "timeout"}],
    })})
    use_client(client)
    result = plugin.run_action("extract", {"url": "https://a.com"}, DATA)
    assert result["ok"] is True
    assert "https://a.com" in result["output"]
    assert "x" * 1500 in result["output"]
    assert "x" * 1501 not in result["output"]
    assert "https://b.com" in result["output"]
    assert client.calls[0]["json"] == {"urls": ["https://a.com"]}


def test_extract_only_failures_is_error():
    use_client(FakeClient({"/extract": FakeResponse({
        "results": [], "failed_results": [{"url": "https://a.com", "error": "blocked"}]})}))
    result = plugin.run_action("extract", {"url": "https://a.com"}, DATA)
    assert result["ok"] is False
    assert "blocked" in result["error"]


def test_extract_empty_results_and_http_error():
    use_client(FakeClient({"/extract": FakeResponse({"results": []})}))
    result = plugin.run_action("extract", {"url": "https://a.com"}, DATA)
    assert result["ok"] is True
    assert "未取到" in result["output"]

    use_client(FakeClient({"/extract": FakeResponse({"error": "bad"}, 500)}))
    result = plugin.run_action("extract", {"url": "https://a.com"}, DATA)
    assert result["ok"] is False and "500" in result["error"]


def test_map_rows_and_depth():
    client = FakeClient({"/map": FakeResponse({
        "base_url": "https://docs.a.com",
        "results": ["https://docs.a.com/a", {"url": "https://docs.a.com/b"}, ""],
    })})
    use_client(client)
    result = plugin.run_action("map", {"url": "https://docs.a.com", "max_depth": "99"}, DATA)
    assert result["ok"] is True
    assert result["rows"] == [{"url": "https://docs.a.com/a"}, {"url": "https://docs.a.com/b"}]
    assert client.calls[0]["json"] == {"url": "https://docs.a.com", "max_depth": 5}


def test_map_omits_empty_depth():
    client = FakeClient({"/map": FakeResponse({"results": []})})
    use_client(client)
    result = plugin.run_action("map", {"url": "https://docs.a.com", "max_depth": ""}, DATA)
    assert result["ok"] is True and result["rows"] == []
    assert client.calls[0]["json"] == {"url": "https://docs.a.com"}


def test_unknown_action_and_missing_key():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    assert plugin.run_action("map", {"url": "https://a.com"}, {}) == {
        "ok": False, "error": "缺少 API Key"}


def test_verify_requires_expected_json_shape():
    use_client(FakeClient({"/search": FakeResponse({})}))
    assert plugin.verify(DATA).status == "error"

    use_client(FakeClient({"/search": FakeResponse("<html>not json")}))
    assert plugin.verify(DATA).status == "error"

    use_client(FakeClient({"/search": FakeResponse({"error": "bad"})}))
    assert plugin.verify(DATA).status == "error"


def test_verify_200_results_is_valid():
    use_client(FakeClient({"/search": FakeResponse({"results": []})}))
    assert plugin.verify(DATA).status == "valid"


def test_verify_401_is_invalid():
    use_client(FakeClient({"/search": FakeResponse(
        {"detail": "unauthorized"}, 401)}))
    result = plugin.verify(DATA)
    assert result.status == "invalid"
    assert "401" in result.message


def test_verify_bare_403_is_error_not_invalid():
    """裸 403（空体 / HTML / 无业务证据的 JSON）可能是 WAF/代理拦截，不能判无效。"""
    for payload in (None, {}, "<html><body>403 Forbidden</body></html>",
                    {"detail": "forbidden"}):
        use_client(FakeClient({"/search": FakeResponse(payload, 403)}))
        result = plugin.verify(DATA)
        assert result.status == "error", (payload, result)
        assert "403" in result.message
        assert "无法确认" in result.message


def test_verify_non_2xx_is_never_valid():
    use_client(FakeClient({"/search": FakeResponse({"results": []}, 429)}))
    assert plugin.verify(DATA).status == "error"


def test_verify_432_433_quota_exhausted_is_valid():
    # 432 = 计划额度超限，433 = PAYGO 额度超限：上游已接受 Key，只是没额度了，
    # 与 Firecrawl 402 语义一致，判 valid 并把原因写进提示。
    cases = (
        (432, "计划额度"),
        (433, "PAYGO"),
    )
    for status, needle in cases:
        use_client(FakeClient({"/search": FakeResponse(
            {"detail": "quota exceeded"}, status)}))
        result = plugin.verify(DATA)
        assert result.status == "valid", (status, result)
        assert "额度已用尽" in result.message
        assert needle in result.message


def test_actions_reject_non_json_or_wrong_shape():
    use_client(FakeClient({"/search": FakeResponse("<html>not json")}))
    assert plugin.run_action("search", {"query": "x"}, DATA)["ok"] is False

    use_client(FakeClient({"/extract": FakeResponse({})}))
    assert plugin.run_action("extract", {"url": "https://a.com"}, DATA)["ok"] is False

    use_client(FakeClient({"/map": FakeResponse({})}))
    assert plugin.run_action("map", {"url": "https://a.com"}, DATA)["ok"] is False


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
