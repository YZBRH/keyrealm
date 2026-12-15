"""CLI 集成：初始化、增删改查、分组、代理/TLS、备份、去重、错误路径。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _testutil import run_cli  # noqa: E402

PASSWORD = "TestPass!123"
_ORIGINAL_STATE: bytes | None = None
_STATE_MTIME_NS: int | None = None
_TMP_APP_DIR: Path | None = None
_PREV_STATE_ENV: str | None = None
_STATE_ENV = "KEYREALM_TEST_STATE_FILE"


def _repo_state_file() -> Path:
    return ROOT / "plugins" / ".state.json"


def setup_module():
    global _ORIGINAL_STATE, _STATE_MTIME_NS, _TMP_APP_DIR, _PREV_STATE_ENV
    state = _repo_state_file()
    if state.is_file():
        _ORIGINAL_STATE = state.read_bytes()
        _STATE_MTIME_NS = state.stat().st_mtime_ns
    else:
        _ORIGINAL_STATE = None
        _STATE_MTIME_NS = None

    # 备份导入会触发 set_disabled（写 plugins/.state.json），而 plugins/ 是仓库共享目录。
    # 让 run_cli 走 _testutil 的隔离 runner：把 STATE_FILE 指到临时目录，跑完删掉。
    _TMP_APP_DIR = Path(tempfile.mkdtemp(prefix="kr-cli-appdir-"))
    _PREV_STATE_ENV = os.environ.get(_STATE_ENV)
    os.environ[_STATE_ENV] = str(_TMP_APP_DIR / "plugins" / ".state.json")


def teardown_module():
    """还原环境变量、清理临时 app dir，并确认仓库级 .state.json 分毫未动。"""
    global _TMP_APP_DIR, _PREV_STATE_ENV
    try:
        if _PREV_STATE_ENV is None:
            os.environ.pop(_STATE_ENV, None)
        else:
            os.environ[_STATE_ENV] = _PREV_STATE_ENV
        if _TMP_APP_DIR is not None:
            shutil.rmtree(_TMP_APP_DIR, ignore_errors=True)
            _TMP_APP_DIR = None
    finally:
        state = _repo_state_file()
        if _ORIGINAL_STATE is None:
            assert not state.exists(), f"测试写入了仓库级状态文件 {state}"
        else:
            assert state.is_file(), f"仓库级状态文件 {state} 被删除"
            assert state.read_bytes() == _ORIGINAL_STATE, "仓库级 .state.json 内容被改动"
            assert state.stat().st_mtime_ns == _STATE_MTIME_NS, (
                "仓库级 .state.json 的 mtime 被改动"
            )


def _json(res):
    assert res.returncode == 0, f"命令失败：{res.stderr}\n{res.stdout}"
    return json.loads(res.stdout)


def test_full_lifecycle():
    with tempfile.TemporaryDirectory(prefix="kr-cli-") as tmp:
        # 未初始化
        res = run_cli(tmp, "--json", "status")
        data = _json(res)
        assert data["initialized"] is False

        res = run_cli(tmp, "init", password=PASSWORD)
        assert res.returncode == 0 and "成功" in res.stdout

        res = run_cli(tmp, "--json", "list", password=PASSWORD)
        assert _json(res) == []

        res = run_cli(tmp, "add", "--type", "api_fofa", "--name", "main",
                      "-f", "api_key=secret-123", "-f", "notes=hello",
                      "--no-verify", password=PASSWORD)
        assert res.returncode == 0 and "已创建凭据 1" in res.stdout

        creds = _json(run_cli(tmp, "--json", "list", password=PASSWORD))
        assert len(creds) == 1 and creds[0]["name"] == "main"
        assert "secret-123" not in json.dumps(creds, ensure_ascii=False)

        shown = _json(run_cli(tmp, "--json", "show", "main", password=PASSWORD))
        assert "…" in shown["data"]["api_key"]
        revealed = _json(run_cli(tmp, "--json", "show", "main", "--reveal", password=PASSWORD))
        assert revealed["data"]["api_key"] == "secret-123"
        assert revealed["network"]["proxy_outlet"]

        # 分组
        assert run_cli(tmp, "group", "add", "测试组", "--description", "d", password=PASSWORD).returncode == 0
        assert run_cli(tmp, "group", "update", "测试组", "--name", "改名组", password=PASSWORD).returncode == 0
        assert "改名组" in run_cli(tmp, "groups", password=PASSWORD).stdout

        # 更新（字段 + 分组 + TLS/代理策略）
        assert run_cli(tmp, "update", "main", "--group", "改名组", "-f", "notes=changed",
                       "--proxy-mode", "direct", "--tls", "1.2", password=PASSWORD).returncode == 0
        shown = _json(run_cli(tmp, "--json", "show", "main", password=PASSWORD))
        assert shown["data"]["notes"] == "changed"
        assert shown["network"]["proxy_mode"] == "direct"
        assert shown["network"]["tls_version"] == "1.2"
        assert shown["network"]["proxy_outlet"].startswith("直连")

        # 代理 / TLS 全局
        assert run_cli(tmp, "proxy", "add", "local", "http://127.0.0.1:18080", password=PASSWORD).returncode == 0
        assert run_cli(tmp, "proxy", "use", "local", password=PASSWORD).returncode == 0
        proxy_data = _json(run_cli(tmp, "--json", "proxy", "list", password=PASSWORD))
        assert proxy_data["global_url"] == "http://127.0.0.1:18080"
        assert run_cli(tmp, "tls", "set", "1.3", password=PASSWORD).returncode == 0
        assert _json(run_cli(tmp, "--json", "tls", "show", password=PASSWORD))["global"] == "1.3"
        # 恢复
        assert run_cli(tmp, "proxy", "use", "none", password=PASSWORD).returncode == 0
        assert run_cli(tmp, "tls", "set", "auto", password=PASSWORD).returncode == 0

        # 导出 / 导入（重复跳过）
        backup = Path(tmp) / "backup.json"
        assert run_cli(tmp, "export", str(backup), password=PASSWORD).returncode == 0
        assert backup.is_file()
        imported = _json(run_cli(tmp, "--json", "import", str(backup), password=PASSWORD))
        assert imported["skipped_duplicate"] == 1

        # 去重扫描 + 合并
        assert run_cli(tmp, "add", "--type", "api_fofa", "--name", "dup",
                       "-f", "api_key=secret-123", "--no-verify", password=PASSWORD).returncode == 0
        scan = _json(run_cli(tmp, "--json", "dedupe", password=PASSWORD))
        assert scan["group_count"] == 1 and scan["duplicate_count"] == 2
        merged = _json(run_cli(tmp, "--json", "dedupe", "--keep", "main", "--remove", "dup",
                               password=PASSWORD))
        assert merged["ok"] is True and merged["deleted"] == 1

        # 删除
        assert run_cli(tmp, "delete", "main", "--yes", password=PASSWORD).returncode == 0
        assert _json(run_cli(tmp, "--json", "list", password=PASSWORD)) == []

        # data-dir 只读命令
        shown_dir = _json(run_cli(tmp, "--json", "data-dir", "show", password=None))
        assert Path(shown_dir["data_dir"]) == Path(tmp).resolve()


def test_proxy_rm_unlocks_and_resets_references():
    """``proxy rm`` 删除被引用的代理前必须解锁；重置引用后删除成功，其余场景不回归。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-proxyrm-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0

        # 凭据引用代理：删除需要主密钥重置引用，未解锁时必然失败
        assert run_cli(tmp, "proxy", "add", "p1", "http://127.0.0.1:18080",
                       password=PASSWORD).returncode == 0
        add = run_cli(tmp, "add", "--type", "api_fofa", "--name", "cred1",
                      "-f", "api_key=secret-123", "--proxy", "p1", "--no-verify",
                      password=PASSWORD)
        assert add.returncode == 0, add.stderr
        rm = run_cli(tmp, "proxy", "rm", "p1", "--yes", password=PASSWORD)
        assert rm.returncode == 0, rm.stderr
        assert _json(run_cli(tmp, "--json", "proxy", "list",
                             password=PASSWORD))["items"] == []
        shown = _json(run_cli(tmp, "--json", "show", "cred1", password=PASSWORD))
        assert shown["network"]["proxy_mode"] != "proxy", shown["network"]
        assert not shown["network"].get("proxy_id"), shown["network"]

        # 仅全局默认引用
        assert run_cli(tmp, "proxy", "add", "p2", "http://127.0.0.1:18081",
                       password=PASSWORD).returncode == 0
        assert run_cli(tmp, "proxy", "use", "p2", password=PASSWORD).returncode == 0
        assert run_cli(tmp, "proxy", "rm", "p2", "--yes",
                       password=PASSWORD).returncode == 0
        listing = _json(run_cli(tmp, "--json", "proxy", "list", password=PASSWORD))
        assert listing["items"] == [] and not listing.get("global_url"), listing

        # 无引用
        assert run_cli(tmp, "proxy", "add", "p3", "http://127.0.0.1:18082",
                       password=PASSWORD).returncode == 0
        assert run_cli(tmp, "proxy", "rm", "p3", "--yes",
                       password=PASSWORD).returncode == 0


