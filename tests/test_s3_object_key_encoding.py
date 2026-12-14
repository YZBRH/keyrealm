"""S3 对象 key 编码回归（离线，不联网）。

背景：对象 key 里可能含空格、中文、``#``、``?``、``%``。若把原始 key 直接拼进 URL，
httpx 会按自己的规则重编码，甚至把 ``#`` / ``?`` 当成 fragment / query，导致：
- 签名用的 canonical path 与实际请求的 raw_path 不一致 → SignatureDoesNotMatch；
- 或请求落到别的对象上。

本测试断言：``download_object`` / ``download_prefix`` 签名用的 path 与
``httpx.Request`` 实际生成的 ``raw_path`` 逐字节一致（单次编码，不双重编码），
且普通 key 的行为保持不变。
"""
import contextlib
import importlib.util
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote, unquote

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "storage"))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S3 = _load("keyenc_s3", "plugins/storage/s3/plugin.py")

DATA = {"endpoint": "https://s3.example.com", "access_key": "AK", "secret_key": "SK"}
BUCKET = "b1"
BODY = b"payload"
TRICKY_KEYS = ["a b.txt", "中文/文件.txt", "a#b.txt", "a?b.txt", "a%b.txt"]


def _expected_path(key: str, bucket: str = BUCKET) -> str:
    """路径式寻址下应签名、应请求的 path（单次 RFC3986 编码，保留 /）。"""
    return f"/{bucket}/" + quote(key.lstrip("/"), safe="/-_.~")


class FakeStream:
    def __init__(self, body: bytes = BODY, status: int = 200):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self, size: int = 65536):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]


class FakeResponse:
    def __init__(self, text: str, status: int = 200):
        self.status_code = status
        self.text = text
        self.headers = {}


class FakeClient:
    """记录每次请求 URL，绝不联网。"""

    def __init__(self, get_responses=None):
        self.calls = []
        self.stream_urls = []
        self._get_responses = list(get_responses or [])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, headers=None, **kwargs):
        self.calls.append({"method": "GET", "url": url})
        return self._get_responses.pop(0)

    def stream(self, method, url, headers=None, **kwargs):
        self.calls.append({"method": method, "url": url})
        self.stream_urls.append(url)
        return FakeStream()


@contextlib.contextmanager
def _patched(module, client):
    """替换 make_client，并记录真正传给签名的 path。"""
    original_client = module.make_client
    original_sign = module.s3v4.sign
    signed_paths: list[str] = []

    def recording_sign(*args, **kwargs):
        signed_paths.append(kwargs.get("path"))
        return original_sign(*args, **kwargs)

    module.make_client = lambda *args, **kwargs: client
    module.s3v4.sign = recording_sign
    try:
        yield signed_paths
    finally:
        module.make_client = original_client
        module.s3v4.sign = original_sign


def _download_object(key: str, addressing: str | None = None):
    data = dict(DATA)
    if addressing:
        data["addressing"] = addressing
    client = FakeClient()
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.bin")
        with _patched(S3, client) as signed_paths:
            result = S3.run_action(
                "download_object",
                {"bucket": BUCKET, "key": key, "path": target},
                data,
            )
        body = Path(target).read_bytes() if os.path.exists(target) else b""
    return result, client, signed_paths, body


def _assert_httpx_matches(url: str, signed_path: str) -> bytes:
    """httpx 实际请求的 raw_path 必须与签名 path 一致，且不二次编码。"""
    request = httpx.Request("GET", url)
    raw = request.url.raw_path
    assert raw == signed_path.encode("utf-8"), (url, raw, signed_path)
    assert unquote(raw.decode("utf-8")) == unquote(signed_path), (url, raw, signed_path)
    return raw


# ── download_object：签名 path == httpx raw_path ─────────────

def test_tricky_keys_signed_path_matches_httpx_raw_path():
    for key in TRICKY_KEYS:
        result, client, signed_paths, body = _download_object(key)
        assert result["ok"] is True, (key, result)
        expected = _expected_path(key)
        assert signed_paths == [expected], (key, signed_paths)
        raw = _assert_httpx_matches(client.stream_urls[0], expected)
        # # / ? 必须留在 path 内，不能被当成 fragment / query
        parsed = httpx.URL(client.stream_urls[0])
        assert not parsed.query, (key, parsed.query)
        assert not parsed.fragment, (key, parsed.fragment)
        # 只编码一次：中文等不应出现 %25 双重编码
        assert "%25%25" not in raw.decode("utf-8"), (key, raw)
        assert body == BODY, key


