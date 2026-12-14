"""FTP 目录浏览 / 下载操作测试（本地最小 FTP 服务器，不联网）。

运行：.venv/bin/python tests/test_ftp_actions.py
"""
import ftplib
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

# 插件经 remote_common.open_socket → plugin_sdk.proxy() → anonymous.enabled() →
# database.get_conn() 会打开凭据库。先把数据目录重定向到沙箱，再导入 backend，
# 避免测试创建/改写仓库真实的 data/credentials.db。
SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-ftp-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原再删沙箱，避免同进程聚合测试残留
# 指向已删除目录的全局状态。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}
_paths._data_dir_override = SANDBOX

from backend import database as db  # noqa: E402

_ORIGINAL_PATHS["data_dir"] = db.DATA_DIR
_ORIGINAL_PATHS["db_path"] = db.DB_PATH


def _activate_sandbox(reset=False):
    """把 db 全局路径指回本模块沙箱并重建连接。

    pytest 会先导入同批所有测试模块、再逐个执行；上一个模块可能已经打开了指向
    其它数据库（甚至真实 data/）的连接。这里必须先关掉旧连接再 init_db()，
    否则 get_conn() 会继续复用旧库。setup_module 里会再次调用，防止前一个模块
    的 teardown 已经把全局路径复原成仓库默认值。

    reset=True 用于 setup：先删沙箱库再建，避免读到其它模块写入的主密码等状态。
    """
    _paths._data_dir_override = SANDBOX
    db.DATA_DIR = SANDBOX
    db.DB_PATH = SANDBOX / "credentials.db"
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
    db._conn = None
    if reset:
        for suffix in ("", "-wal", "-shm"):
            (SANDBOX / f"credentials.db{suffix}").unlink(missing_ok=True)
    db.init_db()


_activate_sandbox()

from backend.plugin_base import load_plugin_module  # noqa: E402

ftp_plugin = load_plugin_module(ROOT / "plugins" / "remote" / "ftp", "remote_ftp")


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接（并清掉可能被其它模块用过的库）。
    _activate_sandbox(reset=True)

DATA = {
    "data.txt": b"hello",
    "big.bin": b"x" * 200_000,
    "meg.bin": b"x" * (1024 * 1024),
    "sub": None,
}
MLSD_LINES = (
    b"type=file;size=5;modify=20240102030405; data.txt\r\n"
    b"type=dir;modify=20240102030405; sub\r\n"
)
NLST_LINES = b"data.txt\r\nsub\r\nsubdir/\r\n"
LIST_LINES = (
    b"-rw-r--r-- 1 ftp ftp 5 Jan 02 03:04 data.txt\r\n"
    b"drwxr-xr-x 2 ftp ftp 4096 Jan 02 03:04 sub\r\n"
    b"-rw-r--r-- 1 ftp ftp 200000 Jan 02 03:04 big.bin\r\n"
)


class _FtpHandler(socketserver.StreamRequestHandler):
    mlsd_supported = True
    size_supported = True
    list_supported = False

    def setup(self):
        super().setup()
        self.data_listener = None

    def _respond(self, line: str):
        self.wfile.write(line.encode("utf-8") + b"\r\n")
        self.wfile.flush()

    def _open_data(self):
        if self.data_listener is not None:
            self.data_listener.close()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)
        self.data_listener = listener
        port = listener.getsockname()[1]
        self._respond(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 0xFF})")

    def _send_data(self, payload: bytes):
        self._respond("150 Opening data connection")
        try:
            conn, _ = self.data_listener.accept()
            conn.settimeout(5)
            conn.sendall(payload)
            conn.close()
        except OSError:
            self._respond("426 Transfer aborted")
            return
        finally:
            if self.data_listener is not None:
                self.data_listener.close()
                self.data_listener = None
        self._respond("226 Transfer complete")

    def handle(self):
        self._respond("220 Mock FTP ready")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            command = line.decode("utf-8", "replace").strip("\r\n")
            verb, _, arg = command.partition(" ")
            verb = verb.upper()
            if verb == "USER":
                self._respond("331 Password required")
            elif verb == "PASS":
                self._respond("230 Logged in")
            elif verb == "TYPE":
                self._respond("200 Type set")
            elif verb == "PASV":
                self._open_data()
            elif verb == "CWD":
                name = arg.strip("/").rsplit("/", 1)[-1]
                if name in ("sub", "subdir"):
                    self._respond("250 Directory changed")
                else:
                    self._respond("550 Not a directory")
            elif verb == "SIZE":
                if not self.size_supported:
                    self._respond("500 SIZE not implemented")
                    continue
                content = DATA.get(arg.lstrip("/"))
                if content is None:
                    self._respond("550 Not a regular file")
                else:
                    self._respond(f"213 {len(content)}")
            elif verb == "MLSD":
                if self.mlsd_supported:
                    self._send_data(MLSD_LINES)
                else:
                    self._respond("500 MLSD not implemented")
            elif verb == "LIST":
                if self.list_supported:
                    self._send_data(LIST_LINES)
                else:
                    self._respond("500 LIST not implemented")
            elif verb == "NLST":
                self._send_data(NLST_LINES)
            elif verb == "RETR":
                content = DATA.get(arg.lstrip("/"))
                if content is None:
                    self._respond("550 No such file")
                else:
                    self._send_data(content)
            elif verb == "QUIT":
                self._respond("221 Bye")
                return
            else:
                self._respond("200 OK")


