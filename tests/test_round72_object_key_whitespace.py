"""Round 72：对象 key 首尾空白是字面量（离线，不联网）。

背景：对象存储的 key 允许首尾空格（`` a.txt `` 与 ``a.txt`` 是两个对象）。若 XML
解析或参数读取时 ``.strip()``，列表会显示/下载另一个对象，打包下载也会写出被裁掉
空格的 zip 条目名。

覆盖六个实现（S3 兼容 / 匿名桶 / 阿里云 / AWS / 腾讯云 / 华为云）：
- list_objects 返回 ``<Key> a.txt </Key>`` → 行 key / fileKey 完全等于 `` a.txt ``；
  XML 实体仍解码（``&amp;`` → ``&``）但不裁剪；
- download_object 的 key / list & download_prefix 的 prefix 不裁剪；
- 下载 URL 把空格编码成 ``%20``（``/%20a.txt%20``），不会请求 ``/a.txt``；
- download_prefix 的 zip 条目保留首尾空格；
- 空 key 仍报缺失；普通 key、前导 ``/``、``..`` 段编码、双斜杠 zip 拒绝不回归。

运行：.venv/bin/python tests/test_round72_object_key_whitespace.py
"""
import contextlib
import importlib.util
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import unquote_plus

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


ALIYUN = _load("r72_aliyun", "plugins/cloud/aliyun/plugin.py")
TENCENT = _load("r72_tencent", "plugins/cloud/tencentcloud/plugin.py")
AWS = _load("r72_aws", "plugins/cloud/aws/plugin.py")
HUAWEI = _load("r72_huawei", "plugins/cloud/huaweicloud/plugin.py")
S3 = _load("r72_s3", "plugins/storage/s3/plugin.py")
ANON = _load("r72_anon", "plugins/storage/anon/plugin.py")

ALL_PLUGINS = [S3, ANON, ALIYUN, AWS, TENCENT, HUAWEI]

BUCKET = "bucket01"
TENCENT_BUCKET = "bucket01-1250000000"
BODY = b"payload"
SPACE_KEY = " a.txt "
SPACE_PREFIX = " "

LIST_XML = (
    "<ListBucketResult><IsTruncated>false</IsTruncated>"
    f"<Contents><Key>{SPACE_KEY}</Key><Size>3</Size></Contents>"
    "<Contents><Key> x&amp;y </Key><Size>3</Size></Contents>"
    "</ListBucketResult>"
)


class FakeStream:
    """既像 ListObjects 普通响应（.text），也像可流式读取的下载响应。"""

    def __init__(self, body: bytes, status: int = 200):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Length": str(len(body))}

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", "replace")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def iter_bytes(self, size: int = 65536):
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]


class FakeRequest:
    def __init__(self, method, url, kwargs):
        self.method = method
        self.url = url
        self.kwargs = kwargs


class FakeClient:
    """记录请求 URL / 查询参数，绝不联网。"""

    def __init__(self, list_xml: str = LIST_XML, body: bytes = BODY):
        self._list_xml = list_xml
        self._body = body
        self.calls = []
        self.stream_urls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, headers=None, **kwargs):
        self.calls.append({"method": "GET", "url": url, "params": kwargs.get("params")})
        return FakeStream(self._list_xml.encode("utf-8"))

    def stream(self, method, url, headers=None, **kwargs):
        self.calls.append({"method": method, "url": url, "params": kwargs.get("params")})
        self.stream_urls.append(url)
        return FakeStream(self._body)

    def build_request(self, method, url, **kwargs):
        return FakeRequest(method, url, kwargs)

    def send(self, request, stream=False):
        self.calls.append({
            "method": request.method,
            "url": request.url,
            "params": request.kwargs.get("params"),
        })
        if self._is_list_request(request):
            return FakeStream(self._list_xml.encode("utf-8"))
        self.stream_urls.append(request.url)
        return FakeStream(self._body)

    def _is_list_request(self, request) -> bool:
        params = request.kwargs.get("params") or {}
        return "list-type" in params


@contextlib.contextmanager
def _patched_client(module, client):
    original = module.make_client
    module.make_client = lambda *a, **k: client
    try:
        yield
    finally:
        module.make_client = original


def _list_objects(module, client):
    if module is S3:
        with _patched_client(S3, client):
            return S3.run_action("list_objects", {"bucket": BUCKET}, {
                "endpoint": "https://s3.example.com",
                "access_key": "AK", "secret_key": "SK",
            })
    if module is ANON:
        with _patched_client(ANON, client):
            return ANON._run_list_objects("https://s3.example.com/bucket", {}, {})
    if module is ALIYUN:
        with _patched_client(ALIYUN, client):
            return ALIYUN._run_list_objects("AK", "SK", {
                "bucket": BUCKET, "endpoint": "oss-cn-hangzhou.aliyuncs.com",
            })
    if module is AWS:
        with _patched_client(AWS, client):
            return AWS._run_list_objects("AK", "SK", "", {
                "bucket": BUCKET, "region": "us-east-1",
            })
    if module is TENCENT:
        with _patched_client(TENCENT, client):
            return TENCENT._run_list_objects("AK", "SK", {
                "bucket": TENCENT_BUCKET, "region": "ap-guangzhou",
            })
    with _patched_client(HUAWEI, client):
        return HUAWEI._run_list_objects("AK", "SK", {
            "bucket": BUCKET, "region": "cn-north-4",
        }, "cn-north-4")


