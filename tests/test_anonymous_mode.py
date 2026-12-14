"""匿名模式契约测试（独立沙箱，不联网）。

覆盖：
1. 开启后，未配置代理的验证 / 操作 / 能力探测 / 模型列表在发起前被拒绝；
2. 显式直连即使有环境代理也被拒绝；
3. 环境里有代理时不再拦截；
4. 关闭后恢复。

运行：.venv/bin/python tests/test_anonymous_mode.py
"""
import base64
import os
import shutil
import socket
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-anon-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 时先复原、再删沙箱，避免同进程聚合测试
# 残留指向已删除目录的全局状态。
_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

# 日志等模块在导入时固化目录；先重定向数据目录，避免写真实 data/。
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

    reset=True 用于 setup：同批里未隔离的模块可能在本模块导入后、setup 前就用
    本模块的沙箱库跑过（因为 db 全局路径是共享的），先删库再建可避免读到它们
    写入的主密码等状态。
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

from backend import anonymous, api, plugin_manager, proxy_store  # noqa: E402
from backend import vault_proxy_ctx as ctx  # noqa: E402

_PROXY_ENV = ("VAULT_PROXY", "ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy")

# setup_module 保存的 plugin_manager 原始状态；teardown_module 用它复原，
# 避免同进程聚合测试时把仓库级 STATE_FILE 和启停缓存泄漏给后续用例。
_ORIGINAL_STATE = {}


def _clear_env():
    for key in _PROXY_ENV:
        os.environ.pop(key, None)


def _snapshot_attr(module, name):
    """记录属性是否存在、原引用，以及可变容器的内容副本（None 也照原样）。"""
    if not hasattr(module, name):
        return {"existed": False}
    value = getattr(module, name)
    contents = None
    if isinstance(value, dict):
        contents = ("dict", dict(value))
    elif isinstance(value, set):
        contents = ("set", set(value))
    elif isinstance(value, list):
        contents = ("list", list(value))
    return {"existed": True, "value": value, "contents": contents}


def _restore_attr(module, name, snapshot):
    """恢复原引用；原容器若被就地修改，连内容一起还原。"""
    if not snapshot["existed"]:
        if hasattr(module, name):
            delattr(module, name)
        return
    value = snapshot["value"]
    contents = snapshot["contents"]
    if contents is not None:
        kind, items = contents
        try:
            if kind == "dict":
                value.clear()
                value.update(items)
            elif kind == "set":
                value.clear()
                value.update(items)
            elif kind == "list":
                value[:] = items
        except Exception:  # noqa: BLE001 - 原对象已不可变时退化为副本重建
            value = {"dict": dict, "set": set, "list": list}[kind](items)
    setattr(module, name, value)


def _restore_paths():
    """关闭沙箱 DB 连接并复原全局路径（必须在删除沙箱之前调用）。"""
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    db.DB_PATH = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接；先清掉可能被其它模块用过的库。
    _activate_sandbox(reset=True)
    _clear_env()
    # 先保存仓库级原始状态，再重定向到沙箱。
    _ORIGINAL_STATE.clear()
    for name in ("STATE_FILE", "_state_cache", "_state_mtime", "_loaded_modules"):
        _ORIGINAL_STATE[name] = _snapshot_attr(plugin_manager, name)
    # 插件启停状态是仓库级的 plugins/.state.json：把状态文件重定向到沙箱。
    # 沙箱里没有该文件 = 全部启用；测试结束后仓库状态文件完全不被触碰。
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None


def teardown_module():
    try:
        # 先把 plugin_manager 复原（引用与容器内容），再复原路径、清理沙箱。
        for name in ("STATE_FILE", "_state_cache", "_state_mtime", "_loaded_modules"):
            snapshot = _ORIGINAL_STATE.get(name)
            if snapshot is not None:
                _restore_attr(plugin_manager, name, snapshot)
        # 复原后必须指回仓库默认值，而不是已删除的 /tmp 沙箱。
        _restore_paths()
        assert _paths._data_dir_override is None, _paths._data_dir_override
        assert db.DATA_DIR == _paths.default_data_dir(), db.DATA_DIR
        assert db.DB_PATH == _paths.default_data_dir() / "credentials.db", db.DB_PATH
        original = _ORIGINAL_STATE.get("STATE_FILE", {}).get("value")
        restored = getattr(plugin_manager, "STATE_FILE", None)
        if original is not None:
            assert restored == original, (restored, original)
        print(f"  [teardown] 数据目录已复原 -> {db.DATA_DIR}，"
              f"插件状态 -> {restored}")
    finally:
        _ORIGINAL_STATE.clear()
        shutil.rmtree(SANDBOX, ignore_errors=True)
        _clear_env()


