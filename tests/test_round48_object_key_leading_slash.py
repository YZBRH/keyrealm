"""Round 48：对象 key 前导 ``/`` 必须字面量保留（离线，不联网）。

背景：S3 / OSS / COS 的对象 key 是**字面量**，``/a/b.txt`` 与 ``a/b.txt`` 是两个
不同对象。此前 ``plugins/storage/s3`` 与 ``plugins/storage/anon`` 的 ``_quote_key``
用 ``key.lstrip("/")`` 把前导斜杠剥掉，导致这两个 key 的下载请求 URL 完全相同，
数据落到错误对象（或 404）。云厂商插件（aws / aliyun / huaweicloud / tencentcloud）
的 ``_quote_key`` 保留前导 ``/``，本测试断言 storage 两插件与之一致。

同时回归：``.`` / ``..`` 段、反斜杠、空段等既有安全性不被新逻辑破坏。

运行：.venv/bin/python tests/test_round48_object_key_leading_slash.py
"""
import contextlib
import importlib.util
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "storage"))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S3 = _load("r48_s3", "plugins/storage/s3/plugin.py")
ANON = _load("r48_anon", "plugins/storage/anon/plugin.py")

DATA = {"endpoint": "https://s3.example.com", "access_key": "AK", "secret_key": "SK"}
BUCKET = "b1"
BASE = "https://s3.example.com/bucket"
BODY = b"payload"


# ── 测试替身 ────────────────────────────────────────────

class FakeStream:
    def __init__(self, body: bytes = BODY, status: int = 200):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def iter_bytes(self, size: int = 65536):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]


class FakeResponse:
    def __init__(self, text: str, status: int = 200):
        self.status_code = status
        self.text = text
        self.headers = {}


class FakeClient:
    """记录请求 URL；绝不联网。"""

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
def _patched_sign(module):
    original = module.s3v4.sign
    signed_paths: list[str] = []

    def recording_sign(*args, **kwargs):
        signed_paths.append(kwargs.get("path"))
        return original(*args, **kwargs)

    module.s3v4.sign = recording_sign
    try:
        yield signed_paths
    finally:
        module.s3v4.sign = original


@contextlib.contextmanager
def _patched_client(module, client):
    original = module.make_client
    module.make_client = lambda *a, **k: client
    try:
        yield
    finally:
        module.make_client = original


def _enc_segment(segment: str) -> str:
    if segment in (".", ".."):
        return segment.replace(".", "%2E")
    return quote(segment, safe="-_.~")


def _enc(key: str) -> str:
    return "/".join(_enc_segment(seg) for seg in key.split("/"))


def _raw_path(url: str) -> str:
    return httpx.Request("GET", url).url.raw_path.decode("utf-8")


def _list_xml(keys):
    contents = "".join(
        f"<Contents><Key>{key}</Key><Size>{len(BODY)}</Size></Contents>" for key in keys
    )
    return (f"<ListBucketResult><IsTruncated>false</IsTruncated>{contents}"
            "</ListBucketResult>")


def _s3_download(key):
    client = FakeClient()
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.bin")
        with _patched_client(S3, client), _patched_sign(S3) as signed_paths:
            result = S3.run_action(
                "download_object", {"bucket": BUCKET, "key": key, "path": target}, DATA
            )
        saved = Path(target).read_bytes() if os.path.exists(target) else b""
    return result, client, signed_paths, saved


def _anon_download(key):
    client = FakeClient()
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.bin")
        with _patched_client(ANON, client):
            result = ANON._run_download_object(
                BASE, {}, {"key": key, "path": target}
            )
        saved = Path(target).read_bytes() if os.path.exists(target) else b""
    return result, client, saved


# ── 1. _quote_key 保留前导 / ─────────────────────────────

def test_quote_key_preserves_leading_slash():
    for module in (S3, ANON):
        assert module._quote_key("/a/b.txt") == "/a/b.txt", module.__name__
        assert module._quote_key("/a/b.txt") != module._quote_key("a/b.txt"), module.__name__
        # 普通 key 行为不变
        assert module._quote_key("a/b.txt") == "a/b.txt", module.__name__


def test_quote_key_encodes_tricky_chars_without_double_encoding():
    key = "/a b/中%文.txt"
    expected = _enc(key)
    assert expected.startswith("/a%20b/"), expected
    assert "%E4%B8%AD" in expected  # 中文
    assert "%25" in expected        # % 只编码一次
    assert "%2525" not in expected
    for module in (S3, ANON):
        assert module._quote_key(key) == expected, module.__name__


# ── 2. 实际下载 URL 字面量保留 key ───────────────────────

