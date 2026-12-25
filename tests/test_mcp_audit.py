"""MCP 操作审计：落库、参数脱敏、工具包装。"""
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-mcp-audit-"))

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
    db.DB_PATH = SANDBOX / "credentials.db"
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
    db._conn = None
    if reset:
        for suffix in ("", "-wal", "-shm"):
            (SANDBOX / f"credentials.db{suffix}").unlink(missing_ok=True)
    db.init_db()


_activate_sandbox()

from backend import mcp_audit, mcp_server, plugin_manager  # noqa: E402

_ORIGINAL_PATHS["state_file"] = plugin_manager.STATE_FILE
_ORIGINAL_PATHS["state_cache"] = (
    set(plugin_manager._state_cache) if isinstance(plugin_manager._state_cache, set)
    else plugin_manager._state_cache)
_ORIGINAL_PATHS["state_mtime"] = plugin_manager._state_mtime
_ORIGINAL_PATHS["loaded_modules"] = dict(plugin_manager._loaded_modules)


def _repo_default(value, fallback):
    """导入前值若落在测试临时目录（当前或上一个模块的沙箱），退化为仓库默认。"""
    if value is None:
        return fallback
    try:
        resolved = Path(value).resolve()
    except (OSError, TypeError):
        return fallback
    for root in (Path(tempfile.gettempdir()), ROOT / "tmp"):
        try:
            resolved.relative_to(root.resolve())
        except (OSError, ValueError):
            continue
        return fallback
    return value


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
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None
    plugin_manager.sync_plugins()


def teardown_module():
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    db.DB_PATH = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
    plugin_manager.STATE_FILE = _repo_default(
        _ORIGINAL_PATHS["state_file"], plugin_manager.PLUGINS_DIR / ".state.json")
    plugin_manager._state_cache = _ORIGINAL_PATHS["state_cache"]
    plugin_manager._state_mtime = _ORIGINAL_PATHS["state_mtime"]
    plugin_manager._loaded_modules.clear()
    plugin_manager._loaded_modules.update(_ORIGINAL_PATHS["loaded_modules"])
    assert _paths._data_dir_override is None, _paths._data_dir_override
    assert db.DATA_DIR == default_dir, db.DATA_DIR
    assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
    _assert_not_under_tmp()
    shutil.rmtree(SANDBOX, ignore_errors=True)


def test_record_redacts_sensitive_values():
    db.clear_mcp_operation_logs()
    mcp_audit.record(
        "vault_create_credential",
        {
            "name": "测试",
            "credential_type": "llm_openai",
            "data": {"api_key": "sk-super-secret-value", "base_url": "https://x"},
        },
        result={"ok": True, "credential": {"id": 1, "api_key": "sk-super-secret-value"}},
        duration_ms=12,
        client_ip="10.0.0.5",
    )
    rows = db.list_mcp_operation_logs()
    assert len(rows) == 1
    row = rows[0]
    assert row["tool"] == "vault_create_credential"
    assert row["operation"] == "创建凭据"
    assert row["client_ip"] == "10.0.0.5"
    assert "sk-super-secret-value" not in row["params_preview"]
    assert "sk-super-secret-value" not in row["result_preview"]
    assert '"***"' in row["params_preview"]
    assert '"***"' in row["result_preview"]
    assert row["status"] == "ok"
    assert row["duration_ms"] == 12


def test_get_secret_result_is_redacted():
    """vault_get_secret 的键名可能是 value/data，返回值必须整体当密文处理。"""
    db.clear_mcp_operation_logs()
    mcp_audit.record(
        "vault_get_secret",
        {"credential_id": 1, "field": "value"},
        result={"field": "value", "value": "sk-direct-secret"},
        client_ip="127.0.0.1",
    )
    row = db.list_mcp_operation_logs()[0]
    assert "sk-direct-secret" not in row["result_preview"]
    assert '"***"' in row["result_preview"]

    # 短密文同样要打码（MIN_SECRET_LEN 不适用于 get_secret 的返回值）
    db.clear_mcp_operation_logs()
    mcp_audit.record("vault_get_secret", {"credential_id": 1},
                     result={"data": {"pin": "1234", "hint": "x"}}, client_ip="127.0.0.1")
    row = db.list_mcp_operation_logs()[0]
    assert "1234" not in row["result_preview"]
    assert '"pin": "***"' in row["result_preview"]


def test_url_userinfo_is_redacted():
    db.clear_mcp_operation_logs()
    mcp_audit.record(
        "vault_create_proxy",
        {"name": "x", "url": "socks5://alice:pa55word@127.0.0.1:1080"},
        result={"ok": True, "proxy": {"url": "socks5://alice:pa55word@127.0.0.1:1080"}},
        client_ip="127.0.0.1",
    )
    row = db.list_mcp_operation_logs()[0]
    assert "pa55word" not in row["params_preview"] and "alice" not in row["params_preview"]
    assert "pa55word" not in row["result_preview"] and "alice" not in row["result_preview"]
    assert "socks5://***@127.0.0.1:1080" in row["params_preview"]


