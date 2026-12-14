"""
MCP 工具权限：全局开关 + 请求已鉴权标记（ContextVar）传播。

**全程沙盒**：DB 落到 ./tmp，绝不碰真实的 data/credentials.db。

运行：python tests/test_mcp_permissions.py
"""
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

SANDBOX = ROOT / "tmp" / "test_mcp_permissions"

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原、再删沙箱。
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

    pytest 先导入同批所有模块再逐个执行，上一个模块可能已打开指向其它数据库
    （甚至真实 data/）的连接；必须先关旧连接再 init_db()，否则会继续复用旧库。
    """
    _paths._data_dir_override = SANDBOX
    db.DATA_DIR = SANDBOX
    db.DB_PATH = SANDBOX / "probe.db"
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
    db._conn = None
    if reset:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{SANDBOX / 'probe.db'}{suffix}").unlink(missing_ok=True)
    db.init_db()


_activate_sandbox()

from backend.mcp_server import _authenticated_var, _perm_denied  # noqa: E402


def _assert_not_under_tmp():
    tmp = Path(tempfile.gettempdir()).resolve()
    for label, value in (("override", _paths._data_dir_override),
                         ("DATA_DIR", db.DATA_DIR), ("DB_PATH", db.DB_PATH)):
        if value is None:
            continue
        try:
            Path(value).resolve().relative_to(tmp)
        except (OSError, ValueError):
            continue
        raise AssertionError(f"{label} 仍指向系统临时目录: {value}")


def setup_module():
    # 同批其它模块可能已把路径改成自己的沙箱或复原成仓库默认值；重新激活并清库。
    _activate_sandbox(reset=True)
    SANDBOX.mkdir(parents=True, exist_ok=True)
    db.init_db()


def teardown_module():
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    db.DB_PATH = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
    assert _paths._data_dir_override is None, _paths._data_dir_override
    assert db.DATA_DIR == default_dir, db.DATA_DIR
    assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
    _assert_not_under_tmp()
    shutil.rmtree(SANDBOX, ignore_errors=True)


def _in_thread(fn):
    """在**新线程**里跑 fn：ContextVar 在新线程里是默认值，验证不会串线程。"""
    box = {}

    def worker():
        try:
            box["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box["value"]


def _with_auth(fn, enabled: bool = True):
    token = _authenticated_var.set(enabled)
    try:
        return fn()
    finally:
        _authenticated_var.reset(token)


# ── ContextVar 传播 ──────────────────────────────────────

def test_default_is_unauthenticated_in_new_thread():
    assert _in_thread(lambda: _authenticated_var.get()) is False
    _authenticated_var.set(True)
    assert _in_thread(lambda: _authenticated_var.get()) is False
    _authenticated_var.set(False)


# ── 权限检查 ──────────────────────────────────────────────

def test_no_identity_is_denied():
    denied = _with_auth(lambda: _perm_denied("vault_list_credentials"), enabled=False)
    assert isinstance(denied, dict), denied
    assert denied["error"] == "permission_denied"
    assert denied["reason"] == "no_identity"


def test_enabled_tool_passes_when_authenticated():
    db.set_mcp_permission("vault_list_credentials", True)
    assert db.is_tool_enabled("vault_list_credentials")
    assert _with_auth(lambda: _perm_denied("vault_list_credentials")) is None


def test_global_switch_blocks_even_when_authenticated():
    db.set_mcp_permission("vault_get_secret", False)
    denied = _with_auth(lambda: _perm_denied("vault_get_secret"))
    assert denied and denied["reason"] == "global_disabled", denied


def test_permission_round_trip():
    db.set_mcp_permission("vault_list_credentials", True)
    assert db.is_tool_enabled("vault_list_credentials") is True
    db.set_mcp_permission("vault_list_credentials", False)
    assert db.is_tool_enabled("vault_list_credentials") is False
    record = next(p for p in db.list_mcp_permissions()
                  if p["tool_name"] == "vault_list_credentials")
    assert record["enabled"] == 0


if __name__ == "__main__":
    setup_module()
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {type(exc).__name__}: {exc}")
            failed += 1
    teardown_module()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
