"""proxy_test 硬截止：TCP 可连但永不回 SOCKS 握手的代理不能挂死调用方。

复现：本地起一个只 accept、不回任何字节的 TCP 服务，``test_proxy("socks5://…")``
原先会一直等 SOCKS 握手（httpx 的 connect 超时管不到握手）>90s 不返回。
修复后每组探测有 ``PROBE_DEADLINE`` 秒硬截止，到点返回结构完整的超时结果；
后台探测跑在 daemon 线程里，不会阻塞解释器退出。

运行：.venv/bin/python tests/test_proxy_test_deadline.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from backend import proxy_test  # noqa: E402

PASSWORD = "TestPass!123"


class _SilentServer:
    """只 accept、保持连接、不回任何字节的 TCP 服务（模拟卡死的 SOCKS 代理）。"""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = int(self.sock.getsockname()[1])
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._thread = threading.Thread(target=self._serve, name="silent-proxy", daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._conns.append(conn)          # 保持连接，永不回包

    @property
    def url(self) -> str:
        return f"socks5://127.0.0.1:{self.port}"

    def close(self) -> None:
        """停止 accept 并关闭所有已接受连接。

        先关监听 socket 再 join，最后关连接：避免 close 与 accept 竞争时漏掉
        刚被接受、尚未加入 ``_conns`` 快照的连接（会让 fd 计数测试误判泄漏）。
        """
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)
        for conn in self._conns:
            try:
                conn.close()
            except OSError:
                pass


def test_silent_socks_proxy_returns_within_deadline():
    server = _SilentServer()
    original = proxy_test.PROBE_DEADLINE
    proxy_test.PROBE_DEADLINE = 2.0
    try:
        started = time.monotonic()
        result = proxy_test.test_proxy(server.url)
        elapsed = time.monotonic() - started
    finally:
        proxy_test.PROBE_DEADLINE = original
        server.close()

    assert elapsed < 5.0, f"test_proxy 用时 {elapsed:.1f}s，硬截止未生效"
    assert result["ok"] is True
    proxied = result["proxied"]
    assert set(proxied) == {"domestic", "foreign", "ip"}
    for key in ("domestic", "foreign", "ip"):
        item = proxied[key]
        assert item["ok"] is False, item
        assert "超时" in item["detail"], item
    assert result["verdict"]["level"] in {"fail", "warn"}
    assert "代理" in result["verdict"]["headline"]


def _proxy_test_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate()
            if thread.name.startswith("proxy-test")]


def _tcp_inodes() -> set[str]:
    """内核 TCP 表（v4 + v6）里的全部 socket inode。"""
    inodes: set[str] = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="ascii", errors="replace") as handle:
                next(handle, None)
                for line in handle:
                    parts = line.split()
                    if len(parts) > 9:
                        inodes.add(parts[9])
        except OSError:
            continue
    return inodes


def _tcp_fd_count() -> int:
    """本进程打开着的 TCP socket fd 数量（/proc/self/fd ∩ TCP 表）。

    只看 TCP：直连探测的 DNS 解析线程可能短暂占着 UDP 解析器 socket，它与本缺陷
    （TCP 连接 / socket fd 泄漏）无关，不应计入。
    """
    inodes = _tcp_inodes()
    try:
        fd_names = os.listdir("/proc/self/fd")
    except OSError:
        return -1
    count = 0
    for name in fd_names:
        try:
            target = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            continue
        if target.startswith("socket:[") and target[8:-1] in inodes:
            count += 1
    return count


def _tcp_inodes_with_remote_port(port: int) -> set[str]:
    """返回内核 TCP 表里「远端端口 = port」的 socket inode 集合。

    用于精确识别「本进程连到测试代理端口」的客户端 socket；DNS 解析器等无关
    fd（UDP / Unix socket）不会计入，组合运行 pytest 时也不会误报。
    """
    inodes: set[str] = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="ascii", errors="replace") as handle:
                next(handle, None)
                for line in handle:
                    parts = line.split()
                    if len(parts) <= 9:
                        continue
                    try:
                        remote_port = int(parts[2].split(":")[1], 16)
                    except (IndexError, ValueError):
                        continue
                    if remote_port == port:
                        inodes.add(parts[9])
        except OSError:
            continue
    return inodes


def _client_sockets_to_server(server: "_SilentServer") -> int:
    """本进程仍打开、且对端是测试代理端口的客户端 socket 数量。"""
    inodes = _tcp_inodes_with_remote_port(server.port)
    try:
        fd_names = os.listdir("/proc/self/fd")
    except OSError:
        return -1
    count = 0
    for name in fd_names:
        try:
            target = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            continue
        if target.startswith("socket:[") and target[8:-1] in inodes:
            count += 1
    return count


def test_repeated_timeouts_do_not_leak_threads_or_fds():
    """连续多次超时后探测线程与 fd 回到基线（真正取消，不再残留 daemon 线程）。

    旧实现超时后 3 条 daemon 线程卡在 SOCKS 握手读、socket 也关不掉；常驻进程
    反复 test_proxy 会无界累积。这里在**独立子进程**里连跑 5 次，避免组合跑
    pytest 时其它模块的日志 / 数据库 fd 干扰基线；子进程内同时检查
    ``threading.enumerate`` 里没有 ``proxy-test*`` 线程、连向代理端口的客户端
    socket 与 TCP fd 不随调用增长。
    """
    code = f"""
