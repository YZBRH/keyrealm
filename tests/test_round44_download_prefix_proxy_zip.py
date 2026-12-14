"""Round 44：前缀打包下载的代理共享 / 字节统计 / zip-slip 加固回归（离线，不联网）。

覆盖：
- Aliyun / Tencent：worker 不再自建 client，凭据代理只在父线程解析一次，
  worker 复用同一个 client（匿名模式 + 凭据代理下不会直连 / 报 RuntimeError）；
- 六个 download_prefix 实现：输出里的「已打包字节数」只统计真正写入 zip 的对象，
  跳过对象（路径不安全）不计入；
- 六个实现都只按「路径段」去前缀：``dir`` 不匹配 ``dirty/...`` / ``dira``，
  端到端打包 ``prefix=dir`` 时目录边界不被截错；
- ``dir/..\\..\\evil.txt`` 这类含反斜杠的穿越 key 被拒绝，zip 内没有穿越条目。

运行：.venv/bin/python tests/test_round44_download_prefix_proxy_zip.py
"""
import contextlib
import importlib.util
import os
import sys
import tempfile
import threading
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "storage"))
sys.path.insert(0, str(ROOT / "plugins" / "cloud"))

import backend.anonymous as anonymous          # noqa: E402
import backend.plugin_sdk as SDK               # noqa: E402
import backend.vault_proxy_ctx as proxy_ctx    # noqa: E402

# 插件侧 proxy() 懒查这个固定别名
sys.modules.setdefault("vault_proxy_ctx", proxy_ctx)


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ALIYUN = _load("r44_aliyun", "plugins/cloud/aliyun/plugin.py")
TENCENT = _load("r44_tencent", "plugins/cloud/tencentcloud/plugin.py")
AWS = _load("r44_aws", "plugins/cloud/aws/plugin.py")
HUAWEI = _load("r44_huawei", "plugins/cloud/huaweicloud/plugin.py")
S3 = _load("r44_s3", "plugins/storage/s3/plugin.py")
ANON = _load("r44_anon", "plugins/storage/anon/plugin.py")

ALL_PLUGINS = [ALIYUN, TENCENT, AWS, HUAWEI, S3, ANON]

BUCKET = "bucket01"
PREFIX = "dir/"
SAFE_KEY = "dir/ok.txt"
EVIL_KEY = "dir/..\\..\\evil.txt"
SAFE_SIZE = 7
EVIL_SIZE = 999
BODY = b"payload"          # 7 字节，与 SAFE_SIZE 一致

_PROXY_ENV = (
    "VAULT_PROXY", "ALL_PROXY", "all_proxy",
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
)


def _list_xml(entries):
    contents = "".join(
        f"<Contents><Key>{key}</Key><Size>{size}</Size></Contents>"
        for key, size in entries
    )
    return (
        "<ListBucketResult><IsTruncated>false</IsTruncated>"
        f"{contents}</ListBucketResult>"
    )


class FakeStream:
    """既像 ListObjects 的普通响应（.text），也像可流式读取的下载响应。"""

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
    """记录请求与线程；绝不联网。"""

    def __init__(self, list_xml: str):
        self._list_xml = list_xml
        self.get_urls = []
        self.stream_threads = []
        self.stream_client_ids = []
        self.send_urls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.get_urls.append(url)
        return FakeStream(self._list_xml.encode("utf-8"))

    def stream(self, method, url, headers=None, **kwargs):
        self.stream_threads.append(threading.get_ident())
        self.stream_client_ids.append(id(self))
        return FakeStream(BODY)

    def build_request(self, method, url, **kwargs):
        return FakeRequest(method, url, kwargs)

    def send(self, request, stream=False):
        self.send_urls.append(request.url)
        # 列桶请求是桶根（以 / 结尾）；对象下载是具体 key
        if request.url.endswith("/"):
            return FakeStream(self._list_xml.encode("utf-8"))
        self.stream_threads.append(threading.get_ident())
        self.stream_client_ids.append(id(self))
        return FakeStream(BODY)