class _Server:
    def __init__(self, mlsd_supported=True, size_supported=True, list_supported=False):
        handler = type("Handler", (_FtpHandler,), {
            "mlsd_supported": mlsd_supported,
            "size_supported": size_supported,
            "list_supported": list_supported,
        })
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _data(port: int) -> dict:
    return {
        "host": "127.0.0.1", "port": str(port), "username": "admin",
        "password": "secret", "tls": "none", "timeout": "5",
    }


def test_actions_require_host_and_declare_download():
    assert ftp_plugin.actions({}) == []
    actions = ftp_plugin.actions({"host": "127.0.0.1"})
    ids = [item["id"] for item in actions]
    assert ids == ["list_dir", "download"]
    listing = actions[0]
    assert listing["kind"] == "list"
    assert [col["key"] for col in listing["columns"]] == ["name", "type", "size", "modified"]
    assert listing["row_actions"][0]["params"] == {"path": "$row.path"}
    download = actions[1]
    assert download["save_to"] == {"key": "save_path", "default_name": "$row.name"}
    assert download["progress"] is True


def test_list_dir_uses_mlsd_facts():
    server = _Server(mlsd_supported=True)
    try:
        result = ftp_plugin.run_action("list_dir", {"path": "/"}, _data(server.port))
    finally:
        server.stop()
    assert result["ok"] is True, result
    rows = {row["name"]: row for row in result["rows"]}
    assert rows["data.txt"]["type"] == "文件"
    assert rows["data.txt"]["size"] == 5
    assert rows["data.txt"]["modified"] == "2024-01-02 03:04:05"
    assert rows["data.txt"]["path"] == "/data.txt"
    assert rows["sub"]["type"] == "文件夹"
    assert "path" not in rows["sub"]  # 目录行没有下载入口


def test_list_dir_uses_list_when_mlsd_unavailable():
    server = _Server(mlsd_supported=False, list_supported=True)
    try:
        result = ftp_plugin.run_action("list_dir", {"path": "/"}, _data(server.port))
    finally:
        server.stop()
    assert result["ok"] is True, result
    rows = {row["name"]: row for row in result["rows"]}
    assert rows["data.txt"]["type"] == "文件"
    assert rows["data.txt"]["size"] == 5
    assert rows["data.txt"]["path"] == "/data.txt"
    assert rows["sub"]["type"] == "文件夹"
    assert "path" not in rows["sub"]
    assert "big.bin" in rows


def test_list_dir_falls_back_to_nlst_and_identifies_dirs():
    server = _Server(mlsd_supported=False)
    try:
        result = ftp_plugin.run_action("list_dir", {}, _data(server.port))
    finally:
        server.stop()
    assert result["ok"] is True, result
    rows = {row["name"]: row for row in result["rows"]}
    assert set(rows) == {"data.txt", "sub", "subdir"}
    # SIZE 返回字节数 ⇒ 确认是文件，保留下载路径
    assert rows["data.txt"]["type"] == "文件"
    assert rows["data.txt"]["size"] == 5
    assert rows["data.txt"]["path"] == "/data.txt"
    # SIZE 回 550 / 名字带尾斜杠 ⇒ 目录，行内不带 path（前端不渲染「下载」）
    assert rows["sub"]["type"] == "文件夹"
    assert "path" not in rows["sub"]
    assert rows["subdir"]["type"] == "文件夹"
    assert "path" not in rows["subdir"]