def test_percent_key_is_encoded_once():
    result, client, signed_paths, _ = _download_object("a%b.txt")
    assert result["ok"] is True, result
    assert signed_paths == ["/b1/a%25b.txt"], signed_paths
    raw = _assert_httpx_matches(client.stream_urls[0], "/b1/a%25b.txt")
    assert unquote(raw.decode("utf-8")) == "/b1/a%b.txt"


def test_whitespace_key_and_list_raw_key_preserved():
    """Round 72：对象 key 首尾空白是字面量，列表与下载都不能裁剪。"""
    result, client, signed_paths, body = _download_object(" a.txt ")
    assert result["ok"] is True, result
    assert signed_paths == ["/b1/%20a.txt%20"], signed_paths
    raw = _assert_httpx_matches(client.stream_urls[0], "/b1/%20a.txt%20")
    assert b" a.txt " not in raw
    assert body == BODY

    # list_objects：<Key> 保留原文（XML 实体仍解码），行 key / fileKey 完全等于原文
    xml = ("<ListBucketResult><IsTruncated>false</IsTruncated>"
           "<Contents><Key> a.txt </Key><Size>3</Size></Contents>"
           "<Contents><Key> x&amp;y </Key><Size>3</Size></Contents>"
           "</ListBucketResult>")
    list_client = FakeClient([FakeResponse(xml)])
    with _patched(S3, list_client):
        listed = S3.run_action("list_objects", {"bucket": BUCKET}, DATA)
    assert listed["ok"] is True, listed
    rows = listed["rows"]
    assert [row["key"] for row in rows] == [" a.txt ", " x&y "], rows
    assert [row["fileKey"] for row in rows] == [" a.txt ", " x&y "], rows