def test_proxy_rm_without_password_does_not_delete():
    """未提供密码且无会话密钥时给出正常解锁错误，代理与引用原样保留。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-proxyrm-locked-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        assert run_cli(tmp, "proxy", "add", "p1", "http://127.0.0.1:18080",
                       password=PASSWORD).returncode == 0
        add = run_cli(tmp, "add", "--type", "api_fofa", "--name", "cred1",
                      "-f", "api_key=secret-123", "--proxy", "p1", "--no-verify",
                      password=PASSWORD)
        assert add.returncode == 0, add.stderr

        res = run_cli(tmp, "proxy", "rm", "p1", "--yes", password=None)
        assert res.returncode == 1, res.stdout
        assert "需要主密码" in res.stderr, res.stderr

        items = _json(run_cli(tmp, "--json", "proxy", "list",
                              password=PASSWORD))["items"]
        assert [p["name"] for p in items] == ["p1"], items
        shown = _json(run_cli(tmp, "--json", "show", "cred1", password=PASSWORD))
        assert shown["network"]["proxy_mode"] == "proxy", shown["network"]
        assert shown["network"]["proxy_id"] == items[0]["id"], shown["network"]


def test_dedupe_remove_accepts_comma_and_repeat_args():
    """``--remove`` 既支持逗号分隔，也保持重复传参写法；空项/未知项报错清晰。"""
    def _seed(tmp):
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        for name in ("main", "dup1", "dup2"):
            res = run_cli(tmp, "add", "--type", "api_fofa", "--name", name,
                          "-f", "api_key=comma-secret", "--no-verify", password=PASSWORD)
            assert res.returncode == 0, res.stderr

    with tempfile.TemporaryDirectory(prefix="kr-cli-dedupe-") as tmp:
        _seed(tmp)
        merged = _json(run_cli(tmp, "--json", "dedupe", "--keep", "main",
                               "--remove", "dup1,dup2", password=PASSWORD))
        assert merged.get("ok") is True and merged.get("deleted") == 2, merged
        left = _json(run_cli(tmp, "--json", "list", password=PASSWORD))
        assert [item["name"] for item in left] == ["main"]

    with tempfile.TemporaryDirectory(prefix="kr-cli-dedupe-") as tmp:
        _seed(tmp)
        merged = _json(run_cli(tmp, "--json", "dedupe", "--keep", "main",
                               "--remove", "dup1", "--remove", "dup2", password=PASSWORD))
        assert merged.get("ok") is True and merged.get("deleted") == 2, merged

    with tempfile.TemporaryDirectory(prefix="kr-cli-dedupe-") as tmp:
        _seed(tmp)
        # 逗号里全是空项 → 没有任何可删除项，必须报错而不是静默跳过
        empty = run_cli(tmp, "dedupe", "--keep", "main", "--remove", " , ",
                        password=PASSWORD)
        assert empty.returncode == 1 and "--remove" in empty.stderr, empty.stderr
        # 未知凭据 → 明确报错，不产生删除
        bad = run_cli(tmp, "dedupe", "--keep", "main", "--remove", "no-such-cred",
                      password=PASSWORD)
        assert bad.returncode == 1 and "no-such-cred" in bad.stderr, bad.stderr
        assert len(_json(run_cli(tmp, "--json", "list", password=PASSWORD))) == 3


def test_dedupe_remove_exact_name_with_comma_not_split():
    """名称本身含逗号时，``--remove`` 先整串精确匹配，不能拆成两个名称删错。

    库里有 ``a`` / ``b`` / ``a,b`` 三条同类型凭据；``--remove 'a,b'`` 必须只删
    名称恰为 ``a,b`` 的那条，而不是把 ``a`` 和 ``b`` 一起删掉。
    """
    with tempfile.TemporaryDirectory(prefix="kr-cli-dedupe-comma-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        for name in ("keep", "a", "b", "a,b"):
            res = run_cli(tmp, "add", "--type", "api_fofa", "--name", name,
                          "-f", "api_key=comma-name-secret", "--no-verify",
                          password=PASSWORD)
            assert res.returncode == 0, res.stderr

        merged = _json(run_cli(tmp, "--json", "dedupe", "--keep", "keep",
                               "--remove", "a,b", password=PASSWORD))
        assert merged.get("ok") is True and merged.get("deleted") == 1, merged
        left = {item["name"] for item in
                _json(run_cli(tmp, "--json", "list", password=PASSWORD))}
        assert left == {"keep", "a", "b"}, left


def test_dedupe_remove_ambiguous_comma_name_not_split():
    """名称含逗号且重名时，整串解析的歧义必须原样报错，不能拆成逗号去删同名无关项。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-dedupe-ambig-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        for name, secret in (("keep", "s-keep"), ("x", "s-x"), ("y", "s-y"),
                             ("x,y", "s-xy1"), ("x,y", "s-xy2")):
            res = run_cli(tmp, "add", "--type", "api_fofa", "--name", name,
                          "-f", f"api_key={secret}", "--no-verify",
                          password=PASSWORD)
            assert res.returncode == 0, res.stderr

        before = _json(run_cli(tmp, "--json", "list", password=PASSWORD))
        assert sorted(c["name"] for c in before) == ["keep", "x", "x,y", "x,y", "y"]

        res = run_cli(tmp, "dedupe", "--keep", "keep", "--remove", "x,y",
                      password=PASSWORD)
        assert res.returncode == 1, res.stdout
        assert "多条凭据" in res.stderr or "改用 ID" in res.stderr, res.stderr

        after = _json(run_cli(tmp, "--json", "list", password=PASSWORD))
        assert after == before, f"歧义报错时不得删除任何凭据：{before} -> {after}"