def test_s3_download_url_preserves_leading_slash():
    result, client, signed_paths, saved = _s3_download("/a/b.txt")
    assert result["ok"] is True, result
    assert saved == BODY
    expected_path = f"/{BUCKET}//a/b.txt"
    assert signed_paths == [expected_path], signed_paths
    assert client.stream_urls[0] == f"https://s3.example.com{expected_path}", client.stream_urls
    assert _raw_path(client.stream_urls[0]) == expected_path
    # 与无前导 / 的 key 产生不同 URL
    result2, client2, _, _ = _s3_download("a/b.txt")
    assert result2["ok"] is True, result2
    assert client2.stream_urls[0] != client.stream_urls[0]


def test_s3_plain_key_url_unchanged():
    result, client, signed_paths, _ = _s3_download("dir/file.txt")
    assert result["ok"] is True, result
    assert signed_paths == [f"/{BUCKET}/dir/file.txt"], signed_paths
    assert client.stream_urls[0] == f"https://s3.example.com/{BUCKET}/dir/file.txt"


def test_anon_download_url_preserves_leading_slash():
    result, client, saved = _anon_download("/a/b.txt")
    assert result["ok"] is True, result
    assert saved == BODY
    assert client.stream_urls[0] == BASE + "//a/b.txt", client.stream_urls
    assert _raw_path(client.stream_urls[0]) == "/bucket//a/b.txt"
    result2, client2, _ = _anon_download("a/b.txt")
    assert result2["ok"] is True, result2
    assert client2.stream_urls[0] != client.stream_urls[0]


def test_anon_plain_key_url_unchanged():
    result, client, _ = _anon_download("dir/file.txt")
    assert result["ok"] is True, result
    assert client.stream_urls[0] == BASE + "/dir/file.txt", client.stream_urls


# ── 3. download_prefix：列表返回带前导 / 的 key，下载 URL 保留之 ──

