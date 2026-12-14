"""Round 38 回归：读操作 / 写探测「假成功」加固（离线、不联网）。

覆盖：
- S3 ``list_buckets`` / ``list_objects``：200 HTML / 非预期根元素 → ok:false；
  正确 XML 根下的空列表仍 ok:true；
- 匿名桶 ``list_objects``：同样要求 ``ListBucketResult`` 根；
- GitHub ``account_info`` / ``list_repos``：200 HTML / ``{}`` / 非数组 → ok:false；
- GoDaddy ``list_domains`` / ``list_records``：200 非数组 JSON / HTML → ok:false；
- Metaso ``search`` / ``read`` / capabilities ``_probe``：200 HTML / 空对象 → 非成功。

运行：.venv/bin/python tests/test_round38_false_success_read_ops.py
（亦兼容 .venv/bin/python -m pytest tests/test_round38_false_success_read_ops.py -q）
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "storage"))

_NOT_JSON = object()


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S3 = _load("round38_s3", "plugins/storage/s3/plugin.py")
ANON = _load("round38_anon", "plugins/storage/anon/plugin.py")
GITHUB = _load("round38_github", "plugins/dev/github/plugin.py")
GODADDY = _load("round38_godaddy", "plugins/dns/godaddy/plugin.py")
METASO = _load("round38_metaso", "plugins/api/metaso/plugin.py")

S3_DATA = {"endpoint": "https://s3.example.com", "access_key": "AK", "secret_key": "SK"}
ANON_DATA = {"url": "https://bucket.example.com"}
GITHUB_DATA = {"token": "ghp_test"}
GODADDY_DATA = {"api_key": "key", "api_secret": "secret"}
METASO_DATA = {"api_key": "mk_test"}


class FakeResponse:
    def __init__(self, status=200, payload=_NOT_JSON, text=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        if text is not None:
            self.text = text
        elif payload is _NOT_JSON:
            self.text = ""
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is _NOT_JSON:
            raise ValueError("not json")
        return self._payload


class QueueClient:
    """按调用顺序返回预设响应，并记录每次调用；绝不发真实请求。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.calls.append({"method": "GET", "url": url, **kwargs})
        return self.responses.pop(0)

    def post(self, url, **kwargs):
        self.calls.append({"method": "POST", "url": url, **kwargs})
        return self.responses.pop(0)

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.responses.pop(0)


def _run(module, action_id, params, data, responses, **kwargs):
    client = QueueClient(responses)
    original = module.make_client
    module.make_client = lambda *a, **kw: client
    try:
        result = module.run_action(action_id, params, data, **kwargs)
    finally:
        module.make_client = original
    return result, client


# ── S3：列表必须是预期 XML 根 ───────────────────────────

def test_s3_list_buckets_200_html_is_not_ok():
    result, _ = _run(S3, "list_buckets", {}, S3_DATA,
                     [FakeResponse(status=200, text="<html>portal</html>")])
    assert result["ok"] is False, result
    assert "不是预期的 S3" in result["error"], result


def test_s3_list_buckets_200_empty_expected_root_is_ok():
    xml = "<ListAllMyBucketsResult><Buckets></Buckets></ListAllMyBucketsResult>"
    result, _ = _run(S3, "list_buckets", {}, S3_DATA,
                     [FakeResponse(status=200, text=xml)])
    assert result["ok"] is True, result
    assert result["rows"] == []
    assert result["total"] == 0


def test_s3_list_objects_200_non_xml_is_not_ok():
    result, _ = _run(S3, "list_objects", {"bucket": "b1"}, S3_DATA,
                     [FakeResponse(status=200, text="<html>portal</html>")])
    assert result["ok"] is False, result
    assert "不是预期的 S3" in result["error"], result


def test_s3_list_objects_200_empty_listbucketresult_is_ok():
    result, _ = _run(S3, "list_objects", {"bucket": "b1"}, S3_DATA,
                     [FakeResponse(status=200, text="<ListBucketResult></ListBucketResult>")])
    assert result["ok"] is True, result
    assert result["rows"] == []
    assert result["total"] == 0


