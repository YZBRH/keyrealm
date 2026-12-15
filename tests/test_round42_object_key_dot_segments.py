"""Round 42：匿名桶 / 云厂商对象 key 的 ``.`` ``..`` 段编码回归（离线，不联网）。

背景与 ``tests/test_s3_object_key_encoding.py`` 相同：对象 key 里的独立路径段
``.`` / ``..`` 若原样拼进 URL，httpx（及中间层）会把 ``a/../b`` 折叠成 ``/b``，
导致请求落到别的对象，或让签名用的 path 与实际请求的 ``raw_path`` 不一致。

本测试断言：
- 匿名桶（plugins/storage/anon）的 ``_object_url`` 及 download / write_probe 请求路径；
- AWS / 华为 / 腾讯：签名用的规范路径与 ``httpx.Request(...).url.raw_path`` 逐字节一致；
- 阿里云 OSS V1：官方 SDK 用**原始 key** 做 CanonicalizedResource，故断言请求
  ``raw_path`` 百分号解码后与签名用的原始 key 路径一致，且 ``%2E`` 不被归一化；
- 普通 key、文件名含 ``..`` 子串（``a..b.txt``）行为保持不变。

运行：.venv/bin/python tests/test_round42_object_key_dot_segments.py
"""
import contextlib
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "storage"))
sys.path.insert(0, str(ROOT / "plugins" / "cloud"))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ANON = _load("r42_anon", "plugins/storage/anon/plugin.py")
AWS = _load("r42_aws", "plugins/cloud/aws/plugin.py")
ALIYUN = _load("r42_aliyun", "plugins/cloud/aliyun/plugin.py")
HUAWEI = _load("r42_huawei", "plugins/cloud/huaweicloud/plugin.py")
TENCENT = _load("r42_tencent", "plugins/cloud/tencentcloud/plugin.py")

BODY = b"payload"
DOT_KEYS = ["a/../b.txt", "a/./b.txt", ".."]
BUCKET = "bucket01"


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
    def __init__(self, text: str = "", status: int = 200):
        self.status_code = status
        self.text = text
        self.headers = {}


class FakeClient:
    """记录每次请求 URL / 方法，绝不联网。"""

    def __init__(self, get_responses=None, request_responses=None):
        self.calls = []
        self.stream_urls = []
        self._get_responses = list(get_responses or [])
        self._request_responses = list(request_responses or [])

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, headers=None, **kwargs):
        self.calls.append({"method": "GET", "url": url})
        return self._get_responses.pop(0)

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url})
        if self._request_responses:
            return self._request_responses.pop(0)
        return FakeResponse(status=403)

    def stream(self, method, url, headers=None, **kwargs):
        self.calls.append({"method": method, "url": url})
        self.stream_urls.append(url)
        return FakeStream()


@contextlib.contextmanager
def _patched_client(module, client):
    original = module.make_client
    module.make_client = lambda *a, **k: client
    try:
        yield
    finally:
        module.make_client = original


def _raw_path(url: str) -> str:
    return httpx.Request("GET", url).url.raw_path.decode("utf-8")


# ── 匿名桶 ──────────────────────────────────────────────

def test_anon_object_url_encodes_dot_segments():
    base = "https://s3.example.com/bucket"
    expected = {
        "a/../b.txt": "/bucket/a/%2E%2E/b.txt",
        "a/./b.txt": "/bucket/a/%2E/b.txt",
        "..": "/bucket/%2E%2E",
    }
    for key, want in expected.items():
        url = ANON._object_url(base, key)
        raw = _raw_path(url)
        assert raw == want, (key, raw, want)
        assert unquote(raw) == f"/bucket/{key}", (key, raw)


def test_anon_plain_and_dot_substring_keys_unchanged():
    base = "https://s3.example.com/bucket"
    assert _raw_path(ANON._object_url(base, "dir/file.txt")) == "/bucket/dir/file.txt"
    assert _raw_path(ANON._object_url(base, "a..b.txt")) == "/bucket/a..b.txt"
    assert ANON._quote_key("a%b.txt") == "a%25b.txt"      # 只编码一次


