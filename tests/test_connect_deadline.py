"""remote_common.connect_direct：多地址直连的总超时不累加。

背景：socket.create_connection 对 getaddrinfo 的每个地址各给一份 timeout，
双栈主机目标不可达时 15 秒档会变成 30 秒（SSH 真实数据里成片出现）。

运行：.venv/bin/python tests/test_connect_deadline.py
"""
import socket
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "remote"))

from remote_common import connect_direct  # noqa: E402

ADDRS = [
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 22)),
    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.11", 22)),
]


class FakeSocket:
    instances = []

    def __init__(self, family, socktype, proto):
        self.family = family
        self.closed = False
        self.connected = False
        self.timeout = None
        FakeSocket.instances.append(self)

    def settimeout(self, value):
        self.timeout = value

    def connect(self, sockaddr):
        if sockaddr[0].endswith(".10"):
            raise TimeoutError("timed out")
        self.connected = True

    def close(self):
        self.closed = True


def test_falls_through_to_next_address():
    FakeSocket.instances = []
    with patch("remote_common.socket.getaddrinfo", return_value=ADDRS), \
         patch("remote_common.socket.socket", FakeSocket):
        sock = connect_direct("example.invalid", 22, 5.0)
    first, second = FakeSocket.instances
    assert sock is second and second.connected
    assert first.closed  # 失败的 socket 必须关掉


def test_deadline_stops_after_first_timeout():
    FakeSocket.instances = []
    # 第一个地址失败后，模拟已经超过截止时间：不再尝试第二个地址
    with patch("remote_common.socket.getaddrinfo", return_value=ADDRS), \
         patch("remote_common.socket.socket", FakeSocket), \
         patch("remote_common.time.monotonic", side_effect=[0.0, 0.0, 10.0]):
        try:
            connect_direct("example.invalid", 22, 5.0)
        except TimeoutError:
            pass
        else:
            raise AssertionError("超过截止时间应抛出最后一个连接错误")
    assert len(FakeSocket.instances) == 1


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