def test_nlst_unknown_entry_has_no_download():
    """SIZE 不支持时无法确认类型：宁可不给下载，也不对目录误发 RETR。"""
    server = _Server(mlsd_supported=False, size_supported=False)
    try:
        result = ftp_plugin.run_action("list_dir", {}, _data(server.port))
    finally:
        server.stop()
    assert result["ok"] is True, result
    rows = {row["name"]: row for row in result["rows"]}
    assert rows["data.txt"]["type"] == "未知"
    assert "path" not in rows["data.txt"]
    assert rows["sub"]["type"] == "未知"
    assert "path" not in rows["sub"]


def test_download_streams_to_atomic_target():
    server = _Server()
    tmp = tempfile.TemporaryDirectory(prefix="kr-ftp-")
    try:
        target = Path(tmp.name) / "saved.txt"
        result = ftp_plugin.run_action(
            "download", {"path": "/data.txt", "save_path": str(target)}, _data(server.port))
        assert result["ok"] is True, result
        assert target.read_bytes() == b"hello"
        assert not Path(str(target) + ".part").exists()
        assert str(target) in result["output"]
    finally:
        tmp.cleanup()
        server.stop()


def test_download_reports_throttled_progress_and_cancels_cleanly():
    server = _Server()
    tmp = tempfile.TemporaryDirectory(prefix="kr-ftp-")

    class _FrozenClock:
        """冻结时间，让进度只由 256KB 阈值触发，断言可确定。"""

        @staticmethod
        def monotonic():
            return 1000.0

    try:
        target = Path(tmp.name) / "meg.bin"
        progress = []

        def on_progress(current, total, text=""):
            progress.append((current, total))

        with patch.object(ftp_plugin, "time", _FrozenClock):
            result = ftp_plugin.stream_action(
                "download", {"path": "/meg.bin", "save_path": str(target)},
                _data(server.port), None, on_progress=on_progress)
        assert result["ok"] is True, result
        assert target.stat().st_size == 1024 * 1024
        assert progress, "应有节流后的进度上报"
        advances = [current for current, _ in progress]
        # 除末次补报外，每次推进至少 256KB（不再按 64KB 块逐次推送）
        previous = 0
        for current in advances[:-1]:
            assert current - previous >= 256 * 1024, advances
            previous = current
        assert advances[-1] == 1024 * 1024
        assert len(advances) <= 6, advances  # 1MB / 256KB + 末次补报
        assert all(total == 1024 * 1024 for _, total in progress)

        cancel_target = Path(tmp.name) / "cancelled.bin"
        calls = {"n": 0}

        def should_cancel():
            calls["n"] += 1
            return calls["n"] > 1  # 第一块写入后取消

        result = ftp_plugin.stream_action(
            "download", {"path": "/meg.bin", "save_path": str(cancel_target)},
            _data(server.port), None, should_cancel=should_cancel)
        assert result["ok"] is False
        assert "取消" in result["error"]
        assert not cancel_target.exists()
        assert not Path(str(cancel_target) + ".part").exists()
    finally:
        tmp.cleanup()
        server.stop()


def test_download_retr_failure_cleans_part():
    server = _Server()
    tmp = tempfile.TemporaryDirectory(prefix="kr-ftp-")
    try:
        target = Path(tmp.name) / "missing.txt"
        result = ftp_plugin.run_action(
            "download", {"path": "/missing.txt", "save_path": str(target)}, _data(server.port))
        assert result["ok"] is False
        assert "550" in result["error"] or "命令被拒绝" in result["error"]
        assert not target.exists()
        assert not Path(str(target) + ".part").exists()
    finally:
        tmp.cleanup()
        server.stop()


def test_download_local_open_error_is_not_network_error():
    server = _Server()
    try:
        target = "/nonexistent-kr-dir/output.txt"
        result = ftp_plugin.run_action(
            "download", {"path": "/data.txt", "save_path": target}, _data(server.port))
    finally:
        server.stop()
    assert result["ok"] is False
    assert "本地写入失败" in result["error"]
    assert "连接失败" not in result["error"]