def test_anon_list_objects_200_html_is_not_ok():
    result, _ = _run(ANON, "list_objects", {}, ANON_DATA,
                     [FakeResponse(status=200, text="<html>portal</html>")])
    assert result["ok"] is False, result
    assert "不是预期的 S3" in result["error"], result


def test_anon_list_objects_200_empty_listbucketresult_is_ok():
    result, _ = _run(ANON, "list_objects", {}, ANON_DATA,
                     [FakeResponse(status=200, text="<ListBucketResult></ListBucketResult>")])
    assert result["ok"] is True, result
    assert result["rows"] == []
    assert result["total"] == 0


# ── 匿名桶 verify：403 只有在明确 S3 拒绝证据时才断言桶存在 ──

def _anon_verify(resp):
    client = QueueClient([resp])
    original = ANON.make_client
    ANON.make_client = lambda *a, **kw: client
    try:
        return ANON.verify(ANON_DATA)
    finally:
        ANON.make_client = original


def test_anon_verify_403_html_is_error_not_invalid():
    result = _anon_verify(FakeResponse(status=403, text="<html>waf</html>"))
    assert result.status == "error", result
    assert "403" in result.message, result.message


def test_anon_verify_403_empty_body_is_error():
    result = _anon_verify(FakeResponse(status=403, text=""))
    assert result.status == "error", result


def test_anon_verify_403_access_denied_xml_is_invalid():
    for code in ("AccessDenied", "AllAccessDisabled"):
        xml = f"<Error><Code>{code}</Code><Message>denied</Message></Error>"
        result = _anon_verify(FakeResponse(status=403, text=xml))
        assert result.status == "invalid", (code, result)
        assert code in result.message, (code, result.message)


def test_anon_verify_403_other_xml_error_is_error():
    xml = "<Error><Code>InvalidAccessKeyId</Code><Message>bad</Message></Error>"
    result = _anon_verify(FakeResponse(status=403, text=xml))
    assert result.status == "error", result
    assert "InvalidAccessKeyId" in result.message, result.message


def test_anon_verify_non_403_xml_does_not_override_status():
    """500 / 401 等非 403 状态即使正文是 AccessDenied XML 也必须判 error。"""
    for code in ("AccessDenied", "AllAccessDisabled"):
        xml = f"<Error><Code>{code}</Code><Message>denied</Message></Error>"
        for status in (500, 401, 429):
            result = _anon_verify(FakeResponse(status=status, text=xml))
            assert result.status == "error", (code, status, result)
    # 其它非 403 状态里的 NoSuchBucket XML 也不能改写成 invalid
    xml = "<Error><Code>NoSuchBucket</Code><Message>missing</Message></Error>"
    result = _anon_verify(FakeResponse(status=500, text=xml))
    assert result.status == "error", result


def test_anon_verify_200_listbucketresult_is_valid():
    result = _anon_verify(
        FakeResponse(status=200, text="<ListBucketResult></ListBucketResult>"))
    assert result.status == "valid", result


def test_anon_verify_200_html_is_error():
    result = _anon_verify(FakeResponse(status=200, text="<html>portal</html>"))
    assert result.status == "error", result


# ── GitHub：账号 / 仓库列表形状 ──────────────────────────

def test_github_account_info_200_html_is_not_ok():
    result, _ = _run(GITHUB, "account_info", {}, GITHUB_DATA,
                     [FakeResponse(status=200, text="<html>portal</html>")])
    assert result["ok"] is False, result
    assert "不是预期的 GitHub 用户信息" in result["error"], result


def test_github_account_info_200_empty_object_is_not_ok():
    result, _ = _run(GITHUB, "account_info", {}, GITHUB_DATA,
                     [FakeResponse(status=200, payload={})])
    assert result["ok"] is False, result


def test_github_account_info_200_login_is_ok():
    result, _ = _run(GITHUB, "account_info", {}, GITHUB_DATA,
                     [FakeResponse(status=200, payload={"login": "octocat", "id": 1})])
    assert result["ok"] is True, result
    values = {row["field"]: row["value"] for row in result["rows"]}
    assert values["登录名"] == "octocat"