def test_anon_download_object_request_path():
    key = "a/../b.txt"
    client = FakeClient()
    with tempfile.TemporaryDirectory() as tmpdir, _patched_client(ANON, client):
        target = os.path.join(tmpdir, "out.bin")
        result = ANON._run_download_object(
            "https://s3.example.com/bucket", {}, {"key": key, "path": target}
        )
        saved = Path(target).read_bytes() if os.path.exists(target) else b""
    assert result["ok"] is True, result
    assert saved == BODY
    raw = _raw_path(client.stream_urls[0])
    assert raw == "/bucket/a/%2E%2E/b.txt", raw


def test_anon_write_probe_request_path():
    client = FakeClient()
    with _patched_client(ANON, client):
        ANON._run_write_probe(
            "https://s3.example.com/bucket", {}, {"prefix": "a/../x"}
        )
    raw = _raw_path(client.calls[0]["url"])
    assert raw.startswith("/bucket/a/%2E%2E/x/.keyrealm-write-probe-"), raw
    assert client.calls[0]["method"] == "PUT"


def test_anon_write_probe_prefix_slash_normalization():
    """前缀尾斜杠不生成空段；前导 / 与中间连续斜杠保持字面。"""
    cases = (
        ("probes/", "/bucket/probes/"),
        ("/", "/bucket/"),
        ("probes//", "/bucket/probes/"),
        ("/probes/", "/bucket//probes/"),
        ("a//b/", "/bucket/a//b/"),
    )
    for prefix, url_prefix in cases:
        put_resp = FakeResponse(status=200, text="")
        put_resp.headers = {"ETag": '"x"'}
        client = FakeClient(request_responses=[
            put_resp, FakeResponse(status=204, text="")])
        with _patched_client(ANON, client):
            result = ANON._run_write_probe(
                "https://s3.example.com/bucket", {}, {"prefix": prefix})
        assert result["ok"] is True, (prefix, result)
        put_raw = _raw_path(client.calls[0]["url"])
        delete_raw = _raw_path(client.calls[1]["url"])
        assert put_raw.startswith(url_prefix + ".keyrealm-write-probe-"), (
            prefix, put_raw)
        assert put_raw == delete_raw, (prefix, put_raw, delete_raw)
        probe_key = put_raw[len("/bucket/"):]
        assert f"探针键：{probe_key}" in result["output"], (prefix, result)
        assert "//.keyrealm-write-probe-" not in put_raw, (prefix, put_raw)


def test_anon_download_prefix_all_unsafe_keys_reports_clear_error():
    """所有对象都因路径不安全被跳过时，返回明确错误而不是泛化的打包失败。"""
    keys = ["dir/../evil.txt", "dir/a/./b.txt"]
    client = FakeClient([FakeResponse(_list_xml(keys))])
    with tempfile.TemporaryDirectory() as tmpdir, _patched_client(ANON, client):
        target = os.path.join(tmpdir, "out.zip")
        result = ANON._run_download_prefix(
            "https://s3.example.com/bucket", {},
            {"prefix": "dir/", "path": target},
        )
        left = sorted(os.listdir(tmpdir))
    assert result["ok"] is False, result
    assert "没有可安全写入的对象" in result["error"], result
    assert "RuntimeError" not in result["error"], result
    assert left == [], left


# ── AWS ─────────────────────────────────────────────────

def _aws_url(path: str) -> str:
    return f"https://{BUCKET}.s3.us-east-1.amazonaws.com{path}"


def test_aws_object_path_matches_httpx_raw_path():
    expected = {
        "a/../b.txt": "/a/%2E%2E/b.txt",
        "a/./b.txt": "/a/%2E/b.txt",
        "..": "/%2E%2E",
    }
    for key, want in expected.items():
        path = AWS._object_path(key)
        assert path == want, (key, path)
        assert _raw_path(_aws_url(path)) == want, (key, path)


def test_aws_plain_and_dot_substring_keys_unchanged():
    assert AWS._object_path("dir/file.txt") == "/dir/file.txt"
    assert _raw_path(_aws_url(AWS._object_path("a..b.txt"))) == "/a..b.txt"