def test_s3_download_prefix_preserves_leading_slash_key():
    client = FakeClient([FakeResponse(_list_xml(["/a/b.txt"]))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched_client(S3, client), _patched_sign(S3) as signed_paths:
            result = S3.run_action(
                "download_prefix",
                {"bucket": BUCKET, "prefix": "/", "path": target},
                DATA,
            )
        names = zipfile.ZipFile(target).namelist() if os.path.exists(target) else []
    assert result["ok"] is True, result
    assert f"/{BUCKET}//a/b.txt" in signed_paths, signed_paths
    assert names == ["a/b.txt"], names
    download_url = [u for u in client.stream_urls if u.endswith("/a/b.txt")]
    assert download_url and download_url[0].endswith(f"/{BUCKET}//a/b.txt"), client.stream_urls


def test_anon_download_prefix_preserves_leading_slash_key():
    client = FakeClient([FakeResponse(_list_xml(["/a/b.txt"]))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched_client(ANON, client):
            result = ANON._run_download_prefix(
                BASE, {}, {"prefix": "/", "path": target}
            )
        names = zipfile.ZipFile(target).namelist() if os.path.exists(target) else []
    assert result["ok"] is True, result
    assert BASE + "//a/b.txt" in client.stream_urls, client.stream_urls
    assert names == ["a/b.txt"], names


def test_zip_entry_name_root_prefix_and_empty_segments():
    """根前缀只去掉一层前导斜杠；连续空段必须拒绝，避免 zip 条目重名。"""
    for module in (S3, ANON):
        assert module._zip_entry_name("/a", "/") == "a", module.__name__
        assert module._zip_entry_name("/a/b.txt", "/") == "a/b.txt", module.__name__
        assert module._zip_entry_name("//a", "/") is None, module.__name__
        assert module._zip_entry_name("/a", "") is None, module.__name__
        assert module._zip_entry_name("a//b", "") is None, module.__name__
        assert module._zip_entry_name("dir//dup.txt", "dir") is None, module.__name__
        assert module._zip_entry_name("dir///a.txt", "dir") is None, module.__name__


def test_zip_entry_name_rejects_backslash_keys():
    """反斜杠 key 不再归一化，直接拒绝，避免与 / 分隔 key 在 zip 里重名。"""
    for module in (S3, ANON):
        assert module._zip_entry_name("a\\b.txt", "") is None, module.__name__
        assert module._zip_entry_name("a/b.txt", "") == "a/b.txt", module.__name__
        assert module._zip_entry_name("/a\\b.txt", "/") is None, module.__name__
        assert module._zip_entry_name("dir\\a.txt", "dir") is None, module.__name__


def test_download_prefix_skips_backslash_keys_s3_and_anon():
    keys = ["dir/a\\b.txt", "dir/a/b.txt", "dir/sub\\file.txt"]
    client = FakeClient([FakeResponse(_list_xml(keys))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched_client(S3, client), _patched_sign(S3):
            result = S3.run_action(
                "download_prefix",
                {"bucket": BUCKET, "prefix": "dir/", "path": target},
                DATA,
            )
        names = zipfile.ZipFile(target).namelist() if os.path.exists(target) else []
    assert result["ok"] is True, result
    assert names == ["a/b.txt"], names
    assert "跳过 2 个" in result["output"], result["output"]

    client = FakeClient([FakeResponse(_list_xml(keys))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched_client(ANON, client):
            result = ANON._run_download_prefix(
                BASE, {}, {"prefix": "dir/", "path": target}
            )
        names = zipfile.ZipFile(target).namelist() if os.path.exists(target) else []
    assert result["ok"] is True, result
    assert names == ["a/b.txt"], names
    assert "跳过 2 个" in result["output"], result["output"]


def test_s3_download_prefix_without_trailing_slash_matches_whole_segment():
    """前缀 ``dir``（无尾 /）只去掉 ``dir/`` 段，不能把 ``dirty/...`` 截成 ``ty/...``。"""
    client = FakeClient([FakeResponse(_list_xml(["dir/a.txt", "dirty/b.txt"]))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched_client(S3, client), _patched_sign(S3):
            result = S3.run_action(
                "download_prefix",
                {"bucket": BUCKET, "prefix": "dir", "path": target},
                DATA,
            )
        names = sorted(zipfile.ZipFile(target).namelist()) if os.path.exists(target) else []
    assert result["ok"] is True, result
    assert names == ["a.txt", "dirty/b.txt"], names


def test_anon_download_prefix_without_trailing_slash_matches_whole_segment():
    client = FakeClient([FakeResponse(_list_xml(["dir/a.txt", "dirty/b.txt"]))])
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched_client(ANON, client):
            result = ANON._run_download_prefix(
                BASE, {}, {"prefix": "dir", "path": target}
            )
        names = sorted(zipfile.ZipFile(target).namelist()) if os.path.exists(target) else []
    assert result["ok"] is True, result
    assert names == ["a.txt", "dirty/b.txt"], names


# ── 4. 既有安全性不回归 ─────────────────────────────────

def test_dot_segments_still_encoded_for_both():
    for module in (S3, ANON):
        assert module._quote_key("a/../b.txt") == "a/%2E%2E/b.txt", module.__name__
        assert module._quote_key("a/./b.txt") == "a/%2E/b.txt", module.__name__
        assert module._quote_key("..") == "%2E%2E", module.__name__
        # 前导 / 与 .. 组合：点仍被编码，无法穿越
        assert module._quote_key("/../a") == "/%2E%2E/a", module.__name__


def test_dot_segment_download_path_not_collapsed():
    result, client, signed_paths, _ = _s3_download("a/../b.txt")
    assert result["ok"] is True, result
    assert signed_paths == [f"/{BUCKET}/a/%2E%2E/b.txt"], signed_paths
    assert _raw_path(client.stream_urls[0]) == f"/{BUCKET}/a/%2E%2E/b.txt"
    assert b"%2E" in httpx.Request("GET", client.stream_urls[0]).url.raw_path

    result2, client2, _ = _anon_download("a/../b.txt")
    assert result2["ok"] is True, result2
    assert _raw_path(client2.stream_urls[0]) == "/bucket/a/%2E%2E/b.txt"


def test_backslash_and_empty_segment_rules_unchanged():
    for module in (S3, ANON):
        # 反斜杠段内编码为 %5C
        assert module._quote_key("a\\b.txt") == "a%5Cb.txt", module.__name__
        # 内部空段保持为空（不折叠、不穿越）
        assert module._quote_key("a//b.txt") == "a//b.txt", module.__name__
        # 普通段内的 .. 子串不受影响
        assert module._quote_key("a..b.txt") == "a..b.txt", module.__name__


def test_leading_slash_with_dotdot_does_not_traverse():
    # /../a 编码后是 //%2E%2E/a：httpx 不会把 %2E%2E 当 dot-segment 折叠
    result, client, signed_paths, _ = _s3_download("/../a")
    assert result["ok"] is True, result
    assert signed_paths == [f"/{BUCKET}//%2E%2E/a"], signed_paths
    raw = _raw_path(client.stream_urls[0])
    assert raw == f"/{BUCKET}//%2E%2E/a", raw
    assert "/a" == raw.replace(f"/{BUCKET}//%2E%2E", "")  # 没有被折叠成 /b1/a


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