@contextlib.contextmanager
def _patched(module, name, value):
    original = getattr(module, name)
    setattr(module, name, value)
    try:
        yield
    finally:
        setattr(module, name, original)


@contextlib.contextmanager
def _no_proxy_env():
    saved = {key: os.environ.get(key) for key in _PROXY_ENV}
    for key in _PROXY_ENV:
        os.environ.pop(key, None)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextlib.contextmanager
def _anonymous_on():
    original = anonymous.enabled
    anonymous.enabled = lambda: True
    try:
        yield
    finally:
        anonymous.enabled = original


def _aliyun_download(target):
    return ALIYUN._run_download_prefix(
        "AK", "SK",
        {"bucket": BUCKET, "endpoint": "oss-cn-hangzhou.aliyuncs.com",
         "prefix": PREFIX, "path": target},
    )


def _tencent_download(target):
    return TENCENT._run_download_prefix(
        "AK", "SK",
        {"bucket": f"{BUCKET}-1250000000", "region": "ap-guangzhou",
         "prefix": PREFIX, "path": target},
    )


# ── 1. 凭据代理：worker 复用父线程创建的 client ────────────

def _assert_shared_client_with_proxy(module, invoke):
    proxy = "http://127.0.0.1:3128"
    client = FakeClient(_list_xml([(SAFE_KEY, SAFE_SIZE)]))
    make_client_calls = []

    def factory(*args, **kwargs):
        # 与真实 make_client() 相同：在**当前线程**解析代理。worker 里没有
        # thread-local ctx，匿名模式 + 无环境代理时会直接抛 RuntimeError。
        make_client_calls.append((threading.get_ident(), SDK.proxy()))
        return client

    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _no_proxy_env(), _anonymous_on(), _patched(module, "make_client", factory):
            token = proxy_ctx.begin(proxy)
            try:
                result = invoke(target)
            finally:
                proxy_ctx.end(token)
        exists = os.path.exists(target)

    assert result["ok"] is True, result
    assert exists
    # 只在父线程建一次 client，且拿到的就是凭据级代理
    assert len(make_client_calls) == 1, make_client_calls
    assert make_client_calls[0][0] == threading.get_ident(), make_client_calls
    assert make_client_calls[0][1] == proxy, make_client_calls
    # 下载确实发生在别的线程，并且用的是同一个 client 实例
    assert client.stream_threads, "worker 未发起下载"
    assert all(tid != threading.get_ident() for tid in client.stream_threads), (
        client.stream_threads
    )
    assert set(client.stream_client_ids) == {id(client)}, client.stream_client_ids


def test_aliyun_worker_reuses_parent_client_with_credential_proxy():
    _assert_shared_client_with_proxy(ALIYUN, _aliyun_download)


def test_tencent_worker_reuses_parent_client_with_credential_proxy():
    _assert_shared_client_with_proxy(TENCENT, _tencent_download)


# ── 2. 字节统计：跳过对象不计入「已打包」────────────────────

def _assert_zip_accounting(module, invoke):
    client = FakeClient(_list_xml([(SAFE_KEY, SAFE_SIZE), (EVIL_KEY, EVIL_SIZE)]))
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched(module, "make_client", lambda *a, **k: client):
            result = invoke(target)
        assert result["ok"] is True, result
        with zipfile.ZipFile(target) as archive:
            names = archive.namelist()
            actual = sum(info.file_size for info in archive.infolist())

    assert names == ["ok.txt"], names
    assert actual == SAFE_SIZE, actual
    assert "已打包 1 个对象" in result["output"], result["output"]
    assert f"实际写入字节数（未压缩）：{SAFE_SIZE}" in result["output"], result["output"]
    assert str(EVIL_SIZE) not in result["output"], result["output"]
    assert "跳过 1 个" in result["output"], result["output"]


def test_aliyun_zip_accounting_excludes_skipped_objects():
    _assert_zip_accounting(ALIYUN, _aliyun_download)


