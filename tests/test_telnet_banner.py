"""Telnet Banner 操作测试（本地最小服务器，不联网、不登录）。

运行：.venv/bin/python tests/test_telnet_banner.py
"""
import shutil
import socketserver
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

# 插件经 remote_common.open_socket → plugin_sdk.proxy() → anonymous.enabled() →
# database.get_conn() 会打开凭据库。先把数据目录重定向到沙箱，再导入 backend，
# 避免测试创建/改写仓库真实的 data/credentials.db。
SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-telnet-"))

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

telnet_plugin = load_plugin_module(ROOT / "plugins" / "remote" / "telnet", "remote_telnet")


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接（并清掉可能被其它模块用过的库）。
    _activate_sandbox(reset=True)


class _BannerHandler(socketserver.StreamRequestHandler):
    banner = b"Mock Telnet Device\r\nLast login: never\r\nlogin: "

    def handle(self):
        self.rfile.readline()  # banner 操作只会发一行回车
        if self.banner:
            self.wfile.write(self.banner)
            self.wfile.flush()
        time.sleep(1.2)


class _SilentHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.rfile.readline()
        time.sleep(1.2)


class _Server:
    def __init__(self, handler):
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
    return {"host": "127.0.0.1", "port": str(port), "timeout": "1"}


def test_actions_need_host_only():
    assert telnet_plugin.actions({}) == []
    actions = telnet_plugin.actions({"host": "127.0.0.1"})
    assert [item["id"] for item in actions] == ["banner"]
    assert actions[0]["kind"] == "form"
    assert actions[0]["fields"] == []
    assert not actions[0].get("write")


def test_banner_reads_initial_output():
    server = _Server(_BannerHandler)
    try:
        result = telnet_plugin.run_action("banner", {}, _data(server.port))
    finally:
        server.stop()
    assert result["ok"] is True, result
    assert "Mock Telnet Device" in result["output"]
    assert "login:" in result["output"]
    # 只发回车、不提交任何凭据：服务端没有收到用户名/密码
    assert "admin" not in result["output"]


def test_banner_without_output_is_reported():
    server = _Server(_SilentHandler)
    try:
        result = telnet_plugin.run_action("banner", {}, _data(server.port))
    finally:
        server.stop()
    assert result["ok"] is True, result
    assert "未收到任何 banner" in result["output"]


def test_banner_validation_and_unknown_action():
    assert "主机" in telnet_plugin.run_action("banner", {}, {})["error"]
    assert "端口" in telnet_plugin.run_action("banner", {}, {"host": "127.0.0.1", "port": "0"})["error"]
    assert telnet_plugin.run_action("nope", {}, {"host": "127.0.0.1"}) == {
        "ok": False, "error": "未知操作"}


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