import json, sys, time
sys.path.insert(0, {str(ROOT)!r})
sys.path.insert(0, {str(ROOT / 'tests')!r})
from backend import proxy_test
from test_proxy_test_deadline import (
    _SilentServer, _client_sockets_to_server, _tcp_fd_count, _proxy_test_threads)

baseline_fds = _tcp_fd_count()
server = _SilentServer()
original = proxy_test.PROBE_DEADLINE
proxy_test.PROBE_DEADLINE = 0.3
runs = []
try:
    assert proxy_test.test_proxy(server.url)["ok"] is True
    assert _proxy_test_threads() == [], f"warmup 后残留 {{_proxy_test_threads()}}"
    for index in range(5):
        started = time.monotonic()
        result = proxy_test.test_proxy(server.url)
        elapsed = time.monotonic() - started
        proxied = result["proxied"]
        runs.append({{
            "elapsed": elapsed,
            "ok": result["ok"],
            "keys": sorted(proxied),
            "details": {{key: proxied[key].get("detail", "")
                        for key in ("domestic", "foreign", "ip")}},
        }})
        assert _proxy_test_threads() == [], (
            f"第 {{index + 1}} 次后残留 {{_proxy_test_threads()}}")
        leftover = _client_sockets_to_server(server)
        assert leftover == 0, (
            f"第 {{index + 1}} 次后仍有 {{leftover}} 个客户端 socket 连向代理端口")
finally:
    proxy_test.PROBE_DEADLINE = original
    server.close()
assert _proxy_test_threads() == [], f"结束后残留 {{_proxy_test_threads()}}"
after_fds = _tcp_fd_count()
if baseline_fds >= 0 and after_fds >= 0:
    # 直连探测的 DNS 解析线程可能短暂占着解析器 socket，等它收敛（正常路径瞬间通过）。
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and after_fds > baseline_fds:
        time.sleep(0.05)
        after_fds = _tcp_fd_count()
    assert after_fds <= baseline_fds, f"TCP fd 数从 {{baseline_fds}} 增到 {{after_fds}}"
