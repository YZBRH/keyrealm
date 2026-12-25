"""OpenAI ChatGPT 登录态额度窗口展示测试（不联网）。

覆盖：五小时 / 周两个窗口的时长辨认与剩余换算、缺失 / 单窗口、百分比边界与异常值、
verify 集成（Status / account_info / 不再出现旧「使用率」），以及前端附加信息渲染字符串。

运行：.venv/bin/python tests/test_openai_chatgpt_usage.py
"""
from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "llm"))

_spec = importlib.util.spec_from_file_location(
    "openai_plugin", ROOT / "plugins" / "llm" / "openai" / "plugin.py")
oa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(oa)


def _b64(obj) -> str:
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _jwt(claims: dict) -> str:
    return f"{_b64({'alg': 'none'})}.{_b64(claims)}.sig"


def _chgpt_token(plan: str = "plus") -> str:
    return _jwt({
        "email": "demo@example.com",
        "exp": int(time.time()) + 3600,
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan},
    })


class _FakeClient:
    def __init__(self, routes: dict, calls: list):
        self.routes = routes
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None, **kwargs):
        self.calls.append((url, headers))
        route = self.routes.get(url)
        if isinstance(route, Exception):
            raise route
        return route


def _fake_make_client(routes: dict, calls: list):
    return lambda *a, **k: _FakeClient(routes, calls)


def _usage_payload(primary=None, secondary=None):
    rate_limit = {}
    if primary is not None:
        rate_limit["primary_window"] = primary
    if secondary is not None:
        rate_limit["secondary_window"] = secondary
    return {"rate_limit": rate_limit}


def _window(seconds, used_percent):
    return {"limit_window_seconds": seconds, "used_percent": used_percent}


# ── 解析层 ────────────────────────────────────────────────

def test_parse_both_windows_by_duration_order_independent():
    # primary/secondary 顺序不可信：primary 给周窗、secondary 给 5 小时窗
    rel = oa._parse_usage_windows({
        "primary_window": _window(604800, 23),
        "secondary_window": _window(18000, 44),
    })
    assert rel == {"五小时剩余": "56%", "周剩余": "77%"}
    assert list(rel) == ["五小时剩余", "周剩余"]

    rel = oa._parse_usage_windows({
        "primary_window": _window(18000, 44),
        "secondary_window": _window(604800, 23),
    })
    assert rel == {"五小时剩余": "56%", "周剩余": "77%"}
    assert list(rel) == ["五小时剩余", "周剩余"]


def test_parse_single_and_missing_windows():
    assert oa._parse_usage_windows({
        "primary_window": _window(18000, 44),
    }) == {"五小时剩余": "56%"}
    assert oa._parse_usage_windows({
        "secondary_window": _window(604800, 23),
    }) == {"周剩余": "77%"}

    assert oa._parse_usage_windows(None) is None
    assert oa._parse_usage_windows({}) is None
    # 认不出时长（缺失 / 未知）不硬套标签
    assert oa._parse_usage_windows({
        "primary_window": {"used_percent": 10},
        "secondary_window": _window(3600, 10),
    }) is None
    # 一个窗口缺 used_percent 不影响另一个
    assert oa._parse_usage_windows({
        "primary_window": _window(18000, None),
        "secondary_window": _window(604800, 23),
    }) == {"周剩余": "77%"}


def test_remaining_percent_boundaries_and_invalid_values():
    assert oa._remaining_percent_text(0) == "100%"
    assert oa._remaining_percent_text(100) == "0%"
    assert oa._remaining_percent_text(-12) == "100%"
    assert oa._remaining_percent_text(140) == "0%"
    assert oa._remaining_percent_text(43.6) == "56%"   # 100-43.6=56.4
    assert oa._remaining_percent_text(43.4) == "57%"   # 100-43.4=56.6
    assert oa._remaining_percent_text("25.4") == "75%"
    for bad in (None, "", "abc", [], {}, float("nan"), float("inf"), float("-inf")):
        assert oa._remaining_percent_text(bad) is None


def test_fetch_usage_windows_http_and_header():
    calls = []
    routes = {
        oa.CHATGPT_USAGE_URL: httpx.Response(200, json=_usage_payload(
            primary=_window(18000, 44), secondary=_window(604800, 23)))
    }
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)):
        rel = oa._fetch_usage_windows("tok", "acct-1")
    assert rel == {"五小时剩余": "56%", "周剩余": "77%"}
    assert calls[0][0] == oa.CHATGPT_USAGE_URL
    assert calls[0][1]["Authorization"] == "Bearer tok"
    assert calls[0][1]["originator"] == oa.ORIGINATOR
    assert calls[0][1]["chatgpt-account-id"] == "acct-1"

    for bad in (
        httpx.Response(403, text="challenge"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"rate_limit": None}),
    ):
        with patch.object(oa, "make_client", _fake_make_client(
                {oa.CHATGPT_USAGE_URL: bad}, [])):
            assert oa._fetch_usage_windows("tok", "") is None

    with patch.object(oa, "make_client", _fake_make_client(
            {oa.CHATGPT_USAGE_URL: httpx.ConnectError("boom")}, [])):
        assert oa._fetch_usage_windows("tok", "") is None


# ── verify 集成 ───────────────────────────────────────────