def test_whitespace_prefix_not_stripped_in_requests():
    """list_objects / download_prefix 的 prefix 参数原样进入请求，不裁剪空白。"""
    list_client = FakeClient([FakeResponse(_list_xml([]))])
    with _patched(S3, list_client):
        listed = S3.run_action("list_objects", {"bucket": BUCKET, "prefix": " dir/ "}, DATA)
    assert listed["ok"] is True, listed
    assert "prefix=%20dir%2F%20" in list_client.calls[0]["url"], list_client.calls

    key = " a.txt "
    prefix_client = FakeClient([FakeResponse(_list_xml([key]))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched(S3, prefix_client):
            result = S3.run_action(
                "download_prefix",
                {"bucket": BUCKET, "prefix": " ", "path": target},
                DATA,
            )
        with zipfile.ZipFile(target) as archive:
            names = archive.namelist()
    assert result["ok"] is True, result
    assert "prefix=%20" in prefix_client.calls[0]["url"], prefix_client.calls
    assert names == [" a.txt "], names


def test_empty_key_still_reported_missing():
    client = FakeClient()
    with _patched(S3, client):
        result = S3.run_action(
            "download_object", {"bucket": BUCKET, "key": "", "path": "/tmp/x"}, DATA
        )
    assert result["ok"] is False, result
    assert "缺少对象 Key" in result["error"], result
    assert client.calls == [], client.calls


def test_plain_key_url_unchanged():
    result, client, signed_paths, _ = _download_object("dir/file.txt")
    assert result["ok"] is True, result
    assert signed_paths == ["/b1/dir/file.txt"], signed_paths
    assert httpx.Request("GET", client.stream_urls[0]).url.raw_path == b"/b1/dir/file.txt"


def test_leading_slash_key_is_preserved():
    """对象 key 是字面量：``/dir/file.txt`` 与 ``dir/file.txt`` 是不同对象，前导 / 保留。"""
    result, client, signed_paths, _ = _download_object("/dir/file.txt")
    assert result["ok"] is True, result
    # _quote_key 保留前导 /，_target 再补一个路径分隔符 → 字面量 key 原样进入 path
    assert signed_paths == ["/b1//dir/file.txt"], signed_paths
    assert S3._quote_key("/dir/file.txt") != S3._quote_key("dir/file.txt")
    assert S3._quote_key("/a/b.txt") == "/a/b.txt"
    _assert_httpx_matches(client.stream_urls[0], "/b1//dir/file.txt")


# ── 独立 . / .. 路径段：点必须编码，禁止 httpx 做 dot-segment 归一化 ──

DOT_SEGMENT_KEYS = [
    ("a/../b.txt", "/b1/a/%2E%2E/b.txt"),
    ("a/./b.txt", "/b1/a/%2E/b.txt"),
    ("..", "/b1/%2E%2E"),
]


def test_dot_segment_keys_are_percent_encoded():
    """key 含独立 ``.`` / ``..`` 段时，签名 path 与 httpx raw_path 一致且不被折叠。"""
    for key, expected in DOT_SEGMENT_KEYS:
        result, client, signed_paths, body = _download_object(key)
        assert result["ok"] is True, (key, result)
        assert signed_paths == [expected], (key, signed_paths)
        raw = _assert_httpx_matches(client.stream_urls[0], expected)
        # 关键：raw_path 里仍是 %2E，而不是被规范化成 /b1/b.txt 之类
        assert b"%2E" in raw, (key, raw)
        assert raw == expected.encode("utf-8"), (key, raw, expected)
        assert body == BODY, key


def test_dot_substring_in_filename_is_unchanged():
    """文件名中的 ``..`` 子串（a..b.txt）不是独立段，行为保持不变。"""
    result, client, signed_paths, _ = _download_object("a..b.txt")
    assert result["ok"] is True, result
    assert signed_paths == ["/b1/a..b.txt"], signed_paths
    raw = _assert_httpx_matches(client.stream_urls[0], "/b1/a..b.txt")
    assert raw == b"/b1/a..b.txt", raw


def test_plain_key_segments_stay_unchanged():
    """普通多级 key 逐段编码后与整串编码结果一致，不引入额外转义。"""
    result, client, signed_paths, _ = _download_object("dir/sub/file.txt")
    assert result["ok"] is True, result
    assert signed_paths == ["/b1/dir/sub/file.txt"], signed_paths
    assert httpx.Request("GET", client.stream_urls[0]).url.raw_path == b"/b1/dir/sub/file.txt"


def test_virtual_addressing_encodes_key():
    key = "a b/中文#?.txt"
    result, client, signed_paths, _ = _download_object(key, addressing="virtual")
    assert result["ok"] is True, result
    expected = "/" + quote(key, safe="/-_.~")
    assert signed_paths == [expected], signed_paths
    assert client.stream_urls[0].startswith("https://b1.s3.example.com/"), client.stream_urls[0]
    _assert_httpx_matches(client.stream_urls[0], expected)


# ── download_prefix：每个对象的下载 URL 也要一致 ─────────────

def _list_xml(keys: list[str]) -> str:
    contents = "".join(
        f"<Contents><Key>{key}</Key><Size>{len(BODY)}</Size></Contents>" for key in keys
    )
    return (f"<ListBucketResult><IsTruncated>false</IsTruncated>{contents}"
            "</ListBucketResult>")


def test_download_prefix_encodes_object_keys():
    key = "dir/a b#c?.txt"
    client = FakeClient([FakeResponse(_list_xml([key]))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched(S3, client) as signed_paths:
            result = S3.run_action(
                "download_prefix",
                {"bucket": BUCKET, "prefix": "dir/", "path": target},
                DATA,
            )
        expected = _expected_path(key)
        assert result["ok"] is True, result
        # 列表请求签的是桶根，对象下载请求签的是编码后的 key 路径
        assert "/b1/" in signed_paths, signed_paths
        assert expected in signed_paths, signed_paths
        _assert_httpx_matches(client.stream_urls[0], expected)
        with zipfile.ZipFile(target) as archive:
            assert archive.namelist() == ["a b#c?.txt"]


def test_download_prefix_all_unsafe_keys_reports_clear_error():
    """所有对象都被 zip-slip 防护跳过时返回明确错误，而非 RuntimeError 泛化文案。"""
    keys = ["dir/../evil.txt", "dir/a/./b.txt"]
    client = FakeClient([FakeResponse(_list_xml(keys))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched(S3, client):
            result = S3.run_action(
                "download_prefix",
                {"bucket": BUCKET, "prefix": "dir/", "path": target},
                DATA,
            )
        left = sorted(os.listdir(tmpdir))
    assert result["ok"] is False, result
    assert "没有可安全写入的对象" in result["error"], result
    assert "RuntimeError" not in result["error"], result
    assert left == [], left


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
