"""Round 70：对象 key 前导 ``/`` 在请求行中保持 ``//a.txt``（离线，不联网）。

覆盖：
- 匿名桶根地址 + key ``/a.txt``：真实本地 socket 服务端收到的请求行是
  ``GET //a.txt HTTP/1.1``（httpx/httpcore 不折叠前导空段）；
- S3 虚拟主机寻址 + key ``/a.txt``：真实本地 socket 服务端同样收到 ``//a.txt``；
- AWS / 阿里云 / 腾讯云 / 华为云：对象路径构造保留前导 ``/``，httpx raw_path 为
  ``//a.txt``（不与被剥掉前导斜杠的 ``/a.txt`` 混同）；
- 路径式 S3 / 匿名桶带路径地址的既有行为不回归。

运行：.venv/bin/python tests/test_round70_leading_slash_wire.py
"""
import importlib.util
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path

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


ANON = _load("r70_anon", "plugins/storage/anon/plugin.py")
S3 = _load("r70_s3", "plugins/storage/s3/plugin.py")
AWS = _load("r70_aws", "plugins/cloud/aws/plugin.py")
ALIYUN = _load("r70_aliyun", "plugins/cloud/aliyun/plugin.py")
TENCENT = _load("r70_tencent", "plugins/cloud/tencentcloud/plugin.py")
HUAWEI = _load("r70_huawei", "plugins/cloud/huaweicloud/plugin.py")

BODY = b"payload"
KEY = "/a.txt"


def _raw_path(url: str) -> bytes:
    return httpx.Request("GET", url).url.raw_path


class _RawServer:
    """只 accept 一次、记录请求行后回 200 的极简 HTTP/1.1 服务端。"""

    def __init__(self, body: bytes = BODY):
        self.body = body
        self.lines: list[bytes] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        conn, _ = self.sock.accept()
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.lines.append(data.split(b"\r\n")[0])
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                % len(self.body) + self.body
            )
        finally:
            conn.close()
            self.sock.close()

    def join(self):
        self.thread.join(timeout=5)


def test_anon_root_download_wire_keeps_double_slash():
    server = _RawServer()
    with tempfile.TemporaryDirectory() as tmpdir:
        out = os.path.join(tmpdir, "out.bin")
        result = ANON._run_download_object(
            f"http://127.0.0.1:{server.port}", {},
            {"key": KEY, "path": out},
        )
        saved = Path(out).read_bytes() if os.path.exists(out) else b""
    server.join()
    assert result["ok"] is True, result
    assert saved == BODY
    assert server.lines == [b"GET //a.txt HTTP/1.1"], server.lines
    # 与无前导 / 的 key 请求不同
    assert _raw_path(ANON._object_url(f"http://127.0.0.1:{server.port}", KEY)) == b"//a.txt"
    assert _raw_path(ANON._object_url(f"http://127.0.0.1:{server.port}", "a.txt")) == b"/a.txt"


def test_s3_virtual_download_wire_keeps_double_slash():
    server = _RawServer()
    original = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, bytes):
            host = host.decode("ascii", "ignore")
        if host.startswith("b1.127.0.0.1"):
            host = "127.0.0.1"
        return original(host, port, *args, **kwargs)

    socket.getaddrinfo = fake_getaddrinfo
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            out = os.path.join(tmpdir, "out.bin")
            result = S3.run_action(
                "download_object",
                {"bucket": "b1", "key": KEY, "path": out},
                {
                    "endpoint": f"http://127.0.0.1:{server.port}",
                    "addressing": "virtual",
                    "access_key": "AK",
                    "secret_key": "SK",
                },
            )
            saved = Path(out).read_bytes() if os.path.exists(out) else b""
    finally:
        socket.getaddrinfo = original
    server.join()
    assert result["ok"] is True, result
    assert saved == BODY
    assert server.lines == [b"GET //a.txt HTTP/1.1"], server.lines


def test_all_six_construct_double_slash_paths():
    # 匿名桶根地址
    assert _raw_path(ANON._object_url("http://host", KEY)) == b"//a.txt"
    # S3 虚拟主机 / 路径式
    ep = {"scheme": "https", "host": "s3.example.com", "port": None}
    host, path = S3._target(ep, {"addressing": "virtual"}, "b1", KEY)
    assert path == "//a.txt"
    assert _raw_path(f"https://{host}{path}") == b"//a.txt"
    host, path = S3._target(ep, {"addressing": "path"}, "b1", KEY)
    assert path == "/b1//a.txt"
    assert _raw_path(f"https://{host}{path}") == b"/b1//a.txt"
    # AWS
    path = AWS._object_path(KEY)
    assert path == "//a.txt"
    assert _raw_path(f"https://b1.s3.us-east-1.amazonaws.com{path}") == b"//a.txt"
    # 阿里云 OSS
    assert ALIYUN._quote_key(KEY) == "/a.txt"
    assert _raw_path(
        f"https://b1.oss-cn-hangzhou.aliyuncs.com/{ALIYUN._quote_key(KEY)}"
    ) == b"//a.txt"
    # 腾讯 COS
    path = TENCENT._cos_object_path(KEY)
    assert path == "//a.txt"
    assert _raw_path(f"https://b1.cos.ap-guangzhou.myqcloud.com{path}") == b"//a.txt"
    # 华为 OBS：虚拟主机优先，path 风格兜底也不剥掉前导 /
    suffix = "/" + HUAWEI._quote_key(KEY)
    assert suffix == "//a.txt"
    host, root = HUAWEI._bucket_targets("b1", "cn-north-4", suffix)[0]
    assert root == "//a.txt"
    assert _raw_path(f"https://{host}{root}") == b"//a.txt"
    host, root = HUAWEI._bucket_targets("b1", "cn-north-4", suffix)[1]
    assert root == "/b1//a.txt"
    assert _raw_path(f"https://{host}{root}") == b"/b1//a.txt"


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