def _verify_with(plan: str, usage_response, me_response=None):
    calls = []
    routes = {
        oa.CHATGPT_USAGE_URL: usage_response,
        oa.CHATGPT_ME_URL: me_response or httpx.Response(200, json={}),
    }
    data = {"auth_mode": "chatgpt", "access_token": _chgpt_token(plan)}
    with patch.object(oa, "make_client", _fake_make_client(routes, calls)):
        result = oa.verify(data)
    return result, calls


def test_verify_chatgpt_shows_two_remaining_lines_not_usage_rate():
    result, calls = _verify_with(
        "plus",
        httpx.Response(200, json=_usage_payload(
            primary=_window(604800, 23), secondary=_window(18000, 44))),
    )
    assert result.status == "valid"
    assert "登录态有效" in result.message
    assert result.account_info == {
        "plan": "Plus",
        "五小时剩余": "56%",
        "周剩余": "77%",
    }
    assert list(result.account_info) == ["plan", "五小时剩余", "周剩余"]
    assert "email" not in result.account_info
    assert "usage_rate" not in result.account_info
    dumped = json.dumps(result.account_info, ensure_ascii=False)
    assert "使用率" not in dumped
    assert "邮箱" not in dumped
    assert "demo@example.com" not in dumped
    assert _extra_lines(result.account_info) == [
        "套餐 Plus",
        "五小时剩余 56%",
        "周剩余 77%",
    ]
    assert [url for url, _h in calls] == [oa.CHATGPT_USAGE_URL, oa.CHATGPT_ME_URL]


def test_token_info_keeps_email_in_details():
    result = oa.run_action(
        "token_info", {}, {"auth_mode": "chatgpt", "access_token": _chgpt_token("plus")})
    assert result["ok"] is True
    rows = {row["field"]: row["value"] for row in result["rows"]}
    assert rows["邮箱"] == "demo@example.com"
    assert rows["套餐"] == "Plus"


def test_verify_chatgpt_single_window_only():
    result, _ = _verify_with(
        "plus",
        httpx.Response(200, json=_usage_payload(primary=_window(604800, 23))),
    )
    assert result.status == "valid"
    assert result.account_info == {
        "plan": "Plus",
        "周剩余": "77%",
    }


def test_verify_chatgpt_usage_failure_keeps_verdict_without_quota_lines():
    result, _ = _verify_with("plus", httpx.Response(403, text="challenge"))
    assert result.status == "valid"
    assert "登录态有效" in result.message
    assert result.account_info == {"plan": "Plus"}


def test_verify_chatgpt_free_plan_skips_usage_request():
    result, calls = _verify_with("free", httpx.Response(200, json=_usage_payload()))
    assert result.status == "valid"
    assert result.account_info == {"plan": "Free"}
    assert [url for url, _h in calls] == [oa.CHATGPT_ME_URL]


# ── 前端附加信息渲染（复用现有 extraLines，不启动浏览器） ─────

def _extra_lines(info):
    vue = (ROOT / "frontend" / "src" / "views" / "Credentials.vue").read_text(encoding="utf-8")
    start = vue.index("// account_info 常见键的中文标签")
    end = vue.index("function notesOf(row)", start)
    code = vue[start:end]
    script = (
        f"const code = {json.dumps(code)};\n"
        "const api = new Function(code + '; return { extraLines }')();\n"
        f"const lines = api.extraLines({{ status_detail: {{ account_info: {json.dumps(info, ensure_ascii=False)} }} }});\n"
        "console.log(JSON.stringify(lines));\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败：{proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_frontend_extra_lines_match_minimax_style():
    openai_lines = _extra_lines({
        "plan": "Plus",
        "五小时剩余": "56%",
        "周剩余": "77%",
    })
    assert openai_lines == [
        "套餐 Plus",
        "五小时剩余 56%",
        "周剩余 77%",
    ]
    assert all("使用率" not in line for line in openai_lines)
    assert all("邮箱" not in line for line in openai_lines)

    minimax_lines = _extra_lines({
        "套餐": "MiniMax M Plan",
        "五小时剩余": "56%",
        "周剩余": "77%",
    })
    assert minimax_lines == [
        "套餐 MiniMax M Plan",
        "五小时剩余 56%",
        "周剩余 77%",
    ]

    partial = _extra_lines({
        "plan": "Plus",
        "五小时剩余": "100%",
    })
    assert partial == ["套餐 Plus", "五小时剩余 100%"]


def test_frontend_extra_lines_caches_per_account_info_object():
    vue = (ROOT / "frontend" / "src" / "views" / "Credentials.vue").read_text(encoding="utf-8")
    start = vue.index("// account_info 常见键的中文标签")
    end = vue.index("function notesOf(row)", start)
    code = vue[start:end]
    script = (
        f"const code = {json.dumps(code)};\n"
        "const api = new Function(code + '; return { extraLines }')();\n"
        "const row = { status_detail: { account_info: { plan: 'Plus', '五小时剩余': '99.99%' } } };\n"
        "const a = api.extraLines(row);\n"
        "const b = api.extraLines(row);\n"
        "console.log(JSON.stringify({ same: a === b, lines: a }));\n"
    )
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node 执行失败：{proc.stderr}"
    payload = json.loads(proc.stdout.strip())
    assert payload["same"] is True
    assert payload["lines"] == ["套餐 Plus", "五小时剩余 99.99%"]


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
