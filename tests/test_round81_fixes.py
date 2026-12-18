"""Round 81 回归：CHANGELOG Unreleased 净变化描述与插件版本号一致性。

覆盖缺陷：
1. CHANGELOG Unreleased 残留多轮验收迭代的中间插件版本号，与当前 manifest / audit /
   mock 不一致；
2. 同一缺陷被拆分记录为多轮中间态修复（如 CodeBuddy 401/403 证据、跨字段 JSON 证据、
   5xx 欠费与短信网关判定），需按与 1.7.0 对比的净变化合并。

运行：.venv/bin/python tests/test_round81_fixes.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_VERSION_REF = re.compile(
    r"`?([a-z][a-z0-9]+_[a-z0-9_]+)`?\s*(?:（[^）]*）\s*)?(\d+\.\d+\.\d+)")
_AUDIT_ROW = re.compile(
    r"`([a-z][a-z0-9]+_[a-z0-9_]+)`[^\n|]*\|\s*(\d+\.\d+\.\d+)\s*\|")
_MOCK_ROW = re.compile(
    r'"version":\s*"([^"]+)".*?"credential_type":\s*"([^"]+)"')


def _manifests() -> dict[str, str]:
    versions: dict[str, str] = {}
    for path in sorted((ROOT / "plugins").glob("*/*/manifest.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        versions[data["credential_type"]] = data["version"]
    return versions


def _section(version: str) -> str:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    for section in re.split(r"(?m)^## \[", changelog)[1:]:
        head, _, body = section.partition("\n")
        if head.startswith(version + "]"):
            return body
    return ""


def _unreleased() -> str:
    """Unreleased 为空时回落到最新一个非空版本段（当前已发布版本）。"""
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    for section in re.split(r"(?m)^## \[", changelog)[1:]:
        body = section.split("\n", 1)[1] if "\n" in section else ""
        if body.strip():
            return body
    return ""


def test_unreleased_versions_match_manifests():
    """Unreleased 中每个插件版本引用都必须等于当前 manifest 的最终版本。"""
    manifests = _manifests()
    unreleased = _unreleased()
    mismatches = []
    for cred_type, version in _VERSION_REF.findall(unreleased):
        if cred_type not in manifests:
            continue
        if version != manifests[cred_type]:
            mismatches.append((cred_type, version, manifests[cred_type]))
    assert not mismatches, f"CHANGELOG Unreleased 存在过期版本引用：{mismatches}"

    # 直接锚定曾残留的中间版本，防止回退
    assert "llm_codebuddy` 1.0.9" not in unreleased
    assert "llm_codebuddy` 1.0.8" not in unreleased
    assert "cloud_ctyun` 1.0.3" not in unreleased
    assert "sms_gateway` 1.1.3" not in unreleased
    assert "llm_ark` 1.1.4" not in unreleased


def test_unreleased_fixes_are_merged_net_changes():
    """同类缺陷合并为净变化条目，不再保留多轮中间态标题。"""
    superseded = (
        "**同类 sweep：5xx 欠费结论与跨字段 JSON 证据匹配**",
        "**401/403 JSON 凭据无效证据漏判顶层非对象 JSON**",
        "**LLM 探针凭据无效证据漏判**",
        "**401/403 JSON 凭据无效证据跨字段误判**",
        "**CodeBuddy 401/403 JSON 证据漏判、跨字段误判与 refresh_token 误判有效**",
        "**钉钉换 token 跨字段拼接误判 invalid**",
        "**短信网关验证**",
        "**短信网关 Basic 令牌脱敏**",
        "**短信网关判定加固**",
    )

    # 1.8.0 已发布段的合并条目需完整保留，且不得残留中间态标题
    released_fixes = _section("1.8.0").split("### 修复", 1)[1]
    for merged in (
        "**LLM 协议层与相关插件验证假绿 / 假红**",
        "**其他插件 401/403 JSON 凭据无效证据匹配（同类 sweep）**",
        "**钉钉验证判定**",
        "**短信网关验证判定与脱敏**",
    ):
        assert merged in released_fixes, f"1.8.0 缺少合并后的净变化条目：{merged}"

    for title in superseded:
        assert title not in released_fixes, f"1.8.0 仍残留已被合并的中间态条目：{title}"

    # 新周期的 Unreleased 若含修复段，同样要求净变化标题去重、无中间态残留
    unreleased = _unreleased()
    if "### 修复" not in unreleased:
        return
    fixes = unreleased.split("### 修复", 1)[1]
    titles = re.findall(r"^- \*\*(.+?)\*\*", fixes, flags=re.M)
    assert len(titles) == len(set(titles)), "Unreleased 修复存在重复条目标题"
    for title in superseded:
        assert title not in fixes, f"Unreleased 仍残留已被合并的中间态条目：{title}"


def test_repo_docs_audit_and_mock_versions_match_manifests():
    """全仓同类 sweep：文档 / 审计表 / 开发模式 Mock 的插件版本与 manifest 一致。"""
    manifests = _manifests()
    mismatches = []
    for path in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")),
                 *sorted((ROOT / "delivery").glob("*.md"))]:
        text = path.read_text(encoding="utf-8")
        for cred_type, version in _VERSION_REF.findall(text):
            if cred_type in manifests and version != manifests[cred_type]:
                mismatches.append((path.name, cred_type, version, manifests[cred_type]))
    assert not mismatches, f"文档存在过期插件版本引用：{mismatches}"

    audit = (ROOT / "delivery" / "plugin-operations-audit.md").read_text(encoding="utf-8")
    checked = 0
    for cred_type, version in _AUDIT_ROW.findall(audit):
        if cred_type not in manifests:
            continue
        checked += 1
        assert version == manifests[cred_type], (
            f"操作审计版本过期：{cred_type} {version} != {manifests[cred_type]}")
    assert checked == len(manifests)

    mock = (ROOT / "frontend" / "src" / "api" / "mockPlugins.js").read_text(encoding="utf-8")
    mock_versions = {cred: version
                     for version, cred in _MOCK_ROW.findall(mock)}
    assert mock_versions == manifests, "mockPlugins.js 与 manifest 版本不一致"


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
