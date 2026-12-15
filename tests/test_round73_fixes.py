"""Round 73 回归：restricted 状态在 Mock 仪表盘 / CLI 过滤 / 文档中的一致性。

覆盖缺陷：
1. 开发模式 Mock ``dashboard_overview`` 缺 ``restricted`` 桶，把受限凭据折成 unknown；
2. ``docs/FRONTEND.md`` 操作弹窗 kind 表格被中途插入的段落截断；
3. CLI ``list --status restricted`` 被 argparse 拒绝；
4. Mock 仪表盘类别 / 分组 / 最近活动同样缺 ``restricted``；
5. ``docs/FRONTEND.md`` 状态升序说明漏掉 ``restricted``，与 ``STATUS_ORDER`` 不一致。

运行：.venv/bin/python tests/test_round73_fixes.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _testutil import run_cli  # noqa: E402

PASSWORD = "TestPass!123"


def _prepare_mock(tmp: Path) -> Path:
    """把 mock.js 及其依赖复制到临时目录并补全相对 import 的 .js 后缀。"""
    api_dir = tmp / "api"
    utils_dir = tmp / "utils"
    api_dir.mkdir(parents=True)
    utils_dir.mkdir(parents=True)
    for name in ("mock.js", "mockPlugins.js", "pluginIcons.js"):
        shutil.copy2(ROOT / "frontend" / "src" / "api" / name, api_dir / name)
    shutil.copy2(ROOT / "frontend" / "src" / "utils" / "format.js",
                 utils_dir / "format.js")
    mock = api_dir / "mock.js"
    text = mock.read_text(encoding="utf-8")

    def _add_js(match: re.Match) -> str:
        spec = match.group(1)
        if spec.endswith(".js"):
            return match.group(0)
        return match.group(0)[:match.start(1) - match.start(0)] + spec + ".js" + "'"

    text = re.sub(r"from\s+'(\.[^']+)'", _add_js, text)
    mock.write_text(text, encoding="utf-8")
    return mock


def _run_mock_dashboard() -> dict:
    with tempfile.TemporaryDirectory(prefix="kr-r73-mock-") as td:
        tmp = Path(td)
        mock = _prepare_mock(tmp)
        runner = tmp / "runner.mjs"
        runner.write_text(
            "globalThis.window = { dispatchEvent: () => true }\n"
            f"const {{ createMockApi }} = await import({mock.as_uri()!r})\n"
            "const api = createMockApi()\n"
            "const unlock = await api.unlock('demo1234')\n"
            "const before = await api.dashboard_overview()\n"
            "const creds = await api.list_credentials()\n"
            "const plugins = await api.list_plugins()\n"
            "const setRes = await api.set_credential_status(1, 'restricted', 'restricted test')\n"
            "const after = await api.dashboard_overview()\n"
            "let rejected = ''\n"
            "try { await api.set_credential_status(1, 'plugin_disabled', 'x') }\n"
            "catch (err) { rejected = String(err && err.message || err) }\n"
            "let bogus = ''\n"
            "try { await api.set_credential_status(1, 'bogus', 'x') }\n"
            "catch (err) { bogus = String(err && err.message || err) }\n"
            "const restore = await api.set_credential_status(1, 'valid', 'restore')\n"
            "const restored = await api.dashboard_overview()\n"
            "const statusKeys = ['valid', 'restricted', 'invalid', 'error', 'unknown']\n"
            "const missingCategory = after.categories\n"
            "  .filter((c) => !statusKeys.every((k) => typeof c[k] === 'number'))\n"
            "  .map((c) => c.category)\n"
            "const missingGroup = after.groups\n"
            "  .filter((g) => !statusKeys.every((k) => typeof g[k] === 'number'))\n"
            "  .map((g) => g.id)\n"
            "console.log(JSON.stringify({ unlock, creds, plugins, setRes, before, after,\n"
            "  rejected, bogus, restore, restoredStatus: restored.status,\n"
            "  missingCategory, missingGroup }))\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            ["node", str(runner)], cwd=str(tmp), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        assert proc.returncode == 0, f"node mock 运行失败：{proc.stderr}\n{proc.stdout}"
        return json.loads(proc.stdout.strip().splitlines()[-1])


def test_mock_dashboard_restricted_buckets():
    out = _run_mock_dashboard()
    assert out["unlock"]["ok"] is True
    assert out["setRes"]["ok"] is True
    assert out["setRes"]["credential"]["status"] == "restricted"

    before, after = out["before"], out["after"]
    for name in ("valid", "restricted", "invalid", "error", "unknown"):
        assert name in before["status"], f"before.status 缺 {name}"
        assert name in after["status"], f"after.status 缺 {name}"
    assert before["status"]["restricted"] == 0
    assert after["status"]["restricted"] == 1
    assert after["status"]["valid"] == before["status"]["valid"] - 1
    assert after["status"]["unknown"] == before["status"]["unknown"]
    assert after["status"]["invalid"] == before["status"]["invalid"]
    assert after["status"]["error"] == before["status"]["error"]

    # 类别 / 分组桶都带 restricted 计数，且受限凭据不再被折成 unknown
    managed = next(c for c in out["creds"] if c["id"] == 1)
    plugin = next(p for p in out["plugins"]
                  if p["credential_type"] == managed["credential_type"])
    cat_key = plugin["category"]
    cat_before = next(c for c in before["categories"] if c["category"] == cat_key)
    cat_after = next(c for c in after["categories"] if c["category"] == cat_key)
    assert cat_before["restricted"] == 0
    assert cat_after["restricted"] == 1
    assert cat_after["valid"] == cat_before["valid"] - 1
    assert cat_after["unknown"] == cat_before["unknown"]

    grp_before = next(g for g in before["groups"] if g["id"] == managed["group_id"])
    grp_after = next(g for g in after["groups"] if g["id"] == managed["group_id"])
    assert grp_before["restricted"] == 0
    assert grp_after["restricted"] == 1
    assert grp_after["valid"] == grp_before["valid"] - 1
    assert grp_after["unknown"] == grp_before["unknown"]

    # 最近活动保留 restricted 状态
    recent = {item["id"]: item for item in after["recent"]}
    assert recent[1]["status"] == "restricted"
    before_recent = {item["id"]: item for item in before["recent"]}
    assert before_recent[1]["status"] == "valid"

    # 边界：非法/派生状态仍被拒绝，改回 valid 后计数回滚
    assert out["rejected"]
    assert out["bogus"]
    assert out["restore"]["ok"] is True
    assert out["restoredStatus"]["restricted"] == 0
    assert out["restoredStatus"]["valid"] == before["status"]["valid"]
    assert out["restoredStatus"]["unknown"] == before["status"]["unknown"]


def test_docs_frontend_kind_table_intact():
    lines = (ROOT / "docs" / "FRONTEND.md").read_text(encoding="utf-8").splitlines()
    header = lines.index("| kind | 呈现 |")
    assert re.match(r"^\|\s*-+", lines[header + 1]), lines[header + 1]
    rows = []
    i = header + 2
    while i < len(lines) and lines[i].lstrip().startswith("|"):
        rows.append(lines[i])
        i += 1
    kinds = [row.split("|")[1].strip() for row in rows]
    assert kinds == ["`chat`", "`form`", "`list`", "`console`", "`files`"]
    # 表格外的说明段落应在 files 行之后
    assert "列表 `type: \"tag\"` 列语义色" in "\n".join(lines[header + 2 + len(rows):])

    # 结构性扫描：不允许脱离表格的表行（表头由下一行分隔行识别）
    orphans = []
    for idx, line in enumerate(lines):
        if not line.lstrip().startswith("|"):
            continue
        prev = ""
        j = idx - 1
        while j >= 0 and not lines[j].strip():
            j -= 1
        if j >= 0:
            prev = lines[j]
        if prev.lstrip().startswith("|"):
            continue
        nxt = lines[idx + 1] if idx + 1 < len(lines) else ""
        if re.match(r"^\s*\|[\s:|-]+\|\s*$", nxt):
            continue  # 合法表头
        orphans.append(idx + 1)
    assert not orphans, f"存在脱离表格的行：{orphans}"


def test_docs_frontend_status_sort_order_matches_impl():
    docs = (ROOT / "docs" / "FRONTEND.md").read_text(encoding="utf-8")
    vue = (ROOT / "frontend" / "src" / "views" / "Credentials.vue").read_text(
        encoding="utf-8")
    m = re.search(r"const\s+STATUS_ORDER\s*=\s*\{([^}]*)\}", vue)
    assert m, "未找到 STATUS_ORDER"
    pairs = re.findall(r"(\w+)\s*:\s*(\d+)", m.group(1))
    expected = [key for key, _ in sorted(pairs, key=lambda kv: int(kv[1]))]
    assert expected == ["invalid", "error", "restricted", "unknown", "valid",
                        "plugin_disabled"]

    doc_m = re.search(r"「状态」的升序即「问题优先」（(.*?)；", docs, re.S)
    assert doc_m, "未找到状态升序说明"
    documented = re.findall(r"`([a-z_]+)`", doc_m.group(1))
    assert documented == expected, (documented, expected)


def test_cli_list_status_filter_accepts_restricted():
    with tempfile.TemporaryDirectory(prefix="kr-r73-cli-") as td:
        tmp = Path(td)
        state = tmp / "state.json"
        plugins_dir = tmp / "plugins"
        (plugins_dir / "api").mkdir(parents=True)
        shutil.copy2(ROOT / "plugins" / "api" / "category.json",
                     plugins_dir / "api" / "category.json")
        for ptype, status in (("test_offline_valid", "valid"),
                              ("test_offline_restricted", "restricted")):
            pdir = plugins_dir / ptype
            pdir.mkdir()
            (pdir / "manifest.json").write_text(json.dumps({
                "name": f"离线测试插件 {status}",
                "version": "1.0.0",
                "credential_type": ptype,
                "fields": [{
                    "key": "token", "label": "Token", "type": "password",
                    "required": True, "sensitive": True,
                }],
            }, ensure_ascii=False), encoding="utf-8")
            (pdir / "plugin.py").write_text(
                "from backend.plugin_sdk import VerifyResult\n\n\n"
                "def verify(data):\n"
                f"    return VerifyResult(status={status!r}, message='离线校验 {status}')\n",
                encoding="utf-8",
            )

        def cli(*args, password=PASSWORD):
            return run_cli(tmp, *args, password=password, state_file=state,
                           plugins_dir=plugins_dir)

        assert cli("init").returncode == 0
        for ptype, name in (("test_offline_valid", "valid-one"),
                            ("test_offline_restricted", "limited-one")):
            res = cli("--json", "add", "--type", ptype, "--name", name,
                      "-f", "token=dummy-token", "--no-verify")
            assert res.returncode == 0, res.stderr
        res = cli("--json", "verify", "--all")
        rows = json.loads(res.stdout)
        statuses = {row["name"]: row["status"] for row in rows}
        assert statuses == {"valid-one": "valid", "limited-one": "restricted"}

        res = cli("--json", "list", "--status", "restricted")
        assert res.returncode == 0, res.stderr
        rows = json.loads(res.stdout)
        assert [row["name"] for row in rows] == ["limited-one"]
        assert rows[0]["status"] == "restricted"

        human = cli("list", "--status", "restricted")
        assert human.returncode == 0, human.stderr
        assert "受限" in human.stdout and "limited-one" in human.stdout

        for status in ("valid", "restricted", "invalid", "error", "unknown"):
            res = cli("--json", "list", "--status", status)
            assert res.returncode == 0, (status, res.stderr)
            assert all(row["status"] == status for row in json.loads(res.stdout))

        # 派生状态 plugin_disabled 不是库内状态，仍由 argparse 拒绝
        bad = cli("list", "--status", "plugin_disabled")
        assert bad.returncode == 2
        assert "invalid choice" in bad.stderr


def main():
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
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