def test_github_list_repos_2xx_non_array_is_not_ok():
    for payload in ({}, {"message": "Unauthorized"}):
        result, _ = _run(GITHUB, "list_repos", {}, GITHUB_DATA,
                         [FakeResponse(status=200, payload=payload)])
        assert result["ok"] is False, (payload, result)


def test_github_list_repos_2xx_html_is_not_ok():
    result, _ = _run(GITHUB, "list_repos", {}, GITHUB_DATA,
                     [FakeResponse(status=200, text="<html>portal</html>")])
    assert result["ok"] is False, result


def test_github_list_repos_2xx_empty_array_is_ok():
    result, _ = _run(GITHUB, "list_repos", {}, GITHUB_DATA,
                     [FakeResponse(status=200, payload=[])])
    assert result["ok"] is True, result
    assert result["total"] == 0


# ── GoDaddy：域名 / 记录列表必须是数组 ───────────────────

def test_godaddy_list_domains_200_non_array_is_not_ok():
    for resp in (FakeResponse(status=200, payload={"message": "Unauthorized"}),
                 FakeResponse(status=200, text="<html>portal</html>")):
        result, _ = _run(GODADDY, "list_domains", {}, GODADDY_DATA, [resp])
        assert result["ok"] is False, result


def test_godaddy_list_domains_200_empty_array_is_ok():
    result, _ = _run(GODADDY, "list_domains", {}, GODADDY_DATA,
                     [FakeResponse(status=200, payload=[])])
    assert result["ok"] is True, result
    assert result["total"] == 0


def test_godaddy_list_records_200_non_array_is_not_ok():
    for resp in (FakeResponse(status=200, payload={"message": "Unauthorized"}),
                 FakeResponse(status=200, text="<html>portal</html>")):
        result, _ = _run(GODADDY, "list_records", {"domain": "example.com"},
                         GODADDY_DATA, [resp])
        assert result["ok"] is False, result


def test_godaddy_list_records_200_empty_array_is_ok():
    result, _ = _run(GODADDY, "list_records", {"domain": "example.com"},
                     GODADDY_DATA, [FakeResponse(status=200, payload=[])])
    assert result["ok"] is True, result
    assert result["total"] == 0


# ── Metaso：搜索 / 阅读 / 能力探测形状 ───────────────────

def test_metaso_search_200_html_is_not_ok():
    result, _ = _run(METASO, "search", {"query": "hello"}, METASO_DATA,
                     [FakeResponse(status=200, text="<html>portal</html>")])
    assert result["ok"] is False, result
    assert "不是预期的秘塔搜索结果" in result["error"], result


def test_metaso_search_200_empty_object_is_not_ok():
    result, _ = _run(METASO, "search", {"query": "hello"}, METASO_DATA,
                     [FakeResponse(status=200, payload={})])
    assert result["ok"] is False, result


def test_metaso_search_200_valid_shape_is_ok():
    result, _ = _run(METASO, "search", {"query": "hello"}, METASO_DATA,
                     [FakeResponse(status=200, payload={"webpages": [], "total": 0})])
    assert result["ok"] is True, result
    assert result["rows"] == []


def test_metaso_read_200_html_is_not_ok():
    result, _ = _run(METASO, "read", {"url": "https://example.com"}, METASO_DATA,
                     [FakeResponse(status=200, text="<html>portal</html>",
                                   headers={"content-type": "text/html"})])
    assert result["ok"] is False, result
    assert "不是预期的网页解析结果" in result["error"], result


def test_metaso_read_200_empty_object_is_not_ok():
    result, _ = _run(METASO, "read", {"url": "https://example.com"}, METASO_DATA,
                     [FakeResponse(status=200, payload={})])
    assert result["ok"] is False, result


def test_metaso_read_200_markdown_is_ok():
    result, _ = _run(METASO, "read", {"url": "https://example.com"}, METASO_DATA,
                     [FakeResponse(status=200, payload={"markdown": "# hi"})])
    assert result["ok"] is True, result


