"""Round 46：云厂商 download_prefix 列表响应形状闸门（FakeClient，不联网）。

覆盖 Aliyun / TencentCloud / AWS / HuaweiCloud 四家 ``_list_all_objects``：
- HTTP 200 但回包是 HTML / 非预期 XML 根（门户页 / 代理拦截）→ 必须明确报
  「不是预期的对象列表 XML（可能是门户页或代理拦截）」；
  不得折叠成「空前缀」而显示「没有可下载的对象」；
- 正确根元素 ``<ListBucketResult>`` 的合法空列表 → 仍按正常空前缀处理
  （提示「没有可下载的对象」），不是 XML 形状错误；
- 正确根元素且有条目 → 正常打包成功。

运行：.venv/bin/python -m pytest tests/test_round46_cloud_download_shape.py -q
"""
import contextlib
import importlib.util
import os
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CLOUD = ROOT / "plugins" / "cloud"


class FakeResponse:
    """既像 ListObjects 的普通响应（.text），也像可流式读取的下载响应。"""

    def __init__(self, text: str, status: int = 200, body: bytes = b"payload"):
        self.status_code = status
        self.text = text
        self._body = body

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
    """列表请求返回 ``list_text``；对象下载返回固定 body。绝不联网。"""

    def __init__(self, list_text: str, list_status: int = 200, body: bytes = b"payload"):
        self.list_text = list_text
        self.list_status = list_status
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        return FakeResponse(self.list_text, self.list_status)

    def stream(self, method, url, headers=None, **kwargs):
        return FakeResponse("", 200, self.body)

    def build_request(self, method, url, **kwargs):
        return FakeRequest(method, url, kwargs)

    def send(self, request, stream=False):
        # 列表请求是桶根（以 / 结尾）；对象下载是具体 key
        if request.url.endswith("/"):
            return FakeResponse(self.list_text, self.list_status)
        return FakeResponse("", 200, self.body)


def _load(relpath, name):
    spec = importlib.util.spec_from_file_location(name, CLOUD / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ALIYUN = _load("aliyun/plugin.py", "r46_aliyun")
TENCENT = _load("tencentcloud/plugin.py", "r46_tencent")
AWS = _load("aws/plugin.py", "r46_aws")
HUAWEI = _load("huaweicloud/plugin.py", "r46_huawei")

BUCKET = "bucket01"
PREFIX = "dir/"
KEY = "dir/ok.txt"
SIZE = 7


def _invoke(module, target):
    if module is ALIYUN:
        return module._run_download_prefix(
            "AK", "SK",
            {"bucket": BUCKET, "endpoint": "oss-cn-hangzhou.aliyuncs.com",
             "prefix": PREFIX, "path": target},
        )
    if module is TENCENT:
        return module._run_download_prefix(
            "AK", "SK",
            {"bucket": f"{BUCKET}-1250000000", "region": "ap-guangzhou",
             "prefix": PREFIX, "path": target},
        )
    if module is AWS:
        return module._run_download_prefix(
            "AK", "SK", "",
            {"bucket": BUCKET, "region": "us-east-1", "prefix": PREFIX, "path": target},
        )
    return module._run_download_prefix(
        "AK", "SK",
        {"bucket": BUCKET, "region": "cn-north-4", "prefix": PREFIX, "path": target},
        "cn-north-4",
    )


@contextlib.contextmanager
def _patched(module, client):
    original = module.make_client
    module.make_client = lambda *args, **kwargs: client
    try:
        yield
    finally:
        module.make_client = original


def _list_xml(entries=()):
    contents = "".join(
        f"<Contents><Key>{key}</Key><Size>{size}</Size></Contents>"
        for key, size in entries
    )
    return (
        "<ListBucketResult><IsTruncated>false</IsTruncated>"
        f"{contents}</ListBucketResult>"
    )


HTML = "<html><title>portal / proxy</title></html>"
WRONG_XML = "<ListAllMyBucketsResult><Buckets></Buckets></ListAllMyBucketsResult>"
EMPTY_LIST = _list_xml()
ONE_OBJECT = _list_xml([(KEY, SIZE)])


def _assert_shape_error(module, list_text):
    client = FakeClient(list_text)
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched(module, client):
            result = _invoke(module, target)
    assert result["ok"] is False, (module.__name__, result)
    error = result.get("error", "")
    assert "不是预期的对象列表 XML" in error, (module.__name__, error)
    assert "门户页或代理拦截" in error, (module.__name__, error)
    # 不得把形状错误折叠成「空前缀」的正常提示
    assert "没有可下载的对象" not in error, (module.__name__, error)


def test_200_html_is_explicit_xml_shape_error():
    for module in (ALIYUN, TENCENT, AWS, HUAWEI):
        _assert_shape_error(module, HTML)


def test_200_wrong_xml_root_is_explicit_xml_shape_error():
    for module in (ALIYUN, TENCENT, AWS, HUAWEI):
        _assert_shape_error(module, WRONG_XML)


def test_correct_root_empty_list_is_normal_empty_prefix():
    for module in (ALIYUN, TENCENT, AWS, HUAWEI):
        client = FakeClient(EMPTY_LIST)
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.zip")
            with _patched(module, client):
                result = _invoke(module, target)
        assert result["ok"] is False, (module.__name__, result)
        error = result.get("error", "")
        assert "没有可下载的对象" in error, (module.__name__, error)
        assert "不是预期的对象列表 XML" not in error, (module.__name__, error)


def test_correct_root_with_object_still_downloads():
    for module in (ALIYUN, TENCENT, AWS, HUAWEI):
        client = FakeClient(ONE_OBJECT, body=b"payload")
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.zip")
            with _patched(module, client):
                result = _invoke(module, target)
            exists = os.path.exists(target)
            names = []
            if exists:
                with zipfile.ZipFile(target) as archive:
                    names = archive.namelist()
        assert result["ok"] is True, (module.__name__, result)
        assert names == ["ok.txt"], (module.__name__, names)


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
