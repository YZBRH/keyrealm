"""Cloudflare Tunnel 插件单测：格式校验 + 真实探测语义（fake cloudflared，不连真实 Cloudflare）。"""
from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "cloud" / "cloudflare_tunnel" / "plugin.py"
spec = importlib.util.spec_from_file_location("cloudflare_tunnel_plugin_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

ACCOUNT_TAG = "0123456789abcdef0123456789abcdef"
ZONE_ID = "fedcba9876543210fedcba9876543210"
TUNNEL_ID = "12345678-1234-1234-1234-123456789abc"
SECRET = base64.b64encode(bytes(range(32))).decode()
DATA = {
    "account_tag": ACCOUNT_TAG,
    "tunnel_id": TUNNEL_ID,
    "tunnel_secret": SECRET,
    "zone_id": ZONE_ID,
}

_FAKE_PREAMBLE = """\
import json, os, sys, time
args = sys.argv[1:]
def arg(name):
    return args[args.index(name) + 1]
creds_path = arg("--credentials-file")
config_path = arg("--config")
with open(creds_path, encoding="utf-8") as fh:
    creds = json.load(fh)
with open(config_path, encoding="utf-8") as fh:
    config_text = fh.read()
secret = creds.get("TunnelSecret", "")
marker = os.environ.get("FAKE_CF_MARKER")
if marker:
    try:
        mode = oct(os.stat(creds_path).st_mode & 0o777)
    except OSError:
        mode = ""
    with open(marker, "w", encoding="utf-8") as fh:
        json.dump({
            "config": config_path, "creds": creds_path,
            "creds_data": creds, "config_text": config_text,
            "args": args, "pid": os.getpid(), "mode": mode,
        }, fh)
"""


@contextlib.contextmanager
def _fake_exe(body: str):
    with tempfile.TemporaryDirectory(prefix="kr-cf-test-") as tmp:
        script = Path(tmp) / "fake-cloudflared"
        script.write_text(f"#!{sys.executable}\n" + _FAKE_PREAMBLE + body,
                          encoding="utf-8")
        script.chmod(0o755)
        marker = Path(tmp) / "marker.json"
        old = os.environ.get("FAKE_CF_MARKER")
        os.environ["FAKE_CF_MARKER"] = str(marker)
        try:
            yield script, marker
        finally:
            if old is None:
                os.environ.pop("FAKE_CF_MARKER", None)
            else:
                os.environ["FAKE_CF_MARKER"] = old


def _assert_process_dead(pid: int) -> None:
    deadline = time.time() + 3
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        time.sleep(0.05)
    raise AssertionError(f"fake cloudflared 进程未终止: pid={pid}")


def test_constants_and_manifest():
    assert plugin.USES_PROXY is False
    assert not hasattr(plugin, "LOCAL_VERIFY")
    assert not hasattr(plugin, "make_client")
    assert plugin.get_display_summary(DATA) == "Cloudflare Tunnel"
    mf = json.loads(
        (ROOT / "plugins" / "cloud" / "cloudflare_tunnel" / "manifest.json")
        .read_text(encoding="utf-8"))
    assert mf["version"] == "1.1.0"
    assert mf["batch_verify"] is False
    keys = [f["key"] for f in mf["fields"]]
    assert keys == ["account_tag", "tunnel_id", "tunnel_secret", "zone_id",
                    "cloudflared_path", "notes"]
    assert "离线" not in mf["description"]


def test_validate_valid_and_optional_zone():
    assert plugin.validate(DATA) == []
    assert plugin.validate({
        "account_tag": ACCOUNT_TAG,
        "tunnel_id": TUNNEL_ID,
        "tunnel_secret": SECRET,
    }) == []
    # 大小写十六进制均接受
    assert plugin.validate({**DATA, "account_tag": ACCOUNT_TAG.upper(),
                            "tunnel_id": TUNNEL_ID.upper()}) == []
    # cloudflared_path 可选
    assert plugin.validate({**DATA, "cloudflared_path": "/usr/local/bin/cloudflared"}) == []
    assert plugin.validate({**DATA, "cloudflared_path": "bad\npath"}) == [
        "cloudflared_path 不能包含换行或空字符"]


def test_validate_missing_and_empty():
    assert plugin.validate(None) == ["配置数据为空"]
    assert plugin.validate({}) == ["配置数据为空"]
    errors = plugin.validate({"account_tag": " ", "tunnel_id": "", "tunnel_secret": " "})
    assert errors == ["Account Tag 不能为空", "Tunnel ID 不能为空", "Tunnel Secret 不能为空"]


def test_validate_bad_account_tag():
    for bad in ("abc", "g" * 32, "0" * 31, "0" * 33):
        errors = plugin.validate({**DATA, "account_tag": bad})
        assert errors == ["Account Tag 应为 32 位十六进制字符"], (bad, errors)


def test_validate_bad_tunnel_id():
    for bad in ("not-a-uuid", "12345678123412341234123456789abc",
                "12345678-1234-1234-1234-123456789abg", "12345678-1234-1234-1234"):
        errors = plugin.validate({**DATA, "tunnel_id": bad})
        assert errors == ["Tunnel ID 应为标准 UUID（8-4-4-4-12 位十六进制）"], (bad, errors)


def test_validate_bad_tunnel_secret():
    cases = (
        "not-base64",
        base64.b64encode(b"\x01" * 31).decode(),
        base64.b64encode(b"\x01" * 33).decode(),
        base64.b64encode(b"\x01" * 16).decode(),
        "A" * 43,          # 缺 padding
        "A" * 43 + "===",  # 非法 padding
        "A" * 42 + "-=",   # 非标准 base64 字符
    )
    for bad in cases:
        errors = plugin.validate({**DATA, "tunnel_secret": bad})
        assert errors == [
            "Tunnel Secret 应为 Base64 编码的 32 字节密钥（通常为 44 个字符）"], (bad, errors)


def test_validate_bad_zone_id():
    errors = plugin.validate({**DATA, "zone_id": "short"})
    assert errors == ["Zone ID 应为 32 位十六进制字符"]


def test_verify_invalid_format_is_invalid_and_does_not_spawn():
    bad_secret = "definitely-not-a-valid-secret"
    with _fake_exe("print('INF should not run', flush=True)\n") as (script, marker):
        result = plugin.verify({**DATA, "tunnel_secret": bad_secret,
                                "cloudflared_path": str(script)})
        assert result.status == "invalid", result
        assert "Tunnel Secret" in result.message
        assert bad_secret not in result.message
        assert not marker.exists()

    result = plugin.verify({})
    assert result.status == "invalid", result
    assert "配置数据为空" in result.message

    result = plugin.verify({"account_tag": ACCOUNT_TAG})
    assert result.status == "invalid", result
    assert "Tunnel ID 不能为空" in result.message
    assert "Tunnel Secret 不能为空" in result.message


def test_verify_success_registers_and_cleans_up():
    body = (
        "print('INF Starting tunnel', flush=True)\n"
        "print('INF Registered tunnel connection connIndex=0 location=lax13 "
        "protocol=quic', flush=True)\n"
        "time.sleep(30)\n"
    )
    with _fake_exe(body) as (script, marker):
        data = {**DATA, "cloudflared_path": str(script)}
        started = time.time()
        result = plugin.verify(data)
        elapsed = time.time() - started
        assert result.status == "valid", result
        assert "已成功注册" in result.message
        assert result.account_info == {"tunnel_id": TUNNEL_ID}
        assert SECRET not in result.message
        assert elapsed < 6, f"成功路径应立即返回，实际 {elapsed:.2f}s"

        info = json.loads(marker.read_text(encoding="utf-8"))
        assert info["creds_data"] == {
            "AccountTag": ACCOUNT_TAG, "TunnelID": TUNNEL_ID,
            "TunnelSecret": SECRET}
        assert "--no-autoupdate" in info["args"]
        assert "run" in info["args"]
        assert TUNNEL_ID in info["args"]
        assert "--credentials-file" in info["args"]
        assert "ingress:" in info["config_text"]
        assert "http_status:404" in info["config_text"]
        if os.name != "nt":
            assert info["mode"] == "0o600"
        assert not Path(info["config"]).exists()
        assert not Path(info["creds"]).exists()
        assert not Path(info["config"]).parent.exists()
        _assert_process_dead(info["pid"])


def test_verify_invalid_log_marks_invalid_and_cleans_up():
    body = (
        "print('ERR Register tunnel error from server side "
        "error=\"Unauthorized: Invalid tunnel secret\" connIndex=0', flush=True)\n"
        "time.sleep(30)\n"
    )
    with _fake_exe(body) as (script, marker):
        result = plugin.verify({**DATA, "cloudflared_path": str(script)})
        assert result.status == "invalid", result
        assert "凭据无效" in result.message
        assert "Invalid tunnel secret" in result.message
        assert SECRET not in result.message
        info = json.loads(marker.read_text(encoding="utf-8"))
        assert not Path(info["config"]).parent.exists()
        _assert_process_dead(info["pid"])


def test_verify_timeout_is_error_and_kills_process():
    body = "print('INF Starting tunnel', flush=True)\ntime.sleep(30)\n"
    original_timeout = plugin.PROBE_TIMEOUT
    plugin.PROBE_TIMEOUT = 0.6
    try:
        with _fake_exe(body) as (script, marker):
            started = time.time()
            result = plugin.verify({**DATA, "cloudflared_path": str(script)})
            elapsed = time.time() - started
            assert result.status == "error", result
            assert "无法确认" in result.message and "未完成注册" in result.message
            assert SECRET not in result.message
            assert elapsed < 6, f"超时路径应立即结束，实际 {elapsed:.2f}s"
            info = json.loads(marker.read_text(encoding="utf-8"))
            assert not Path(info["config"]).parent.exists()
            _assert_process_dead(info["pid"])
    finally:
        plugin.PROBE_TIMEOUT = original_timeout


def test_verify_early_exit_is_error():
    body = (
        "print('ERR unrelated failure', flush=True)\n"
        "sys.exit(2)\n"
    )
    with _fake_exe(body) as (script, marker):
        result = plugin.verify({**DATA, "cloudflared_path": str(script)})
        assert result.status == "error", result
        assert "无法确认" in result.message
        assert "退出" in result.message
        assert SECRET not in result.message
        info = json.loads(marker.read_text(encoding="utf-8"))
        assert not Path(info["config"]).parent.exists()


def test_verify_missing_binary_returns_error():
    with tempfile.TemporaryDirectory(prefix="kr-cf-missing-") as tmp:
        missing = Path(tmp) / "no-such-cloudflared"
        result = plugin.verify({**DATA, "cloudflared_path": str(missing)})
        assert result.status == "error", result
        assert "未找到" in result.message and "cloudflared" in result.message

    original_which = plugin.shutil.which
    plugin.shutil.which = lambda _name: None
    try:
        result = plugin.verify(DATA)
    finally:
        plugin.shutil.which = original_which
    assert result.status == "error", result
    assert "未找到 cloudflared" in result.message
    assert "cloudflared_path" in result.message


def test_verify_non_executable_path_returns_error():
    if os.name == "nt":
        return
    with tempfile.TemporaryDirectory(prefix="kr-cf-noexec-") as tmp:
        path = Path(tmp) / "cloudflared"
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o600)
        result = plugin.verify({**DATA, "cloudflared_path": str(path)})
        assert result.status == "error", result
        assert "不可执行" in result.message or "未找到可执行" in result.message