def test_download_nul_in_save_path_reports_local_error():
    """保存路径含 NUL 时 open 抛 ValueError，应提示保存路径非法而非英文异常。"""
    server = _Server()
    tmp = tempfile.TemporaryDirectory(prefix="kr-ftp-")
    try:
        target = str(Path(tmp.name) / "bad\x00name.txt")
        result = ftp_plugin.run_action(
            "download", {"path": "/data.txt", "save_path": target}, _data(server.port))
    finally:
        tmp.cleanup()
        server.stop()
    assert result == {
        "ok": False,
        "error": "本地写入失败：保存路径包含非法字符",
    }


def test_download_replace_failure_keeps_part():
    server = _Server()
    tmp = tempfile.TemporaryDirectory(prefix="kr-ftp-")
    try:
        target = Path(tmp.name) / "saved.txt"
        with patch.object(ftp_plugin.os, "replace", side_effect=OSError("disk full")):
            result = ftp_plugin.run_action(
                "download", {"path": "/data.txt", "save_path": str(target)},
                _data(server.port))
        part = Path(str(target) + ".part")
        assert result["ok"] is False
        assert "本地写入失败" in result["error"]
        assert str(part) in result["error"]
        # 已完成的数据必须留给用户，不能被当作失败清掉
        assert part.read_bytes() == b"hello"
        assert not target.exists()
    finally:
        tmp.cleanup()
        server.stop()


def test_download_rejects_directory_and_injection():
    data = {"host": "127.0.0.1", "port": "21"}
    assert "目录" in ftp_plugin.run_action(
        "download", {"path": "/sub/", "save_path": "x"}, data)["error"]
    assert "非法字符" in ftp_plugin.run_action(
        "download", {"path": "/a\r\nDELE b", "save_path": "x"}, data)["error"]
    assert "保存路径" in ftp_plugin.run_action(
        "download", {"path": "/a", "save_path": ""}, data)["error"]


def test_ftps_calls_prot_p():
    """显式 / 隐式 FTPS 必须保护数据通道（PROT P）。"""
    original = ftp_plugin.ftp_client

    class FakeFTP:
        def __init__(self):
            self.protected = False
            self.login_done = False

        def connect(self, host, port):
            return "220 ok"

        def set_pasv(self, value):
            self.passive = value

        def login(self, user, password):
            self.login_done = True

        def prot_p(self):
            self.protected = True

        def quit(self):
            return "221 bye"

        def close(self):
            pass

    try:
        for mode in ("explicit", "implicit"):
            fake = FakeFTP()
            ftp_plugin.ftp_client = lambda _mode, _timeout, f=fake: f
            try:
                ftp_plugin._open_ftp({"host": "127.0.0.1", "port": "21", "tls": mode})
            finally:
                ftp_plugin.ftp_client = original
            assert fake.login_done
            assert fake.protected, mode
    finally:
        ftp_plugin.ftp_client = original


def test_data_channel_uses_tunneled_open_socket():
    """数据连接必须和控制在同一条代理隧道里（ntransfercmd 不能用裸 create_connection）。"""
    sys.path.insert(0, str(ROOT / "plugins" / "remote"))
    import remote_common  # noqa: E402

    server = _Server(mlsd_supported=True)
    calls = []
    original = remote_common.open_socket

    def recording(host, port, timeout):
        calls.append((host, port))
        return original(host, port, timeout)

    remote_common.open_socket = recording
    try:
        result = ftp_plugin.run_action("list_dir", {"path": "/"}, _data(server.port))
    finally:
        remote_common.open_socket = original
        server.stop()
    assert result["ok"] is True, result
    ports = [port for _host, port in calls]
    assert calls[0][1] == server.port, calls       # 控制连接
    assert any(port != server.port for port in ports), calls  # 数据连接也走了 open_socket