def test_dedupe_remove_ambiguous_plain_name_not_deleted():
    """不含逗号的重名同样只报歧义，不做任何删除。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-dedupe-ambig-plain-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        for secret in ("dup-secret-1", "dup-secret-2"):
            res = run_cli(tmp, "add", "--type", "api_fofa", "--name", "dup",
                          "-f", f"api_key={secret}", "--no-verify",
                          password=PASSWORD)
            assert res.returncode == 0, res.stderr

        before = _json(run_cli(tmp, "--json", "list", password=PASSWORD))
        res = run_cli(tmp, "dedupe", "--keep", "dup", "--remove", "dup",
                      password=PASSWORD)
        assert res.returncode == 1, res.stdout
        assert "多条凭据" in res.stderr or "改用 ID" in res.stderr, res.stderr
        assert _json(run_cli(tmp, "--json", "list", password=PASSWORD)) == before


def test_dedupe_remove_phrase_in_near_miss_name_still_splits():
    """相近结果名称含「请改用 ID」时，整串未命中仍应按逗号拆分。

    旧实现按错误文案子串判歧义：整串未命中且相近结果里出现该短语，会误当成歧义
    而拒绝拆分。只有名称真的对应多条凭据才算歧义。
    """
    with tempfile.TemporaryDirectory(prefix="kr-cli-dedupe-phrase-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        for name, secret in (
            ("keep", "s-keep"),
            ("foo", "s-foo"),
            ("bar 请改用 ID", "s-bar"),
            ("foo,bar 请改用 ID extra", "s-near"),
        ):
            res = run_cli(tmp, "add", "--type", "api_fofa", "--name", name,
                          "-f", f"api_key={secret}", "--no-verify",
                          password=PASSWORD)
            assert res.returncode == 0, res.stderr

        merged = _json(run_cli(tmp, "--json", "dedupe", "--keep", "keep",
                               "--remove", "foo,bar 请改用 ID", password=PASSWORD))
        assert merged.get("ok") is True and merged.get("deleted") == 2, merged
        left = {item["name"] for item in
                _json(run_cli(tmp, "--json", "list", password=PASSWORD))}
        assert left == {"keep", "foo,bar 请改用 ID extra"}, left


def test_dedupe_remove_by_numeric_id():
    """数字 ID 形式仍直接按 ID 解析，不受名称歧义影响。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-dedupe-id-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        for name in ("keep", "dup"):
            assert run_cli(tmp, "add", "--type", "api_fofa", "--name", name,
                           "-f", "api_key=id-secret", "--no-verify",
                           password=PASSWORD).returncode == 0

        merged = _json(run_cli(tmp, "--json", "dedupe", "--keep", "keep",
                               "--remove", "2", password=PASSWORD))
        assert merged.get("ok") is True and merged.get("deleted") == 1, merged
        left = [item["name"] for item in
                _json(run_cli(tmp, "--json", "list", password=PASSWORD))]
        assert left == ["keep"], left


