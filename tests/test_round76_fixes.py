"""Round 76 回归：has_actions 缓存文档补齐「插件代际」并与实现一致。

覆盖缺陷：``docs/FRONTEND.md`` 与 ``CHANGELOG.md`` 对行级 ``has_actions`` 缓存失效的描述
只列了 key 指纹、密文摘要、插件启用状态，遗漏实现实际使用的插件代际（插件重载 / 卸载 /
删除后自动失效）。

运行：.venv/bin/python tests/test_round76_fixes.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_NEEDLES = ("key 指纹", "密文摘要", "插件启用状态", "插件代际", "重载", "卸载", "删除")


def test_has_actions_cache_docs_mention_every_invalidation_key():
    """文档与更新日志写全缓存键四要素及插件代际失效场景。"""
    front = (ROOT / "docs" / "FRONTEND.md").read_text(encoding="utf-8")
    idx = front.index("`actions(data)` 是否非空计算")
    segment = front[idx:idx + 400]
    for needle in _NEEDLES:
        assert needle in segment, (
            f"docs/FRONTEND.md has_actions 缓存说明缺少：{needle}")

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    marker = "后端凭据列表行新增按凭据数据计算的"
    sections = [
        section.split("\n", 1)[1] for section in re.split(r"(?m)^## \[", changelog)[1:]
        if "\n" in section and section.split("\n", 1)[1].strip()
    ]
    # Unreleased 进入新周期后可能不含该条历史说明，改在已发布段中查找
    unreleased = next((s for s in sections if marker in s), "")
    pos = unreleased.index(marker)
    segment = unreleased[pos:pos + 300]
    for needle in _NEEDLES:
        assert needle in segment, (
            f"CHANGELOG.md has_actions 缓存说明缺少：{needle}")


def test_documented_generation_key_matches_implementation():
    """文档所述的插件代际确实参与 api._actions_cache 命中判定与写入。"""
    api_src = (ROOT / "backend" / "api.py").read_text(encoding="utf-8")
    match = re.search(r"def _cached_has_actions\(.*?\n(?=def |\Z)", api_src, re.S)
    assert match, "未找到 _cached_has_actions"
    body = match.group(0)
    assert "plugins_generation()" in body
    assert re.search(
        r"cached\[0\] == key_fp.*?cached\[3\] == generation", body, re.S)
    assert re.search(
        r"_actions_cache\[cid\] = \(key_fp, digest, enabled, generation, value\)",
        body)

    pm_src = (ROOT / "backend" / "plugin_manager.py").read_text(encoding="utf-8")
    assert "def plugins_generation()" in pm_src
    assert "def _bump_plugins_generation()" in pm_src
    # 加载 / 同步 / 卸载入口都会推进代际
    assert pm_src.count("_bump_plugins_generation()") >= 4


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