print(json.dumps({{"runs": runs}}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=str(ROOT),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=90,
    )
    assert proc.returncode == 0, (proc.stderr or "") + (proc.stdout or "")
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    runs = report["runs"]
    assert len(runs) == 5, report
    for run in runs:
        assert run["elapsed"] < 5.0, run
        assert run["ok"] is True, run
        assert run["keys"] == ["domestic", "foreign", "ip"], run
        for key in ("domestic", "foreign", "ip"):
            assert "超时" in run["details"][key], run


def test_probe_works_inside_running_event_loop():
    """调用方线程已有运行中的事件循环时，同步 API 走独立线程的 loop，不报错。"""
    import asyncio

    async def _call() -> dict:
        # 直接在协程里调用同步 API：当前线程有 running loop，应自动切到独立线程。
        return proxy_test.test_proxy("")

    original = proxy_test.PROBE_DEADLINE
    proxy_test.PROBE_DEADLINE = 0.3
    try:
        result = asyncio.run(_call())
    finally:
        proxy_test.PROBE_DEADLINE = original

    assert result["ok"] is True
    assert set(result["direct"]) == {"domestic", "foreign", "ip"}
    assert result["proxied"] is None
    assert _proxy_test_threads() == []


def test_normal_probe_assembly_unchanged():
    """直连 / http 代理正常完成时的组装路径不回归（mock `_probe`，不联网）。"""
    calls: list[str | None] = []
    ok_probe = {
        "domestic": {"ok": True, "ms": 1, "status": 200, "detail": "baidu.com 返回 HTTP 200"},
        "foreign": {"ok": True, "ms": 2, "status": 204, "detail": "gstatic.com 返回 HTTP 204"},
        "ip": {"ok": True, "ip": "198.51.100.7", "witness": "api.ipify.org", "ms": 3},
    }

    def fake_probe(proxy):
        calls.append(proxy)
        return {key: dict(value) for key, value in ok_probe.items()}

    original = proxy_test._probe
    proxy_test._probe = fake_probe
    try:
        result = proxy_test.test_proxy("http://127.0.0.1:9")
    finally:
        proxy_test._probe = original

    assert calls == [None, "http://127.0.0.1:9"]
    assert result["ok"] is True
    assert result["proxied"] == ok_probe
    assert result["verdict"]["level"] in {"ok", "warn"}

    # 未配置代理：只测直连，proxied 为 None
    calls.clear()
    proxy_test._probe = fake_probe
    try:
        direct_only = proxy_test.test_proxy("")
    finally:
        proxy_test._probe = original
    assert calls == [None]
    assert direct_only["proxied"] is None
    assert "未配置代理" in direct_only["verdict"]["headline"]


def test_cli_proxy_test_does_not_hang():
    """CLI `proxy test` 对静默代理同样有界（子进程 + 超时）。"""
    from _testutil import MAIN, PYTHON, cli_env, run_cli

    server = _SilentServer()
    with tempfile.TemporaryDirectory(prefix="kr-proxy-deadline-") as tmp:
        lock_path = str(Path(tmp) / ".instance.lock")
        previous = os.environ.get("KEYREALM_INSTANCE_LOCK")
        os.environ["KEYREALM_INSTANCE_LOCK"] = lock_path
        try:
            assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
            added = run_cli(tmp, "proxy", "add", "silent", server.url, password=PASSWORD)
            assert added.returncode == 0, added.stderr
        finally:
            if previous is None:
                os.environ.pop("KEYREALM_INSTANCE_LOCK", None)
            else:
                os.environ["KEYREALM_INSTANCE_LOCK"] = previous

        code = (
            "import runpy, sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from backend import proxy_test\n"
            "proxy_test.PROBE_DEADLINE = 2.0\n"
            f"sys.argv = [{str(MAIN)!r}, '--cli', '--data-dir', {tmp!r},\n"
            "            'proxy', 'test', 'silent']\n"
            f"runpy.run_path({str(MAIN)!r}, run_name='__main__')\n"
        )
        env = cli_env(PASSWORD)
        env["KEYREALM_INSTANCE_LOCK"] = lock_path
        repo_lock = ROOT / "data" / ".instance.lock"

        def _snapshot():
            if not repo_lock.is_file():
                return None
            return repo_lock.read_bytes(), repo_lock.stat().st_mtime_ns

        before = _snapshot()
        started = time.monotonic()
        try:
            proc = subprocess.run(
                [PYTHON, "-c", code], cwd=str(ROOT), env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=25,
            )
        finally:
            server.close()
        elapsed = time.monotonic() - started

        assert elapsed < 20, f"CLI proxy test 用时 {elapsed:.1f}s"
        assert proc.returncode in (0, 1), proc.stderr
        combined = proc.stdout + proc.stderr
        assert "超时" in combined, combined
        assert _snapshot() == before, "CLI 不应改写仓库 data/.instance.lock"


def test_module_not_collected_as_tests():
    """``backend/proxy_test.py`` 里的 ``test_proxy`` 是 API：

    文件名匹配 ``*_test.py``，模块级 ``__test__ = False`` 必须保留，否则 pytest 会把
    它当用例收集并真实发起外网探测。
    """
    assert proxy_test.__test__ is False


def main() -> int:
    tests = [test_silent_socks_proxy_returns_within_deadline,
             test_repeated_timeouts_do_not_leak_threads_or_fds,
             test_probe_works_inside_running_event_loop,
             test_normal_probe_assembly_unchanged,
             test_cli_proxy_test_does_not_hang,
             test_module_not_collected_as_tests]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {type(exc).__name__}: {exc}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