def test_tencent_zip_accounting_excludes_skipped_objects():
    _assert_zip_accounting(TENCENT, _tencent_download)


def test_aws_zip_accounting_excludes_skipped_objects():
    def invoke(target):
        return AWS._run_download_prefix(
            "AK", "SK", "",
            {"bucket": BUCKET, "region": "us-east-1", "prefix": PREFIX, "path": target},
        )
    _assert_zip_accounting(AWS, invoke)


def test_huawei_zip_accounting_excludes_skipped_objects():
    def invoke(target):
        return HUAWEI._run_download_prefix(
            "AK", "SK",
            {"bucket": BUCKET, "region": "cn-north-4", "prefix": PREFIX, "path": target},
            "cn-north-4",
        )
    _assert_zip_accounting(HUAWEI, invoke)


def test_s3_zip_accounting_excludes_skipped_objects():
    def invoke(target):
        return S3._run_download_prefix(
            {"endpoint": "https://s3.example.com", "access_key": "AK",
             "secret_key": "SK", "region": "us-east-1"},
            {"bucket": BUCKET, "prefix": PREFIX, "path": target},
        )
    _assert_zip_accounting(S3, invoke)


def test_anon_zip_accounting_excludes_skipped_objects():
    def invoke(target):
        return ANON._run_download_prefix(
            "https://s3.example.com/bucket", {},
            {"prefix": PREFIX, "path": target},
        )
    _assert_zip_accounting(ANON, invoke)


# ── 2b. 前缀按路径段去前缀（无尾 / 也不能截错 key）───────────

def test_zip_entry_name_strips_prefix_by_path_segment_only():
    """同一矩阵覆盖六个实现，断言与 storage/s3 的路径段语义一致。"""
    for module in ALL_PLUGINS:
        # 有 / 无尾斜杠都只去掉 ``dir`` 这一段
        assert module._zip_entry_name("dir/a.txt", "dir") == "a.txt", module.__name__
        assert module._zip_entry_name("dir/a.txt", "dir/") == "a.txt", module.__name__
        # ``dir`` 不能匹配 ``dirty/...``，否则会截成 ``ty/a.txt``
        assert module._zip_entry_name("dirty/a.txt", "dir") == "dirty/a.txt", module.__name__
        assert module._zip_entry_name("dirty/a.txt", "dir/") == "dirty/a.txt", module.__name__
        # ``dir`` 也不能匹配没有分隔符的 ``dira`` / ``dira.txt``
        assert module._zip_entry_name("dira", "dir") == "dira", module.__name__
        assert module._zip_entry_name("dira.txt", "dir") == "dira.txt", module.__name__
        # 前缀对象本身（相对名为空）跳过
        assert module._zip_entry_name("dir", "dir") is None, module.__name__
        assert module._zip_entry_name("dir/", "dir") is None, module.__name__
        # 根前缀仍只去掉前导斜杠；空前缀不截断
        assert module._zip_entry_name("/a", "/") == "a", module.__name__
        assert module._zip_entry_name("a/b.txt", "") == "a/b.txt", module.__name__
        assert module._zip_entry_name("dirty/b.txt", "") == "dirty/b.txt", module.__name__
        # 连续斜杠产生的空段必须拒绝，不能被 lstrip 吞掉后与正常条目重名
        for key, prefix in (
            ("dir//dup.txt", "dir"),
            ("dir//dup.txt", "dir/"),
            ("dir///a.txt", "dir"),
            ("a//b", ""),
            ("/a", ""),
            ("//a", "/"),
        ):
            assert module._zip_entry_name(key, prefix) is None, (
                module.__name__, key, prefix)


# ── 2c. 端到端：prefix 无尾斜杠时 zip 条目保持目录边界 ─────────