def test_verify_spawn_failure_cleans_tempdir():
    with tempfile.TemporaryDirectory(prefix="kr-cf-badbin-") as tmp:
        badbin = Path(tmp) / "bad-cloudflared"
        badbin.write_bytes(b"\x00\x01not-an-executable")
        badbin.chmod(0o755)
        captured: list[str] = []
        original_mkdtemp = plugin.tempfile.mkdtemp

        def fake_mkdtemp(*args, **kwargs):
            path = original_mkdtemp(*args, **kwargs)
            captured.append(path)
            return path

        plugin.tempfile.mkdtemp = fake_mkdtemp
        try:
            result = plugin.verify({**DATA, "cloudflared_path": str(badbin)})
        finally:
            plugin.tempfile.mkdtemp = original_mkdtemp
        assert result.status == "error", result
        assert "无法启动 cloudflared" in result.message or "无法确认" in result.message
        assert captured and not Path(captured[0]).exists()


def test_verify_redacts_secret_echoed_in_log():
    body = (
        "print('ERR Unauthorized: Invalid tunnel secret ' + secret, flush=True)\n"
        "time.sleep(30)\n"
    )
    with _fake_exe(body) as (script, marker):
        result = plugin.verify({**DATA, "cloudflared_path": str(script)})
        assert result.status == "invalid", result
        assert SECRET not in result.message
        assert "凭据无效" in result.message
        info = json.loads(marker.read_text(encoding="utf-8"))
        assert not Path(info["config"]).parent.exists()
        _assert_process_dead(info["pid"])