def test_aws_download_object_signed_path_is_raw_path():
    key = "a/../b.txt"
    client = FakeClient()
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.bin")
        with _patched_client(AWS, client):
            result = AWS.run_action(
                "download_object",
                {"bucket": BUCKET, "region": "us-east-1", "key": key, "path": target},
                {"access_key_id": "AK", "secret_access_key": "SK"},
            )
        saved = Path(target).read_bytes() if os.path.exists(target) else b""
    assert result["ok"] is True, result
    assert saved == BODY
    assert _raw_path(client.stream_urls[0]) == AWS._object_path(key)


def _list_xml(keys):
    contents = "".join(
        f"<Contents><Key>{key}</Key><Size>{len(BODY)}</Size></Contents>" for key in keys
    )
    return (f"<ListBucketResult><IsTruncated>false</IsTruncated>{contents}"
            "</ListBucketResult>")


def test_aws_download_prefix_encodes_object_keys():
    key = "dir/a/../b.txt"
    client = FakeClient([FakeResponse(_list_xml([key]))])
    with tempfile.TemporaryDirectory() as tmpdir, _patched_client(AWS, client):
        target = os.path.join(tmpdir, "out.zip")
        AWS.run_action(
            "download_prefix",
            {"bucket": BUCKET, "region": "us-east-1", "prefix": "dir/", "path": target},
            {"access_key_id": "AK", "secret_access_key": "SK"},
        )
    assert client.stream_urls, client.calls
    assert _raw_path(client.stream_urls[0]) == "/dir/a/%2E%2E/b.txt"


def test_aws_download_prefix_all_unsafe_keys_reports_clear_error():
    """所有对象都被 zip-slip 防护跳过时返回明确错误，而非 RuntimeError 泛化文案。"""
    keys = ["dir/../evil.txt", "dir/a/./b.txt"]
    client = FakeClient([FakeResponse(_list_xml(keys))])
    with tempfile.TemporaryDirectory() as tmpdir, _patched_client(AWS, client):
        target = os.path.join(tmpdir, "out.zip")
        result = AWS.run_action(
            "download_prefix",
            {"bucket": BUCKET, "region": "us-east-1", "prefix": "dir/", "path": target},
            {"access_key_id": "AK", "secret_access_key": "SK"},
        )
        left = sorted(os.listdir(tmpdir))
    assert result["ok"] is False, result
    assert "没有可安全写入的对象" in result["error"], result
    assert "RuntimeError" not in result["error"], result
    assert left == [], left


# ── 阿里云 OSS（V1 用原始 key 签名）──────────────────────

def test_aliyun_quote_key_and_url():
    expected = {
        "a/../b.txt": "a/%2E%2E/b.txt",
        "a/./b.txt": "a/%2E/b.txt",
        "..": "%2E%2E",
    }
    for key, want in expected.items():
        assert ALIYUN._quote_key(key) == want, key
        url = f"https://{BUCKET}.oss-cn-hangzhou.aliyuncs.com/{ALIYUN._quote_key(key)}"
        raw = _raw_path(url)
        assert raw == f"/{want}", (key, raw)
        # 解码后与签名用的原始 key 路径一致（OSS 服务端按解码后的 key 比对）
        assert unquote(raw) == f"/{key}", (key, raw)


def test_aliyun_plain_and_dot_substring_keys_unchanged():
    assert ALIYUN._quote_key("dir/file.txt") == "dir/file.txt"
    assert ALIYUN._quote_key("a..b.txt") == "a..b.txt"


def test_aliyun_download_object_url_and_canonical_resource():
    key = "a/../b.txt"
    captured = {}
    client = FakeClient()
    original = ALIYUN._oss_auth_headers

    def recording(ak, sk, resource):
        captured["resource"] = resource
        return {}

    ALIYUN._oss_auth_headers = recording
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.bin")
            with _patched_client(ALIYUN, client):
                result = ALIYUN._run_download_object(
                    "AK", "SK",
                    {"bucket": BUCKET, "endpoint": "oss-cn-hangzhou.aliyuncs.com",
                     "key": key, "path": target},
                )
            saved = Path(target).read_bytes() if os.path.exists(target) else b""
    finally:
        ALIYUN._oss_auth_headers = original
    assert result["ok"] is True, result
    assert saved == BODY
    raw = _raw_path(client.stream_urls[0])
    assert raw == "/a/%2E%2E/b.txt", raw
    # 签名 canonical resource 用原始 key；解码后的请求路径与其一致
    assert captured["resource"] == f"/{BUCKET}/{key}", captured
    assert f"/{BUCKET}" + unquote(raw) == captured["resource"], (raw, captured)