def _invoke_prefix(module, target, prefix):
    if module is ALIYUN:
        return ALIYUN._run_download_prefix(
            "AK", "SK",
            {"bucket": BUCKET, "endpoint": "oss-cn-hangzhou.aliyuncs.com",
             "prefix": prefix, "path": target},
        )
    if module is TENCENT:
        return TENCENT._run_download_prefix(
            "AK", "SK",
            {"bucket": f"{BUCKET}-1250000000", "region": "ap-guangzhou",
             "prefix": prefix, "path": target},
        )
    if module is AWS:
        return AWS._run_download_prefix(
            "AK", "SK", "",
            {"bucket": BUCKET, "region": "us-east-1", "prefix": prefix, "path": target},
        )
    if module is HUAWEI:
        return HUAWEI._run_download_prefix(
            "AK", "SK",
            {"bucket": BUCKET, "region": "cn-north-4", "prefix": prefix, "path": target},
            "cn-north-4",
        )
    if module is S3:
        return S3._run_download_prefix(
            {"endpoint": "https://s3.example.com", "access_key": "AK",
             "secret_key": "SK", "region": "us-east-1"},
            {"bucket": BUCKET, "prefix": prefix, "path": target},
        )
    return ANON._run_download_prefix(
        "https://s3.example.com/bucket", {},
        {"prefix": prefix, "path": target},
    )


def test_download_prefix_without_trailing_slash_keeps_segment_boundary():
    entries = [("dir/a.txt", SAFE_SIZE), ("dirty/b.txt", SAFE_SIZE)]
    for module in ALL_PLUGINS:
        client = FakeClient(_list_xml(entries))
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.zip")
            with _no_proxy_env(), _patched(module, "make_client", lambda *a, **k: client):
                result = _invoke_prefix(module, target, "dir")
            with zipfile.ZipFile(target) as archive:
                names = archive.namelist()
        assert result["ok"] is True, (module.__name__, result)
        # dir/a.txt 去前缀成 a.txt；dirty/b.txt 不在 dir 路径段下，保留完整 key
        assert sorted(names) == ["a.txt", "dirty/b.txt"], (module.__name__, names)


def test_download_prefix_rejects_empty_segment_duplicate_entries():
    """连续斜杠产生的空段必须跳过，不能在 zip 里与正常条目重名或产生空段。"""
    entries = [("dir/dup.txt", SAFE_SIZE), ("dir//dup.txt", SAFE_SIZE),
               ("dir///a.txt", SAFE_SIZE)]
    for module in ALL_PLUGINS:
        client = FakeClient(_list_xml(entries))
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.zip")
            with _no_proxy_env(), _patched(module, "make_client", lambda *a, **k: client):
                result = _invoke_prefix(module, target, "dir")
            with zipfile.ZipFile(target) as archive:
                names = archive.namelist()
        assert result["ok"] is True, (module.__name__, result)
        assert names == ["dup.txt"], (module.__name__, names)
        assert "跳过 2 个" in result["output"], (module.__name__, result["output"])


def test_download_prefix_preserves_key_leading_trailing_space_in_zip():
    """Round 72：zip 条目名保留对象 key 的首尾空格，不裁剪。"""
    entries = [(" a.txt ", SAFE_SIZE)]
    for module in ALL_PLUGINS:
        client = FakeClient(_list_xml(entries))
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.zip")
            with _no_proxy_env(), _patched(module, "make_client", lambda *a, **k: client):
                result = _invoke_prefix(module, target, " ")
            with zipfile.ZipFile(target) as archive:
                names = archive.namelist()
        assert result["ok"] is True, (module.__name__, result)
        assert names == [" a.txt "], (module.__name__, names)
        assert "跳过" not in result["output"], (module.__name__, result["output"])


# ── 3. zip-slip：反斜杠穿越被拒绝 ───────────────────────────