def test_anonymous_blocks_direct_verify_and_action():
    _clear_env()
    assert api.set_anonymous_mode(True)["enabled"] is True

    reason = anonymous.blocked_reason({"api_key": "x"}, "llm_openai")
    assert "匿名模式" in reason

    verify = plugin_manager.verify_credential("llm_openai", {
        "base_url": "https://example.com/v1", "api_key": "x",
    })
    assert verify.status == "error"
    assert "匿名模式" in verify.message

    action = plugin_manager.run_plugin_action("llm_openai", "chat", {}, {
        "base_url": "https://example.com/v1", "api_key": "x",
    })
    assert action.get("ok") is False
    assert "匿名模式" in action.get("error", "")

    caps = plugin_manager.plugin_capabilities("llm_openai", {"api_key": "x"})
    assert caps["error"] is True and caps["available"] == []
    assert "匿名模式" in caps["note"]

    assert plugin_manager.plugin_models("llm_openai", {"api_key": "x"}) == []


def test_explicit_direct_is_blocked_even_with_env_proxy():
    _clear_env()
    api.set_anonymous_mode(True)
    os.environ["VAULT_PROXY"] = "socks5://127.0.0.1:9"
    try:
        data = {"_proxy_mode": "direct"}
        assert anonymous.blocked_reason(data, "llm_openai")
        # 未显式直连的凭据会跟随环境代理，不应被拦截
        assert anonymous.blocked_reason({}, "llm_openai") == ""
        assert proxy_store.effective_url(ctx.UNSET) == "socks5://127.0.0.1:9"
    finally:
        _clear_env()


def test_global_proxy_in_db_is_used_even_without_env_sync():
    """库里配了全局代理、进程环境变量没同步（MCP / 子进程 / 改完设置未同步）时不能误判直连。"""
    _clear_env()
    api.set_anonymous_mode(True)
    created = proxy_store.create_proxy("anon-global", "socks5://127.0.0.1:1080")
    pid = created["id"]
    proxy_store.set_global_proxy(pid)
    # 模拟「另一个进程」：设置写进了共享库，但本进程环境里没有 VAULT_PROXY
    _clear_env()
    try:
        assert proxy_store.global_proxy_id() == str(pid)
        assert anonymous.blocked_reason({}, "llm_openai") == ""
        # 真正发请求的上下文必须是同一个出口（否则「检查通过」但实际直连）
        with proxy_store.credential_proxy_scope({}, "llm_openai") as outlet:
            assert outlet == "socks5://127.0.0.1:1080"
            assert ctx.current() == "socks5://127.0.0.1:1080"
    finally:
        proxy_store.set_global_proxy(None)
        _clear_env()


def _rsa_key_pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _ec_key_pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _telegram_session():
    """按 Telethon StringSession 布局构造一段合法会话串。"""
    blob = struct.pack(
        ">B4sH256s", 2, socket.inet_aton("149.154.167.51"), 443, b"\x11" * 256)
    return "1" + base64.urlsafe_b64encode(blob).decode().rstrip("=")