def test_error_message_is_redacted():
    db.clear_mcp_operation_logs()
    mcp_audit.record(
        "vault_verify_credential",
        {"credential_id": 1, "api_key": "sk-another-secret"},
        result={"error": "bad key sk-another-secret"},
        duration_ms=9,
    )
    row = db.list_mcp_operation_logs()[0]
    assert row["status"] == "error"
    assert "sk-another-secret" not in row["message"]
    assert "sk-another-secret" not in row["params_preview"]


def test_tool_wrapper_writes_audit_row():
    db.clear_mcp_operation_logs()
    db.set_mcp_permission("vault_list_credentials", True)
    app = mcp_server._build_mcp_app()

    async def call():
        token = mcp_server._authenticated_var.set(True)
        ip_token = mcp_audit.client_ip_var.set("192.0.2.10")
        try:
            return await app.call_tool("vault_list_credentials", {})
        finally:
            mcp_audit.client_ip_var.reset(ip_token)
            mcp_server._authenticated_var.reset(token)

    result = asyncio.run(call())
    assert result is not None
    rows = db.list_mcp_operation_logs()
    assert any(row["tool"] == "vault_list_credentials"
               and row["operation"] == "查询凭据列表"
               and row["client_ip"] == "192.0.2.10"
               and row["result_preview"]
               for row in rows), rows


def test_list_tools_skip_duplicated_structured_output():
    """列表工具不再声明 outputSchema / structuredContent。

    SDK 会按返回注解把整份列表**再序列化一遍**塞进 structuredContent，
    与逐条 text 块重复（457 条凭据时约多 210KB）。列表工具应只有 text 块。
    """
    db.set_mcp_permission("vault_list_plugins", True)
    app = mcp_server._build_mcp_app()

    async def call():
        token = mcp_server._authenticated_var.set(True)
        try:
            tools = {t.name: t for t in await app.list_tools()}
            assert not tools["vault_list_plugins"].output_schema
            result = await app.call_tool("vault_list_plugins", {})
        finally:
            mcp_server._authenticated_var.reset(token)
        return result

    result = asyncio.run(call())
    assert result.structured_content is None
    assert len(result.content) > 0


def test_large_params_fit_limit():
    db.clear_mcp_operation_logs()
    mcp_audit.record("vault_create_group", {"description": "a" * 6100}, duration_ms=1)
    row = db.list_mcp_operation_logs()[0]
    params = db.get_mcp_operation_log(row["id"])["params"]
    assert len(params) <= 6000
    assert json.loads(params)["preview"].endswith("…")


def test_large_list_result_capped_before_redaction():
    """列表结果先裁到预览容量再脱敏/序列化：2000 条列表不该整份深拷贝一遍。"""
    db.clear_mcp_operation_logs()
    rows = [{"id": i, "name": f"row-{i}"} for i in range(500)]
    mcp_audit.record("vault_list_credentials", {}, result=rows, duration_ms=1)
    row = db.list_mcp_operation_logs()[0]
    full = db.get_mcp_operation_log(row["id"])
    assert len(full["result"]) <= mcp_audit._RESULT_LIMIT
    assert "共 500 条" in full["result"]
    assert "row-49" in full["result"] and "row-400" not in full["result"]


def test_client_ip_extraction():
    from starlette.datastructures import Headers

    scope = {"client": ("10.1.2.3", 4567)}
    assert mcp_server._client_ip(scope, Headers({})) == "10.1.2.3"
    assert (mcp_server._client_ip(scope, Headers({"x-forwarded-for": "8.8.8.8, 10.0.0.1"}))
            == "10.1.2.3 (xff: 8.8.8.8)")
    assert mcp_server._client_ip({"client": None}, Headers({})) == ""


def test_list_returns_previews_and_detail_returns_full():
    db.clear_mcp_operation_logs()
    long_text = "x" * 400
    mcp_audit.record("vault_list_credentials", {"search": long_text},
                     result={"note": long_text}, duration_ms=1)
    row = db.list_mcp_operation_logs()[0]
    assert len(row["params_preview"]) <= 200
    assert len(row["result_preview"]) <= 200
    full = db.get_mcp_operation_log(row["id"])
    assert full and long_text in full["params"] and long_text in full["result"]
    assert db.get_mcp_operation_log(999999) is None


def test_retention_keeps_latest_rows():
    db.clear_mcp_operation_logs()
    old_max = db._MCP_LOG_MAX
    db._MCP_LOG_MAX = 3
    try:
        for i in range(5):
            mcp_audit.record("vault_list_groups", {"i": i}, result=[], duration_ms=1)
        rows = db.list_mcp_operation_logs(limit=10)
        assert len(rows) == 3
        assert [row["params_preview"] for row in rows] == [
            '{"i": 4}', '{"i": 3}', '{"i": 2}',
        ]
    finally:
        db._MCP_LOG_MAX = old_max
        db.clear_mcp_operation_logs()


def test_search_and_clear():
    db.clear_mcp_operation_logs()
    mcp_audit.record("vault_list_groups", {}, result=[], duration_ms=1, client_ip="192.0.2.10")
    mcp_audit.record("vault_list_plugins", {}, result=[], duration_ms=1)
    assert len(db.list_mcp_operation_logs(search="分组")) == 1
    assert len(db.list_mcp_operation_logs(search="192.0.2.10")) == 1
    assert db.clear_mcp_operation_logs() == 2
    assert db.list_mcp_operation_logs() == []


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    setup_module()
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
        teardown_module()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