def test_actions_probe_success_and_unknown():
    assert plugin.actions(None) == []
    assert plugin.actions({}) == []
    assert plugin.actions({"account_tag": ACCOUNT_TAG}) == []
    acts = plugin.actions(DATA)
    assert [a["id"] for a in acts] == ["probe"]
    assert acts[0]["kind"] == "list"

    body = (
        "print('INF Registered tunnel connection connIndex=0 location=lax13', flush=True)\n"
        "time.sleep(30)\n"
    )
    with _fake_exe(body) as (script, marker):
        data = {**DATA, "cloudflared_path": str(script)}
        result = plugin.run_action("probe", {}, data)
        assert result["ok"] is True, result
        fields = {row["item"]: row["value"] for row in result["rows"]}
        assert "有效" in fields["结果"]
        assert fields["Tunnel ID"] == TUNNEL_ID
        assert SECRET not in json.dumps(result, ensure_ascii=False)
        info = json.loads(marker.read_text(encoding="utf-8"))
        assert not Path(info["config"]).parent.exists()
        _assert_process_dead(info["pid"])

    result = plugin.run_action("unknown", {}, DATA)
    assert result["ok"] is False
    assert "未知操作" in result["error"]


def test_batch_verify_excludes_cloudflare_tunnel():
    """manifest batch_verify=false 生效：批处理排除该插件，其它插件保持可批量。"""
    from backend import plugin_manager, scheduler

    plugin_rows = []
    for path in sorted((ROOT / "plugins").glob("*/*/manifest.json")):
        mf = json.loads(path.read_text(encoding="utf-8"))
        plugin_rows.append({
            "credential_type": mf["credential_type"],
            "batch_verify": 0 if mf.get("batch_verify") is False else 1,
        })

    original_list_plugins = plugin_manager.db.list_plugins
    original_read_disabled = plugin_manager._read_disabled
    plugin_manager.db.list_plugins = lambda: plugin_rows
    plugin_manager._read_disabled = lambda: set()
    try:
        batchable = plugin_manager.batchable_types()
    finally:
        plugin_manager.db.list_plugins = original_list_plugins
        plugin_manager._read_disabled = original_read_disabled
    assert "cloud_cloudflare_tunnel" not in batchable
    assert "api_cursor" in batchable
    assert "dev_gitee" in batchable

    events = []
    original_list_creds = scheduler.db.list_credentials
    original_batchable = scheduler.plugin_manager.batchable_types
    original_push = scheduler._push_event
    scheduler.db.list_credentials = lambda **kwargs: [
        {"id": 1, "name": "cf", "credential_type": "cloud_cloudflare_tunnel"}]
    scheduler.plugin_manager.batchable_types = lambda: batchable
    scheduler._push_event = lambda name, detail: events.append((name, detail))
    try:
        total = scheduler.batch_verify(scope="all")
    finally:
        scheduler.db.list_credentials = original_list_creds
        scheduler.plugin_manager.batchable_types = original_batchable
        scheduler._push_event = original_push
    assert total == 0
    done = [detail for name, detail in events if name == "vault:batch_verify_done"]
    assert done and done[-1]["total"] == 0 and done[-1]["skipped"] == 1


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