# ── 华为 OBS（CanonicalURI == URL path）──────────────────

def test_huawei_quote_key_and_url():
    expected = {
        "a/../b.txt": "/a/%2E%2E/b.txt",
        "a/./b.txt": "/a/%2E/b.txt",
        "..": "/%2E%2E",
    }
    for key, want in expected.items():
        suffix = "/" + HUAWEI._quote_key(key)
        assert suffix == want, (key, suffix)
        host, root = HUAWEI._bucket_targets(BUCKET, "cn-north-4", suffix)[0]
        raw = _raw_path(f"https://{host}{root}")
        assert raw == want, (key, raw, root)


def test_huawei_plain_and_dot_substring_keys_unchanged():
    assert HUAWEI._quote_key("dir/file.txt") == "dir/file.txt"
    assert HUAWEI._quote_key("a..b.txt") == "a..b.txt"


def test_huawei_download_object_passes_encoded_suffix():
    key = "a/../b.txt"
    captured = {}

    def fake_open(client, bucket, region, ak, sk, params=None, timeout=None, suffix=""):
        captured["suffix"] = suffix
        return FakeStream(), ""

    original = HUAWEI._open_bucket_get
    HUAWEI._open_bucket_get = fake_open
    try:
        with tempfile.TemporaryDirectory() as tmpdir, _patched_client(HUAWEI, FakeClient()):
            target = os.path.join(tmpdir, "out.bin")
            result = HUAWEI._run_download_object(
                "AK", "SK",
                {"bucket": BUCKET, "region": "cn-north-4", "key": key, "path": target},
                "cn-north-4",
            )
            saved = Path(target).read_bytes() if os.path.exists(target) else b""
    finally:
        HUAWEI._open_bucket_get = original
    assert result["ok"] is True, result
    assert saved == BODY
    assert captured["suffix"] == "/a/%2E%2E/b.txt", captured
    host, root = HUAWEI._bucket_targets(BUCKET, "cn-north-4", captured["suffix"])[0]
    assert _raw_path(f"https://{host}{root}") == captured["suffix"]


# ── 腾讯 COS（签名 uri_pathname == URL path）────────────

def test_tencent_object_path_matches_httpx_raw_path():
    expected = {
        "a/../b.txt": "/a/%2E%2E/b.txt",
        "a/./b.txt": "/a/%2E/b.txt",
        "..": "/%2E%2E",
    }
    for key, want in expected.items():
        path = TENCENT._cos_object_path(key)
        assert path == want, (key, path)
        raw = _raw_path(f"https://{BUCKET}.cos.ap-guangzhou.myqcloud.com{path}")
        assert raw == want, (key, raw)


def test_tencent_plain_and_dot_substring_keys_unchanged():
    assert TENCENT._cos_object_path("dir/file.txt") == "/dir/file.txt"
    assert TENCENT._cos_object_path("a..b.txt") == "/a..b.txt"


def test_tencent_download_object_signed_path_is_raw_path():
    key = "a/../b.txt"
    client = FakeClient()
    with tempfile.TemporaryDirectory() as tmpdir, _patched_client(TENCENT, client):
        target = os.path.join(tmpdir, "out.bin")
        result = TENCENT._run_download_object(
            "AK", "SK",
            {"bucket": f"{BUCKET}-1250000000", "region": "ap-guangzhou",
             "key": key, "path": target},
        )
        saved = Path(target).read_bytes() if os.path.exists(target) else b""
    assert result["ok"] is True, result
    assert saved == BODY
    assert _raw_path(client.stream_urls[0]) == TENCENT._cos_object_path(key)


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
