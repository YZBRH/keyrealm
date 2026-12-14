"""Round 65：S3 / 匿名桶 ``download_object`` 失败时读取错误体（离线，不联网）。

背景：``client.stream(...)`` 返回的响应在未 ``read()`` 前访问 ``resp.text`` 会抛
``httpx.ResponseNotRead``。此前下载对象在非 200 分支直接调用 ``_failure(resp)``（内部读
``resp.text``），异常被 ``run_action`` 边界兜成「执行异常：ResponseNotRead」，把真正的
404 / 403 错误码与消息吞掉了。

本测试用模仿 httpx 语义的假响应（未读时 ``text`` 抛 ``ResponseNotRead``）断言：
- 404 / 403（带 XML 错误体与空体）都返回明确失败（含错误码 / HTTP 状态码），不出现
  ``ResponseNotRead`` / 「执行异常」；
- 错误体读不出来时退回 HTTP 状态码，仍不抛 ``ResponseNotRead``；
- 成功下载的字节与流式行为不变（成功路径不预读，按 ``iter_bytes`` 流式落盘）。

运行：.venv/bin/python tests/test_round65_download_failure_body.py
"""
import contextlib
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "storage"))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S3 = _load("r65_s3", "plugins/storage/s3/plugin.py")
ANON = _load("r65_anon", "plugins/storage/anon/plugin.py")

_S3_DATA = {"endpoint": "https://s3.example.com", "access_key": "ak", "secret_key": "sk"}
_ANON_DATA = {"url": "https://bucket.example.com"}
_TARGETS = (
    (S3, _S3_DATA, {"bucket": "b1", "key": "dir/obj.txt"}),
    (ANON, _ANON_DATA, {"key": "dir/obj.txt"}),
)


class FakeStream:
    """模仿 httpx 流式响应：未 ``read()`` 前取 ``text`` 抛 ``ResponseNotRead``。"""

    def __init__(self, body: bytes = b"", status: int = 200, read_raises: bool = False):
        self.status_code = status
        self.headers = {"Content-Length": str(len(body))}
        self._body = body
        self._read = False
        self._read_raises = read_raises
        self.read_calls = 0
        self.iter_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        self.read_calls += 1
        if self._read_raises:
            raise OSError("模拟错误体读取失败")
        self._read = True
        return self._body

    @property
    def text(self):
        if not self._read:
            raise httpx.ResponseNotRead()
        return self._body.decode("utf-8", "replace")

    def iter_bytes(self, size: int = 65536):
        self.iter_calls += 1
        for start in range(0, len(self._body), size):
            yield self._body[start:start + size]


class FakeClient:
    def __init__(self, stream_response):
        self._stream_response = stream_response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url, headers=None, **kwargs):
        return self._stream_response


@contextlib.contextmanager
def _patched(module, stream_response):
    original = module.make_client
    module.make_client = lambda *args, **kwargs: FakeClient(stream_response)
    try:
        yield
    finally:
        module.make_client = original


def _download(module, data, params, stream_response):
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.bin")
        call_params = dict(params, path=target)
        with _patched(module, stream_response):
            result = module.run_action("download_object", call_params, data)
        body = Path(target).read_bytes() if os.path.exists(target) else None
    return result, body


def _assert_clean_failure(result):
    error = result.get("error") or ""
    assert result.get("ok") is False, result
    assert "ResponseNotRead" not in error, result
    assert "执行异常" not in error, result
    return error


# ── 1. 404 / 403：带 XML 错误体给出错误码 ─────────────────────────

def test_404_xml_error_body_reports_code():
    for module, data, params in _TARGETS:
        resp = FakeStream(b"<Error><Code>NoSuchKey</Code></Error>", status=404)
        result, body = _download(module, data, params, resp)
        error = _assert_clean_failure(result)
        assert "NoSuchKey" in error, (module.__name__, result)
        assert body is None, (module.__name__, body)


def test_403_xml_error_body_reports_code():
    for module, data, params in _TARGETS:
        resp = FakeStream(b"<Error><Code>AccessDenied</Code></Error>", status=403)
        result, body = _download(module, data, params, resp)
        error = _assert_clean_failure(result)
        assert "AccessDenied" in error, (module.__name__, result)
        assert body is None, (module.__name__, body)


def test_xml_error_message_is_preferred_over_code():
    xml = "<Error><Code>NoSuchKey</Code><Message>对象不存在</Message></Error>"
    for module, data, params in _TARGETS:
        resp = FakeStream(xml.encode("utf-8"), status=404)
        result, _ = _download(module, data, params, resp)
        error = _assert_clean_failure(result)
        assert "对象不存在" in error, (module.__name__, result)


# ── 2. 404 / 403：空错误体退回 HTTP 状态码 ───────────────────────

def test_empty_error_body_falls_back_to_http_status():
    for status in (404, 403):
        for module, data, params in _TARGETS:
            resp = FakeStream(b"", status=status)
            result, body = _download(module, data, params, resp)
            error = _assert_clean_failure(result)
            assert f"HTTP {status}" in error, (module.__name__, status, result)
            assert body is None, (module.__name__, body)


def test_unreadable_error_body_falls_back_to_http_status():
    """read() 抛错时也不得让 ResponseNotRead 逃出，退回 HTTP 状态码。"""
    for status in (404, 403):
        for module, data, params in _TARGETS:
            resp = FakeStream(b"<Error><Code>NoSuchKey</Code></Error>", status=status,
                              read_raises=True)
            result, _ = _download(module, data, params, resp)
            error = _assert_clean_failure(result)
            assert f"HTTP {status}" in error, (module.__name__, status, result)


# ── 3. 成功路径：字节不变、保持流式（不预读） ─────────────────────

def test_success_download_streams_bytes_unchanged():
    payload = b"keyrealm-download-payload" * 4096
    for module, data, params in _TARGETS:
        resp = FakeStream(payload, status=200)
        result, body = _download(module, data, params, resp)
        assert result.get("ok") is True, (module.__name__, result)
        assert body == payload, (module.__name__, len(body or b""))
        assert resp.read_calls == 0, (module.__name__, "成功路径不应预读错误体")
        assert resp.iter_calls >= 1, (module.__name__, "成功路径应走 iter_bytes 流式落盘")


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