def test_metaso_capabilities_200_html_marks_unavailable():
    if hasattr(METASO, "capabilities"):
        client = QueueClient([FakeResponse(status=200, text="<html>portal</html>")])
        original = METASO.make_client
        METASO.make_client = lambda *a, **kw: client
        try:
            caps = METASO.capabilities(METASO_DATA)
        finally:
            METASO.make_client = original
        assert caps.get("available") == [], caps
        assert "search" not in (caps.get("available") or []), caps
    else:  # pragma: no cover - 插件未实现 capabilities 时跳过
        assert True


def test_metaso_capabilities_valid_search_shape_is_available():
    client = QueueClient([FakeResponse(status=200, payload={"webpages": [], "total": 0})])
    original = METASO.make_client
    METASO.make_client = lambda *a, **kw: client
    try:
        caps = METASO.capabilities(METASO_DATA)
    finally:
        METASO.make_client = original
    assert "search" in (caps.get("available") or []), caps


def test_metaso_probe_200_html_is_not_usable():
    client = QueueClient([FakeResponse(status=200, text="<html>portal</html>")])
    usable, code, _message = METASO._probe(
        client, "https://metaso.cn/api/v1", "mk_test", "/search", {"q": "x"})
    assert usable is False, (usable, code)
    assert code == METASO._SHAPE_ERROR, code


def test_metaso_probe_reader_200_html_is_not_usable():
    client = QueueClient([FakeResponse(
        status=200, text="<html>portal</html>",
        headers={"content-type": "text/html"})])
    usable, code, _message = METASO._probe(
        client, "https://metaso.cn/api/v1", "mk_test", "/reader",
        {"url": "https://example.com"})
    assert usable is False, (usable, code)
    assert code == METASO._SHAPE_ERROR, code


def test_metaso_capabilities_insufficient_search_plus_html_reader_is_unavailable():
    """搜索欠费后探测阅读：阅读回 200 HTML 也不能算可用。"""
    client = QueueClient([
        FakeResponse(status=200, payload={"errCode": 3000, "errMsg": "余额不足"}),
        FakeResponse(status=200, text="<html>portal</html>",
                     headers={"content-type": "text/html"}),
    ])
    original = METASO.make_client
    METASO.make_client = lambda *a, **kw: client
    try:
        caps = METASO.capabilities(METASO_DATA)
    finally:
        METASO.make_client = original
    assert caps.get("available") == [], caps


# ── Metaso verify：裸 401/403（HTML/空体/非 JSON）不直接判 invalid ──

def _metaso_verify(response):
    client = QueueClient([response])
    original = METASO.make_client
    METASO.make_client = lambda *a, **kw: client
    try:
        return METASO.verify(METASO_DATA)
    finally:
        METASO.make_client = original


def test_metaso_verify_401_html_is_error():
    result = _metaso_verify(FakeResponse(status=401, text="<html>waf</html>"))
    assert result.status == "error", result


def test_metaso_verify_403_html_is_error():
    result = _metaso_verify(FakeResponse(status=403, text="<html>waf</html>"))
    assert result.status == "error", result


def test_metaso_verify_bare_401_without_json_is_error():
    for response in (FakeResponse(status=401, text=""),
                     FakeResponse(status=401, text="Unauthorized"),
                     FakeResponse(status=401, payload={})):
        result = _metaso_verify(response)
        assert result.status == "error", (response.text, result)


def test_metaso_verify_401_json_explicit_auth_failure_is_invalid():
    payload = {"errCode": 2005, "errMsg": "API密钥无效"}
    result = _metaso_verify(FakeResponse(status=401, payload=payload))
    assert result.status == "invalid", result


def test_metaso_verify_403_json_unauthorized_is_invalid():
    result = _metaso_verify(FakeResponse(status=403, payload={"message": "Unauthorized"}))
    assert result.status == "invalid", result


def test_metaso_verify_403_json_non_auth_message_is_error():
    result = _metaso_verify(FakeResponse(status=403, payload={"message": "Forbidden"}))
    assert result.status == "error", result


def test_metaso_verify_200_html_is_not_valid():
    result = _metaso_verify(FakeResponse(status=200, text="<html>portal</html>"))
    assert result.status == "error", result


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