def test_error_exit_codes():
    with tempfile.TemporaryDirectory(prefix="kr-cli-") as tmp:
        # 未初始化直接 list
        res = run_cli(tmp, "list", password=PASSWORD)
        assert res.returncode == 1 and "尚未初始化" in res.stderr

        # 非交互且没有密码
        res = run_cli(tmp, "status", password=None)
        assert res.returncode == 0  # status 不需要密码

        run_cli(tmp, "init", password=PASSWORD)
        res = run_cli(tmp, "list", password=None)
        assert res.returncode == 1 and "需要主密码" in res.stderr
        res = run_cli(tmp, "list", password="wrong-password")
        assert res.returncode == 1 and "密码错误" in res.stderr

        # 非法 --data-dir
        import subprocess
        from _testutil import MAIN, PYTHON, cli_env
        res = subprocess.run([PYTHON, str(MAIN), "--cli", "--data-dir"],
                             cwd=str(ROOT), env=cli_env(PASSWORD),
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert res.returncode == 2 and "缺少路径" in res.stderr


def test_update_validation_reports_details():
    """Round 57：`update` 校验失败时不再只报 `validation_failed`，要带上具体原因。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        assert run_cli(tmp, "add", "--type", "api_fofa", "--name", "up",
                       "-f", "api_key=secret-123", "--no-verify",
                       password=PASSWORD).returncode == 0

        # 数据校验：未声明字段
        res = run_cli(tmp, "update", "up", "-f", "not_a_field=1", password=PASSWORD)
        assert res.returncode == 1, res.stdout
        assert "未声明字段" in res.stderr and "not_a_field" in res.stderr, res.stderr

        # 名称校验：超过 100 字符
        res = run_cli(tmp, "update", "up", "--name", "x" * 101, password=PASSWORD)
        assert res.returncode == 1, res.stdout
        assert "名称" in res.stderr and "100" in res.stderr, res.stderr

        # 正常 update 不回归
        res = run_cli(tmp, "update", "up", "-f", "notes=changed", password=PASSWORD)
        assert res.returncode == 0, res.stderr
        shown = _json(run_cli(tmp, "--json", "show", "up", password=PASSWORD))
        assert shown["data"]["notes"] == "changed"


def test_group_duplicate_name_is_readable_error():
    """重复分组名（add / update 到已存在名称）返回可读错误，不暴露 SQLite 异常。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-groupdup-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        assert run_cli(tmp, "group", "add", "重复组", password=PASSWORD).returncode == 0

        res = run_cli(tmp, "group", "add", "重复组", password=PASSWORD)
        assert res.returncode == 1, res.stdout
        assert "分组名称已存在" in res.stderr, res.stderr
        assert "IntegrityError" not in res.stderr and "Traceback" not in res.stderr, res.stderr

        assert run_cli(tmp, "group", "add", "另一组", password=PASSWORD).returncode == 0
        res = run_cli(tmp, "group", "update", "另一组", "--name", "重复组",
                      password=PASSWORD)
        assert res.returncode == 1, res.stdout
        assert "分组名称已存在" in res.stderr, res.stderr
        assert "IntegrityError" not in res.stderr and "Traceback" not in res.stderr, res.stderr

        # 改回自己当前名称不是重名；正常更新 / 创建不回归
        assert run_cli(tmp, "group", "update", "重复组", "--name", "重复组",
                       password=PASSWORD).returncode == 0
        assert run_cli(tmp, "group", "update", "另一组", "--name", "新组名",
                       password=PASSWORD).returncode == 0
        assert run_cli(tmp, "group", "add", "第三组", password=PASSWORD).returncode == 0
        groups = _json(run_cli(tmp, "--json", "groups", password=PASSWORD))
        assert {g["name"] for g in groups} == {"重复组", "新组名", "第三组"}, groups


def test_export_write_failure_is_readable_cli_error():
    """导出写入失败转为可读错误（exit 1、无 traceback）。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-export-write-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        blocker = Path(tmp) / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        res = run_cli(tmp, "export", str(blocker / "backup.json"), password=PASSWORD)
        assert res.returncode == 1, res.stdout
        assert "错误：写入失败：" in res.stderr, res.stderr
        assert "Traceback" not in res.stderr and "FileExistsError" not in res.stderr, res.stderr


def test_export_write_oserror_becomes_cli_error():
    """mock write_backup_file 抛 OSError（权限等环境相关错误）同样可读。"""
    from types import SimpleNamespace
    from unittest.mock import patch

    from backend import cli

    with tempfile.TemporaryDirectory(prefix="kr-cli-export-oserr-") as tmp:
        target = str(Path(tmp) / "sub" / "backup.json")
        args = SimpleNamespace(ids=None, scope="all", plain=False,
                               path=target, json=False)
        with patch.object(cli, "_unlock", lambda _a: None), \
                patch.object(cli.api, "build_backup_doc",
                             lambda *a, **k: {"document": {"format": "x"},
                                              "counts": {"credentials": 0}}), \
                patch.object(cli.backup, "write_backup_file",
                             side_effect=PermissionError(13, "Permission denied", target)):
            try:
                cli.cmd_export(args)
            except cli.CliError as exc:
                msg = str(exc)
            else:
                raise AssertionError("应抛出 CliError")
    assert msg.startswith("写入失败："), msg
    assert "Permission denied" in msg, msg
    assert "Traceback" not in msg, msg


def _telegram_session_string() -> str:
    """造一个结构合法的 Telethon StringSession（仅本地解析用，不联网）。"""
    import base64
    import struct
    blob = struct.pack(">B4sH256s", 2, bytes((149, 154, 167, 51)), 443, b"\x01" * 256)
    return "1" + base64.urlsafe_b64encode(blob).decode().rstrip("=")


def test_export_credentials_scope_encrypted_cross_vault_import():
    """Round 70：--scope credentials 加密导出也带 vault KDF 材料，可跨保险库还原。"""
    old_password = "OldVault!123"
    new_password = "NewVault!456"
    with tempfile.TemporaryDirectory(prefix="kr-cli-scope-") as base:
        src = Path(base) / "src"
        dst = Path(base) / "dst"
        src.mkdir()
        dst.mkdir()
        assert run_cli(src, "init", password=old_password).returncode == 0
        added = run_cli(src, "add", "--type", "api_fofa", "--name", "fofa1",
                        "-f", "api_key=secret-xyz", "--no-verify", password=old_password)
        assert added.returncode == 0, added.stderr

        encrypted_path = Path(base) / "creds-encrypted.json"
        res = run_cli(src, "export", "--scope", "credentials", str(encrypted_path),
                      password=old_password)
        assert res.returncode == 0, res.stderr
        doc = json.loads(encrypted_path.read_text(encoding="utf-8"))
        assert doc["scope"] == "credentials" and doc["encrypted"] is True
        vault = doc.get("vault") or {}
        assert vault.get("salt") and vault.get("verify_token"), vault
        assert "settings" not in doc and "groups" not in doc

        plain_path = Path(base) / "creds-plain.json"
        res = run_cli(src, "export", "--scope", "credentials", "--plain",
                      str(plain_path), password=old_password)
        assert res.returncode == 0, res.stderr
        plain_doc = json.loads(plain_path.read_text(encoding="utf-8"))
        assert plain_doc["encrypted"] is False and "vault" not in plain_doc

        all_path = Path(base) / "all.json"
        res = run_cli(src, "export", "--scope", "all", str(all_path), password=old_password)
        assert res.returncode == 0, res.stderr
        all_doc = json.loads(all_path.read_text(encoding="utf-8"))
        assert all_doc.get("vault", {}).get("salt") and "settings" in all_doc

        assert run_cli(dst, "init", password=new_password).returncode == 0
        wrong = run_cli(dst, "import", str(encrypted_path),
                        "--orig-password", "WrongPass!999", password=new_password)
        assert wrong.returncode != 0, (wrong.stdout, wrong.stderr)
        assert "主密码不正确" in (wrong.stdout + wrong.stderr), wrong.stderr
        assert _json(run_cli(dst, "--json", "list", password=new_password)) == []

        ok = run_cli(dst, "import", str(encrypted_path),
                     "--orig-password", old_password, password=new_password)
        assert ok.returncode == 0, ok.stderr
        creds = _json(run_cli(dst, "--json", "list", password=new_password))
        assert len(creds) == 1 and creds[0]["name"] == "fofa1", creds
        revealed = _json(run_cli(dst, "--json", "show", "fofa1", "--reveal",
                                 password=new_password))
        assert revealed["data"]["api_key"] == "secret-xyz", revealed


def test_actions_hide_gui_only():
    """Round 53：SSH 的 console / files 是 GUI 专用操作，CLI 不列出也不执行。

    复现：``actions`` 会把两个操作列出来，``action <cred> console`` 落到
    「该插件不支持操作」；修复后应过滤 / 给出明确提示，且普通插件的操作不受影响。
    """
    with tempfile.TemporaryDirectory(prefix="kr-cli-") as tmp:
        assert run_cli(tmp, "init", password=PASSWORD).returncode == 0
        res = run_cli(tmp, "add", "--type", "remote_ssh", "--name", "sshbox",
                      "-f", "host=192.0.2.10", "-f", "username=root",
                      "-f", "password=ssh-secret", "--no-verify", password=PASSWORD)
        assert res.returncode == 0, res.stderr

        listed = _json(run_cli(tmp, "--json", "actions", "sshbox", password=PASSWORD))
        assert listed == [], listed
        human = run_cli(tmp, "actions", "sshbox", password=PASSWORD)
        assert human.returncode == 0
        assert "SSH 控制台" not in human.stdout and "文件管理" not in human.stdout

        for action_id in ("console", "files"):
            res = run_cli(tmp, "action", "sshbox", action_id, password=PASSWORD)
            assert res.returncode == 1, (action_id, res.stdout, res.stderr)
            assert "仅支持桌面或网页界面" in res.stderr, res.stderr
            assert "该插件不支持操作" not in res.stderr, res.stderr

        # 普通插件的操作照常列出 / 执行（本地解析，不联网）。
        res = run_cli(tmp, "add", "--type", "im_telegram_apihash", "--name", "tg",
                      "-f", f"session_string={_telegram_session_string()}",
                      "--no-verify", password=PASSWORD)
        assert res.returncode == 0, res.stderr
        listed = _json(run_cli(tmp, "--json", "actions", "tg", password=PASSWORD))
        assert [a.get("id") for a in listed] == ["session_info"], listed
        data = _json(run_cli(tmp, "--json", "action", "tg", "session_info", password=PASSWORD))
        assert data.get("ok") is True and "数据中心" in (data.get("output") or ""), data


def _verify_state(tmp: str) -> str:
    return str(Path(tmp) / "verify-state.json")


def test_verify_all_skips_disabled_plugin_credentials():
    """verify --all 跳过禁用插件（及 batch_verify=false）凭据：不改状态、不计失败、exit 0。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-verify-disabled-") as tmp:
        state = _verify_state(tmp)
        assert run_cli(tmp, "init", password=PASSWORD, state_file=state).returncode == 0
        for args in (
            ("add", "--type", "api_fofa", "--name", "fofa1",
             "-f", "api_key=secret-123", "--no-verify"),
            ("add", "--type", "dns_duckdns", "--name", "duck1",
             "-f", "token=tok-1", "-f", "domain=x.duckdns.org", "--no-verify"),
        ):
            res = run_cli(tmp, *args, password=PASSWORD, state_file=state)
            assert res.returncode == 0, res.stderr
        res = run_cli(tmp, "plugin", "disable", "api_fofa",
                      password=PASSWORD, state_file=state)
        assert res.returncode == 0, res.stderr

        before = _json(run_cli(tmp, "--json", "list", password=PASSWORD, state_file=state))
        assert {c["name"] for c in before} == {"fofa1", "duck1"}

        res = run_cli(tmp, "--json", "verify", "--all",
                      password=PASSWORD, state_file=state)
        assert res.returncode == 0, (res.stdout, res.stderr)
        assert json.loads(res.stdout) == []

        human = run_cli(tmp, "verify", "--all", password=PASSWORD, state_file=state)
        assert human.returncode == 0, (human.stdout, human.stderr)
        assert "跳过 2 条" in human.stdout, human.stdout

        after = _json(run_cli(tmp, "--json", "list", password=PASSWORD, state_file=state))
        assert after == before

        # 单条 verify 行为不变：仍会尝试验证禁用插件并返回失败（不跳过）。
        single = run_cli(tmp, "verify", "fofa1", password=PASSWORD, state_file=state)
        assert single.returncode == 1, (single.stdout, single.stderr)
        assert "跳过" not in single.stdout, single.stdout
        assert "插件已禁用" in single.stdout, single.stdout


def test_verify_all_mixed_enabled_and_disabled_plugins():
    """混合启停时 verify --all 只验证启用中的凭据。"""
    with tempfile.TemporaryDirectory(prefix="kr-cli-verify-mixed-") as tmp:
        state = _verify_state(tmp)
        # 临时插件目录：只放本测试用到的 api_fofa 与一个离线返回 valid 的 fake 插件，
        # 避免依赖真实网络或已删除插件，同时不触碰仓库 plugins/。
        plugins_dir = Path(tmp) / "plugins"
        shutil.copytree(
            ROOT / "plugins" / "api" / "fofa", plugins_dir / "api" / "fofa",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copy2(
            ROOT / "plugins" / "api" / "category.json", plugins_dir / "api" / "category.json")
        fake = plugins_dir / "offline_valid"
        fake.mkdir(parents=True)
        (fake / "manifest.json").write_text(json.dumps({
            "name": "离线测试插件",
            "version": "1.0.0",
            "credential_type": "test_offline_valid",
            "fields": [{
                "key": "token", "label": "Token", "type": "password",
                "required": True, "sensitive": True,
            }],
        }, ensure_ascii=False), encoding="utf-8")
        (fake / "plugin.py").write_text(
            "from backend.plugin_sdk import VerifyResult\n\n\n"
            "def verify(data):\n"
            "    return VerifyResult(status='valid', message='离线校验通过')\n",
            encoding="utf-8",
        )

        assert run_cli(tmp, "init", password=PASSWORD, state_file=state,
                       plugins_dir=plugins_dir).returncode == 0
        res = run_cli(tmp, "add", "--type", "api_fofa", "--name", "fofa1",
                      "-f", "api_key=secret-123", "--no-verify",
                      password=PASSWORD, state_file=state, plugins_dir=plugins_dir)
        assert res.returncode == 0, res.stderr
        res = run_cli(tmp, "add", "--type", "test_offline_valid", "--name", "offline1",
                      "-f", "token=dummy-token", "--no-verify",
                      password=PASSWORD, state_file=state, plugins_dir=plugins_dir)
        assert res.returncode == 0, res.stderr
        res = run_cli(tmp, "plugin", "disable", "api_fofa",
                      password=PASSWORD, state_file=state, plugins_dir=plugins_dir)
        assert res.returncode == 0, res.stderr

        before = _json(run_cli(tmp, "--json", "list", password=PASSWORD,
                               state_file=state, plugins_dir=plugins_dir))
        fofa_before = next(c for c in before if c["name"] == "fofa1")

        res = run_cli(tmp, "--json", "verify", "--all",
                      password=PASSWORD, state_file=state, plugins_dir=plugins_dir)
        assert res.returncode == 0, (res.stdout, res.stderr)
        rows = json.loads(res.stdout)
        assert [r["type"] for r in rows] == ["test_offline_valid"], rows
        assert rows[0]["status"] == "valid", rows

        after = _json(run_cli(tmp, "--json", "list", password=PASSWORD,
                              state_file=state, plugins_dir=plugins_dir))
        fofa_after = next(c for c in after if c["name"] == "fofa1")
        assert fofa_after == fofa_before, (fofa_before, fofa_after)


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