def _fake_pasv_ftp(host, peer_ip):
    """构造一个只实现 PASV 握手所需接口的 TunneledFTP 实例（不建真实连接）。"""
    sys.path.insert(0, str(ROOT / "plugins" / "remote"))
    import remote_common  # noqa: E402

    class _Sock:
        def getpeername(self):
            return (peer_ip, 1080)

    ftp = object.__new__(remote_common.TunneledFTP)
    ftp.host = host
    ftp.af = socket.AF_INET
    ftp.timeout = 5
    ftp.passiveserver = True
    ftp.sock = _Sock()
    ftp.commands = []

    def sendcmd(cmd):
        ftp.commands.append(cmd)
        if cmd == "PASV":
            # 恶意服务器：把数据连接指向云元数据地址。
            return "227 Entering Passive Mode (169,254,169,254,195,80)"
        return "125 Data connection already open"

    ftp.sendcmd = sendcmd
    return ftp


def _pasv_data_host_and_port(ftp, proxy_url):
    sys.path.insert(0, str(ROOT / "plugins" / "remote"))
    import remote_common  # noqa: E402

    calls = []

    class _Conn:
        def close(self):
            pass

    def fake_open_socket(host, port, timeout):
        calls.append((host, port))
        return _Conn()

    with patch.object(remote_common, "sdk_proxy", return_value=proxy_url), \
            patch.object(remote_common, "open_socket", side_effect=fake_open_socket):
        remote_common._tunneled_ntransfercmd(ftp, "LIST")
    assert "PASV" in ftp.commands
    return calls


def test_pasv_host_not_trusted_through_proxy():
    """代理模式下 227 里的主机必须被忽略，否则代理会被当作 SSRF 跳板。"""
    ftp = _fake_pasv_ftp("ftp.example.test", "198.51.100.7")  # 对端是代理地址
    calls = _pasv_data_host_and_port(ftp, "socks5://127.0.0.1:1080")
    assert calls == [("ftp.example.test", (195 << 8) + 80)], calls
    host, port = calls[0]
    assert host != "169.254.169.254"
    assert port == 50000  # 端口仍取自 227 的 (195,80)


def test_pasv_direct_mode_uses_control_peer():
    """直连时用控制连接对端地址，同样不采用 227 里服务器给的主机。"""
    ftp = _fake_pasv_ftp("ftp.example.test", "203.0.113.10")
    calls = _pasv_data_host_and_port(ftp, "")
    assert calls == [("203.0.113.10", 50000)], calls


def test_nlst_truncates_and_reports_has_more():
    class FakeFTP:
        def nlst(self, path):
            return [f"f{i}.txt" for i in range(600)]

        def size(self, full):
            return 1

    rows, truncated = ftp_plugin._nlst_rows(FakeFTP(), "/")
    assert len(rows) == 500
    assert truncated is True


def test_nlst_550_without_cwd_is_unknown_not_dir():
    class FakeFTP:
        def nlst(self, path):
            return ["maybe-file.txt"]

        def size(self, full):
            raise ftplib.error_perm("550 SIZE not in ASCII mode")

        def cwd(self, path):
            raise ftplib.error_perm("550 Not a directory")

    rows, truncated = ftp_plugin._nlst_rows(FakeFTP(), "/")
    assert truncated is False
    assert rows[0]["type"] == "未知"
    assert "path" not in rows[0]


def test_unknown_action():
    assert ftp_plugin.run_action("nope", {}, {}) == {"ok": False, "error": "未知操作"}


def _teardown():
    """关闭沙箱 DB 连接并复原仓库默认路径（必须在删除沙箱之前调用）。"""
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    restored_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    restored_data = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    restored_db = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
    _paths._data_dir_override = restored_override
    db.DATA_DIR = restored_data
    db.DB_PATH = restored_db
    assert _paths._data_dir_override == restored_override, _paths._data_dir_override
    assert db.DATA_DIR == restored_data, db.DATA_DIR
    assert db.DB_PATH == restored_db, db.DB_PATH
    if restored_override is None:
        # 导入前无自定义数据目录时，必须回到仓库默认值而不是已删除的沙箱。
        assert db.DATA_DIR == default_dir, db.DATA_DIR
        assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
    shutil.rmtree(SANDBOX, ignore_errors=True)


teardown_module = _teardown


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    try:
        for test in tests:
            try:
                test()
                print(f"  PASS  {test.__name__}")
                passed += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  FAIL  {test.__name__}: {exc}")
                failed += 1
    finally:
        _teardown()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