def _download_object(module, key, target):
    if module is S3:
        with _patched_client(S3, client := FakeClient()):
            result = S3.run_action("download_object", {
                "bucket": BUCKET, "key": key, "path": target,
            }, {"endpoint": "https://s3.example.com",
                "access_key": "AK", "secret_key": "SK"})
        return result, client
    if module is ANON:
        with _patched_client(ANON, client := FakeClient()):
            result = ANON._run_download_object(
                "https://s3.example.com/bucket", {}, {"key": key, "path": target})
        return result, client
    if module is ALIYUN:
        with _patched_client(ALIYUN, client := FakeClient()):
            result = ALIYUN._run_download_object("AK", "SK", {
                "bucket": BUCKET, "endpoint": "oss-cn-hangzhou.aliyuncs.com",
                "key": key, "path": target,
            })
        return result, client
    if module is AWS:
        with _patched_client(AWS, client := FakeClient()):
            result = AWS._run_download_object("AK", "SK", "", {
                "bucket": BUCKET, "region": "us-east-1",
                "key": key, "path": target,
            })
        return result, client
    if module is TENCENT:
        with _patched_client(TENCENT, client := FakeClient()):
            result = TENCENT._run_download_object("AK", "SK", {
                "bucket": TENCENT_BUCKET, "region": "ap-guangzhou",
                "key": key, "path": target,
            })
        return result, client
    with _patched_client(HUAWEI, client := FakeClient()):
        result = HUAWEI._run_download_object("AK", "SK", {
            "bucket": BUCKET, "region": "cn-north-4",
            "key": key, "path": target,
        }, "cn-north-4")
    return result, client


def _invoke_prefix(module, target, prefix):
    if module is S3:
        return S3._run_download_prefix(
            {"endpoint": "https://s3.example.com", "access_key": "AK",
             "secret_key": "SK", "region": "us-east-1"},
            {"bucket": BUCKET, "prefix": prefix, "path": target},
        )
    if module is ANON:
        return ANON._run_download_prefix(
            "https://s3.example.com/bucket", {},
            {"prefix": prefix, "path": target},
        )
    if module is ALIYUN:
        return ALIYUN._run_download_prefix(
            "AK", "SK",
            {"bucket": BUCKET, "endpoint": "oss-cn-hangzhou.aliyuncs.com",
             "prefix": prefix, "path": target},
        )
    if module is AWS:
        return AWS._run_download_prefix(
            "AK", "SK", "",
            {"bucket": BUCKET, "region": "us-east-1", "prefix": prefix, "path": target},
        )
    if module is TENCENT:
        return TENCENT._run_download_prefix(
            "AK", "SK",
            {"bucket": TENCENT_BUCKET, "region": "ap-guangzhou",
             "prefix": prefix, "path": target},
        )
    return HUAWEI._run_download_prefix(
        "AK", "SK",
        {"bucket": BUCKET, "region": "cn-north-4", "prefix": prefix, "path": target},
        "cn-north-4",
    )


def _raw_path(url: str) -> str:
    return httpx.Request("GET", url).url.raw_path.decode("utf-8")


# ── list_objects：<Key> 原文保留（实体解码但不 trim）────────

def test_list_objects_preserves_key_whitespace_and_entities():
    for module in ALL_PLUGINS:
        listed = _list_objects(module, FakeClient())
        assert listed["ok"] is True, (module.__name__, listed)
        keys = [row["key"] for row in listed["rows"]]
        file_keys = [row["fileKey"] for row in listed["rows"]]
        assert keys == [SPACE_KEY, " x&y "], (module.__name__, keys)
        assert file_keys == [SPACE_KEY, " x&y "], (module.__name__, file_keys)