def test_zip_entry_name_rejects_backslash_traversal_all_plugins():
    for module in ALL_PLUGINS:
        name = module._zip_entry_name(SAFE_KEY, PREFIX)
        assert name == "ok.txt", (module.__name__, name)
        assert module._zip_entry_name(EVIL_KEY, PREFIX) is None, module.__name__
        assert module._zip_entry_name("dir/a\\..\\b.txt", PREFIX) is None, module.__name__
        assert module._zip_entry_name("dir/.\\x.txt", PREFIX) is None, module.__name__
        # 含反斜杠的 key 一律拒绝：不能归一化成与 / 分隔 key 同名的 zip 条目
        assert module._zip_entry_name("dir/sub\\file.txt", PREFIX) is None, module.__name__
        assert module._zip_entry_name("a\\b.txt", "") is None, module.__name__
        assert module._zip_entry_name("dir\\a.txt", "dir") is None, module.__name__


def test_backslash_keys_skipped_and_no_name_collision_in_zip():
    """``a\\b.txt`` 与 ``a/b.txt`` 不能都归一化成 ``a/b.txt``；含反斜杠者直接跳过。"""
    entries = [("dir/a\\b.txt", 101), ("dir/a/b.txt", SAFE_SIZE),
               ("dir/sub\\file.txt", 102)]
    for module in ALL_PLUGINS:
        client = FakeClient(_list_xml(entries))
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out.zip")
            with _no_proxy_env(), _patched(module, "make_client", lambda *a, **k: client):
                result = _invoke_prefix(module, target, "dir")
            with zipfile.ZipFile(target) as archive:
                names = archive.namelist()
        assert result["ok"] is True, (module.__name__, result)
        assert names == ["a/b.txt"], (module.__name__, names)
        assert "跳过 2 个" in result["output"], (module.__name__, result["output"])


def test_backslash_traversal_never_appears_in_zip():
    client = FakeClient(_list_xml([(SAFE_KEY, SAFE_SIZE), (EVIL_KEY, EVIL_SIZE)]))
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched(ANON, "make_client", lambda *a, **k: client):
            result = ANON._run_download_prefix(
                "https://s3.example.com/bucket", {},
                {"prefix": PREFIX, "path": target},
            )
        with zipfile.ZipFile(target) as archive:
            names = archive.namelist()
    assert result["ok"] is True, result
    assert names == ["ok.txt"], names
    assert not any(".." in name or "\\" in name for name in names), names


# ── 4. zip-slip：盘符 / 冒号段被拒绝（Windows 盘符或 ADS）────

DRIVE_KEYS = ("C:/evil", "C:evil", "dir/C:evil")


def test_zip_entry_name_rejects_drive_colon_all_plugins():
    for module in ALL_PLUGINS:
        assert module._zip_entry_name(SAFE_KEY, PREFIX) == "ok.txt", module.__name__
        # 带前缀与不带前缀的盘符 / 冒号段都必须拒绝
        assert module._zip_entry_name("dir/C:/evil", PREFIX) is None, module.__name__
        for key in DRIVE_KEYS:
            assert module._zip_entry_name(key, PREFIX) is None, (module.__name__, key)
            assert module._zip_entry_name(key, "") is None, (module.__name__, key)
        # 冒号出现在普通文件名里也不安全（Windows ADS），统一拒绝
        assert module._zip_entry_name("dir/a:b.txt", PREFIX) is None, module.__name__


def test_drive_colon_keys_skipped_in_zip():
    entries = [(SAFE_KEY, SAFE_SIZE)] + [(key, 100 + i) for i, key in enumerate(DRIVE_KEYS)]
    client = FakeClient(_list_xml(entries))
    with tempfile.TemporaryDirectory() as tmpdir:
        target = os.path.join(tmpdir, "out.zip")
        with _patched(ANON, "make_client", lambda *a, **k: client):
            result = ANON._run_download_prefix(
                "https://s3.example.com/bucket", {},
                {"prefix": PREFIX, "path": target},
            )
        with zipfile.ZipFile(target) as archive:
            names = archive.namelist()
    assert result["ok"] is True, result
    assert names == ["ok.txt"], names
    assert f"跳过 {len(DRIVE_KEYS)} 个" in result["output"], result["output"]
    assert not any(":" in name for name in names), names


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