def test_local_plugins_and_actions_are_not_blocked():
    """匿名模式只拦真正联网的路径；插件声明的本地 verify / action 必须放行。"""
    _clear_env()
    api.set_anonymous_mode(True)
    plugin_manager.sync_plugins()

    # pki_apns：纯本地插件（USES_PROXY=False），verify 与 key_info 都可用。
    apns_data = {
        "key_id": "F45HWHCVJV",
        "auth_key_p8": _ec_key_pem(),
        "environment": "production",
    }
    apns_verify = plugin_manager.verify_credential("pki_apns", apns_data)
    assert apns_verify.status == "valid", apns_verify
    assert "匿名模式" not in apns_verify.message
    key_info = plugin_manager.run_plugin_action("pki_apns", "key_info", {}, apns_data)
    assert key_info.get("ok") is True, key_info

    # pki_wechat_pay：verify / cert_info 纯本地放行，get_platform_certs 仍联网被拦。
    pay_data = {"mch_id": "1900000001", "apiclient_key_pem": _rsa_key_pem()}
    pay_verify = plugin_manager.verify_credential("pki_wechat_pay", pay_data)
    assert pay_verify.status == "restricted", pay_verify
    assert "匿名模式" not in pay_verify.message
    cert_info = plugin_manager.run_plugin_action("pki_wechat_pay", "cert_info", {}, pay_data)
    assert cert_info.get("ok") is True, cert_info
    platform = plugin_manager.run_plugin_action(
        "pki_wechat_pay", "get_platform_certs", {}, pay_data)
    assert platform.get("ok") is False, platform
    assert "匿名模式" in platform.get("error", "")
    # 匿名模式下 capabilities 仍要暴露本地操作，否则界面会把它们隐藏。
    pay_caps = plugin_manager.plugin_capabilities("pki_wechat_pay", pay_data)
    assert pay_caps.get("available") == ["cert_info"], pay_caps
    assert "仅显示本地操作" in pay_caps.get("note", ""), pay_caps

    # im_telegram_apihash：session_info 只本地解析会话串（不联网）。
    tg_data = {"session_string": _telegram_session()}
    session_info = plugin_manager.run_plugin_action(
        "im_telegram_apihash", "session_info", {}, tg_data)
    assert session_info.get("ok") is True, session_info
    tg_caps = plugin_manager.plugin_capabilities("im_telegram_apihash", tg_data)
    assert tg_caps.get("available") == ["session_info"], tg_caps
    # 只有会话串时 verify 也完全本地，不能被匿名模式误拦。
    tg_verify = plugin_manager.verify_credential("im_telegram_apihash", tg_data)
    assert "匿名模式" not in tg_verify.message, tg_verify
    # 带 api_id/api_hash 时 verify 会联网，匿名模式仍应拦截。
    pair_verify = plugin_manager.verify_credential(
        "im_telegram_apihash", {"api_id": "12345", "api_hash": "abcdef"})
    assert "匿名模式" in pair_verify.message, pair_verify

    # 纯本地的登录态详情（只解析本地 JWT）同样不应被匿名模式拦截。
    cb_data = {"access_token": "x.y.z", "uid": "u1"}
    cb = plugin_manager.run_plugin_action("llm_codebuddy", "token_info", {}, cb_data)
    assert "匿名模式" not in (cb.get("error") or ""), cb
    cb_caps = plugin_manager.plugin_capabilities("llm_codebuddy", cb_data)
    assert "token_info" in (cb_caps.get("available") or []), cb_caps

    oa_data = {"auth_mode": "chatgpt", "access_token": "x.y.z"}
    oa = plugin_manager.run_plugin_action("llm_openai", "token_info", {}, oa_data)
    assert "匿名模式" not in (oa.get("error") or ""), oa

    # capabilities 必须与 actions() 求交：api_key 模式没有 token_info，不能误报可用。
    oa_api_caps = plugin_manager.plugin_capabilities(
        "llm_openai", {"auth_mode": "api_key", "api_key": "sk-x"})
    assert "token_info" not in (oa_api_caps.get("available") or []), oa_api_caps
    oa_cg_caps = plugin_manager.plugin_capabilities("llm_openai", oa_data)
    assert "token_info" in (oa_cg_caps.get("available") or []), oa_cg_caps
    tg_pair_caps = plugin_manager.plugin_capabilities(
        "im_telegram_apihash", {"api_id": "12345", "api_hash": "abcdef"})
    assert tg_pair_caps.get("available") == [], tg_pair_caps


def test_per_credential_proxy_is_not_blocked():
    _clear_env()
    api.set_anonymous_mode(True)
    created = proxy_store.create_proxy("anon-own", "socks5://127.0.0.1:1081")
    try:
        data = {"_proxy_mode": "proxy", "_proxy_id": created["id"]}
        assert anonymous.blocked_reason(data, "llm_openai") == ""
        with proxy_store.credential_proxy_scope(data, "llm_openai") as outlet:
            assert outlet == "socks5://127.0.0.1:1081"
    finally:
        proxy_store.delete_proxy(created["id"])
        _clear_env()


def test_ssh_console_and_files_are_blocked():
    _clear_env()
    api.set_anonymous_mode(True)
    plugin_manager.sync_plugins()
    assert api.setup_master_password("TestPass!123")["ok"] is True
    cred = api.create_credential(
        name="anon-ssh", credential_type="remote_ssh",
        data={"host": "192.0.2.1", "port": "22", "username": "root",
              "auth_type": "password", "password": "x"},
        auto_verify=False,
    )
    for opened in (api.ssh_open(cred["id"]), api.ssh_files_open(cred["id"])):
        assert opened.get("ok") is False
        assert "匿名模式" in opened.get("error", "")
    api.lock_vault()


def test_disable_restores_direct():
    _clear_env()
    assert api.set_anonymous_mode(False)["enabled"] is False
    assert anonymous.blocked_reason({}, "llm_openai") == ""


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