def test_list_objects_prefix_is_not_stripped():
    prefix = " dir/ "
    for module in ALL_PLUGINS:
        client = FakeClient()
        if module is S3:
            with _patched_client(S3, client):
                S3.run_action("list_objects",
                              {"bucket": BUCKET, "prefix": prefix},
                              {"endpoint": "https://s3.example.com",
                               "access_key": "AK", "secret_key": "SK"})
        elif module is ANON:
            with _patched_client(ANON, client):
                ANON._run_list_objects("https://s3.example.com/bucket", {},
                                       {"prefix": prefix})
        elif module is ALIYUN:
            with _patched_client(ALIYUN, client):
                ALIYUN._run_list_objects("AK", "SK", {
                    "bucket": BUCKET, "endpoint": "oss-cn-hangzhou.aliyuncs.com",
                    "prefix": prefix,
                })
        elif module is AWS:
            with _patched_client(AWS, client):
                AWS._run_list_objects("AK", "SK", "", {
                    "bucket": BUCKET, "region": "us-east-1", "prefix": prefix,
                })
        elif module is TENCENT:
            with _patched_client(TENCENT, client):
                TENCENT._run_list_objects("AK", "SK", {
                    "bucket": TENCENT_BUCKET, "region": "ap-guangzhou",
                    "prefix": prefix,
                })
        else:
            with _patched_client(HUAWEI, client):
                HUAWEI._run_list_objects("AK", "SK", {
                    "bucket": BUCKET, "region": "cn-north-4", "prefix": prefix,
                }, "cn-north-4")
        assert client.calls, module.__name__
        call = client.calls[0]
        params = call.get("params") or {}
        if "prefix" in params:
            assert params["prefix"] == prefix, (module.__name__, params)
        else:
            assert "prefix= dir/ " in unquote_plus(call["url"]), (
                module.__name__, call["url"])


# ── download_object：空格编码成 %20，不请求去空白后的对象 ────

def test_download_object_encodes_leading_trailing_spaces():
    for module in ALL_PLUGINS:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.bin")
            result, client = _download_object(module, SPACE_KEY, target)
            saved = Path(target).read_bytes() if os.path.exists(target) else b""
        assert result["ok"] is True, (module.__name__, result)
        assert saved == BODY, (module.__name__, saved)
        assert client.stream_urls, module.__name__
        raw = _raw_path(client.stream_urls[0])
        assert raw.endswith("/%20a.txt%20"), (module.__name__, raw)
        assert not raw.endswith("/a.txt"), (module.__name__, raw)
        assert "%2520" not in raw, (module.__name__, raw)


def test_quote_key_preserves_leading_slash_and_dot_encoding():
    for module in ALL_PLUGINS:
        quote_key = module._quote_key
        assert quote_key("dir/file.txt") == "dir/file.txt", module.__name__
        assert quote_key("/a.txt") == "/a.txt", module.__name__
        assert quote_key("a/../b.txt") == "a/%2E%2E/b.txt", module.__name__
        assert quote_key(SPACE_KEY) == "%20a.txt%20", module.__name__


# ── download_prefix：zip 条目保留首尾空格 ────────────────────

def test_download_prefix_keeps_whitespace_entry_name():
    single_xml = (
        "<ListBucketResult><IsTruncated>false</IsTruncated>"
        f"<Contents><Key>{SPACE_KEY}</Key><Size>3</Size></Contents>"
        "</ListBucketResult>"
    )
    for module in ALL_PLUGINS:
        client = FakeClient(list_xml=single_xml)
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.zip")
            with _patched_client(module, client):
                result = _invoke_prefix(module, target, SPACE_PREFIX)
            with zipfile.ZipFile(target) as archive:
                names = archive.namelist()
        assert result["ok"] is True, (module.__name__, result)
        assert names == [SPACE_KEY], (module.__name__, names)
        # 列表请求的 prefix 也不裁剪
        first = client.calls[0]
        params = first.get("params") or {}
        if "prefix" in params:
            assert params["prefix"] == SPACE_PREFIX, (module.__name__, params)
        else:
            assert "prefix= " in unquote_plus(first["url"]), (
                module.__name__, first["url"])
        # 对象下载请求仍指向带空格的 key
        assert any(
            _raw_path(url).endswith("/%20a.txt%20") for url in client.stream_urls
        ), (module.__name__, client.stream_urls)


# ── 空 key 仍报缺失；安全回归 ───────────────────────────────

def test_empty_key_is_still_missing():
    for module in ALL_PLUGINS:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.bin")
            result, client = _download_object(module, "", target)
            saved = os.path.exists(target)
        assert result["ok"] is False, (module.__name__, result)
        assert "缺少对象 Key" in result["error"], (module.__name__, result)
        assert saved is False, module.__name__
        assert client.stream_urls == [], (module.__name__, client.stream_urls)


def test_zip_safety_rules_not_regressed():
    for module in ALL_PLUGINS:
        assert module._zip_entry_name("dir/a.txt", "dir/") == "a.txt", module.__name__
        assert module._zip_entry_name("dir//dup.txt", "dir/") is None, module.__name__
        assert module._zip_entry_name("dir/../evil.txt", "dir/") is None, module.__name__
        assert module._zip_entry_name("dir/a\\b.txt", "dir/") is None, module.__name__
        assert module._zip_entry_name(SPACE_KEY, SPACE_PREFIX) == SPACE_KEY, module.__name__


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
