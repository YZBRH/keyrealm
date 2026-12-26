"""CommandCode 插件：离线 mock 验证、模型列表、对话与账号信息。"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LLM_DIR = ROOT / "plugins" / "llm"
sys.path.insert(0, str(LLM_DIR))

from backend.plugin_sdk import VerifyResult  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "commandcode_plugin_test", LLM_DIR / "commandcode" / "plugin.py")
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

BASE = "https://api.commandcode.ai/provider/v1"
DATA = {"api_key": "sk-test", "base_url": BASE}

CREDITS = {
    "credits": {
        "belowThreshold": False,
        "creditThreshold": 0,
        "monthlyCredits": 1.612401922,
        "purchasedCredits": 0.5,
        "freeCredits": 0.25,
    },
    "windowLimits": {
        "limited": True,
        "exceeded": None,
        "fiveHour": {
            "used": 1.8375e-05, "cap": 14, "exceeded": False,
            "resetAt": 1798313832622,
        },
        "weekly": {
            "used": 0.9846441575, "cap": 35, "exceeded": False,
            "resetAt": 1798706682633,
        },
    },
    "sandboxAccess": True,
    "sandboxMinutes": {
        "usedMinutes": 0, "limitMinutes": 0, "overageUsd": 0,
        "resetAt": 1798761600000,
    },
    "moat": None,
}
SUBS = {
    "success": True,
    "data": {
        "id": "sub_1", "status": "active", "planId": "individual-goat",
        "priceId": "price_1", "quantity": 1,
        "createdAt": "2026-12-02T03:29:08.000Z",
        "currentPeriodStart": "2026-12-02T03:29:08.000Z",
        "currentPeriodEnd": "2027-01-02T03:29:08.000Z",
        "cancelAtPeriodEnd": False, "endedAt": None,
        "userId": "u-1", "orgId": None, "metadata": {"commandCode": "true"},
    },
}
WHOAMI = {
    "success": True,
    "user": {"id": "u-1", "name": "Alice", "email": "alice@example.test",
             "userName": "alice"},
    "org": None,
}


def test_manifest_shape():
    manifest = json.loads((LLM_DIR / "commandcode" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["name"] == plugin.NAME == "CommandCode"
    assert manifest["version"] == "1.1.0"
    assert manifest["credential_type"] == "llm_commandcode"
    assert manifest["author"] == "Keyrealm"
    assert manifest["icon"] == "logo.png"
    fields = {f["key"]: f for f in manifest["fields"]}
    assert set(fields) == {"base_url", "api_key", "probe_chat", "probe_model", "notes"}
    assert fields["base_url"]["default"] == BASE
    assert fields["base_url"]["presets"] == [
        {"label": "CommandCode 官方 provider", "value": BASE}]
    assert fields["api_key"]["type"] == "password" and fields["api_key"]["sensitive"] is True
    assert fields["probe_chat"]["type"] == "checkbox"
    assert fields["probe_model"]["type"] == "model"


def test_validate_requires_api_key():
    assert plugin.validate(None) == ["配置数据为空"]
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"base_url": "https://example.test/v1"}) == ["API Key 不能为空"]
    assert plugin.validate({"base_url": "https://example.test/v1", "api_key": "  "}) == [
        "API Key 不能为空"]
    assert plugin.validate({"api_key": "sk-test"}) == []
    assert plugin.validate({"api_key": "sk-test", "base_url": BASE}) == []


def test_verify_uses_openai_models_probe():
    expected = VerifyResult(status="valid", message="凭证有效")
    with patch.object(plugin, "probe_openai_models", return_value=expected) as probe, \
            patch.object(plugin, "_alpha_get_many", return_value={}) as alpha:
        result = plugin.verify(DATA)
    probe.assert_called_once_with(BASE, "sk-test")
    alpha.assert_called_once_with(
        BASE, "sk-test", (plugin._CREDITS_PATH, plugin._SUBSCRIPTIONS_PATH))
    assert result is expected

    custom = "https://example.test/provider/v1"
    with patch.object(plugin, "probe_openai_models",
                      return_value=VerifyResult(status="error", message="x")) as probe, \
            patch.object(plugin, "_alpha_get_many") as alpha:
        result = plugin.verify({"api_key": " sk2 ", "base_url": custom})
    probe.assert_called_once_with(custom, "sk2")
    alpha.assert_not_called()
    assert result.status == "error"


def test_verify_billing_info_order_and_format():
    expected = VerifyResult(status="valid", message="凭证有效")
    payloads = {plugin._CREDITS_PATH: CREDITS, plugin._SUBSCRIPTIONS_PATH: SUBS}
    with patch.object(plugin, "probe_openai_models", return_value=expected), \
            patch.object(plugin, "_alpha_get_many", return_value=payloads):
        result = plugin.verify(DATA)
    assert result is expected
    assert result.status == "valid"
    assert list(result.account_info.items()) == [
        ("套餐/状态", "individual-goat（active）"),
        ("五小时剩余", "100%"),
        ("周剩余", "97.19%"),
        ("月度剩余", "1.61 credits"),
        ("购买剩余", "0.5 credits"),
        ("免费剩余", "0.25 credits"),
    ]


def test_verify_alpha_failure_keeps_valid():
    result = VerifyResult(status="valid", message="凭证有效")
    with patch.object(plugin, "probe_openai_models", return_value=result), \
            patch.object(plugin, "_alpha_get_many", return_value={
                plugin._CREDITS_PATH: None, plugin._SUBSCRIPTIONS_PATH: None}):
        verified = plugin.verify(DATA)
    assert verified.status == "valid"
    assert verified.account_info is None


def test_billing_info_tolerates_bad_values():
    credits = {
        "credits": {
            "monthlyCredits": "3.50",
            "purchasedCredits": True,
            "freeCredits": float("inf"),
        },
        "windowLimits": {
            "fiveHour": {"used": True, "cap": 14},
            "weekly": {"used": "0.5", "cap": "2"},
        },
    }
    assert plugin._billing_info(credits, {}, "k") == {
        "周剩余": "75%", "月度剩余": "3.5 credits"}

    zero = {
        "credits": {"monthlyCredits": 0, "purchasedCredits": 0, "freeCredits": 0},
        "windowLimits": {
            "fiveHour": {"used": 5, "cap": 0},
            "weekly": {"used": 2, "cap": 1},
        },
    }
    assert plugin._billing_info(zero, {"data": {"status": "active"}}, "k") == {
        "套餐/状态": "active", "周剩余": "0%", "月度剩余": "0 credits"}

    assert plugin._remaining_pct({"used": float("nan"), "cap": 1}) is None
    assert plugin._remaining_pct({"used": 1, "cap": float("inf")}) is None
    assert plugin._remaining_pct({"used": "bad", "cap": 1}) is None


def test_alpha_get_many_reuses_one_client_and_accepts_partial_failure():
    calls = []

    class FakeClient:
        def __init__(self):
            self.responses = [httpx.Response(200, json={"ok": True}),
                              RuntimeError("boom")]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None):
            calls.append((url, headers))
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    client = FakeClient()
    with patch.object(plugin, "make_client", return_value=client) as factory:
        payloads = plugin._alpha_get_many(
            BASE, "sk-test", ("/alpha/billing/credits", "/alpha/whoami"))
    factory.assert_called_once_with()
    assert payloads == {"/alpha/billing/credits": {"ok": True}, "/alpha/whoami": None}
    assert [url for url, _headers in calls] == [
        "https://api.commandcode.ai/alpha/billing/credits",
        "https://api.commandcode.ai/alpha/whoami",
    ]
    assert all(headers["Authorization"] == "Bearer sk-test" for _url, headers in calls)
    assert all(headers["User-Agent"] == plugin._ALPHA_UA for _url, headers in calls)


def test_verify_empty_key_and_guarded_exception():
    with patch.object(plugin, "probe_openai_models") as probe:
        assert plugin.verify({"base_url": BASE}).status == "invalid"
        probe.assert_not_called()
    with patch.object(plugin, "probe_openai_models", side_effect=RuntimeError("boom")):
        result = plugin.verify(DATA)
    assert result.status == "error"


def test_list_models_delegates_to_fetch_models():
    for force in (False, True):
        with patch.object(plugin, "fetch_models", return_value=["claude-sonnet-5-6"]) as fetch:
            assert plugin.list_models(DATA, force=force) == ["claude-sonnet-5-6"]
        fetch.assert_called_once_with("openai", BASE, "sk-test", force)


def test_actions_require_api_key():
    assert plugin.actions({}) == []
    assert plugin.actions({"api_key": "  "}) == []
    assert plugin.actions(DATA) == [
        {"id": "chat", "name": "简单对话", "kind": "chat", "model": ""},
        {
            "id": "account_info", "name": "获取账号信息", "kind": "list",
            "submit": "刷新", "empty_text": "未获取到账号信息",
            "columns": [{"key": "field", "label": "字段", "width": 140},
                        {"key": "value", "label": "值"}],
        },
    ]


def test_run_action_account_info_full_fields_and_key_filtering():
    credits = dict(CREDITS, extra_top="keep")
    credits["credits"] = dict(CREDITS["credits"], leaked="prefix sk-test suffix")
    payloads = {
        plugin._WHOAMI_PATH: WHOAMI,
        plugin._SUBSCRIPTIONS_PATH: SUBS,
        plugin._CREDITS_PATH: credits,
    }
    with patch.object(plugin, "_alpha_get_many", return_value=payloads) as alpha:
        result = plugin.run_action("account_info", {}, DATA)
    alpha.assert_called_once_with(
        BASE, "sk-test", (plugin._WHOAMI_PATH, plugin._SUBSCRIPTIONS_PATH,
                          plugin._CREDITS_PATH))
    assert result["ok"] is True and result["total"] == len(result["rows"])
    rows = {row["field"]: row["value"] for row in result["rows"]}
    assert rows["用户 ID"] == "u-1"
    assert rows["名称"] == "Alice"
    assert rows["邮箱"] == "alice@example.test"
    assert rows["用户名"] == "alice"
    assert rows["订阅状态"] == "active"
    assert rows["套餐"] == "individual-goat"
    assert rows["价格 ID"] == "price_1"
    assert rows["订阅用户 ID"] == "u-1"
    assert rows["五小时已用"] == str(1.8375e-05)
    assert rows["五小时上限"] == "14"
    assert rows["月度剩余"] == "1.612401922"
    assert rows["extra_top"] == "keep"
    assert "leaked" not in rows
    assert "sk-test" not in str(result)


def test_run_action_account_info_failures():
    assert plugin.run_action("account_info", {}, {}) == {
        "ok": False, "error": "API Key 为空"}
    with patch.object(plugin, "_alpha_get_many", return_value={
            plugin._WHOAMI_PATH: None, plugin._SUBSCRIPTIONS_PATH: None,
            plugin._CREDITS_PATH: None}):
        result = plugin.run_action("account_info", {}, DATA)
    assert result == {"ok": False, "error": "获取 CommandCode 账号信息失败"}


def test_run_action_chat_explicit_and_auto_model():
    messages = [{"role": "user", "content": "hi"}]
    with patch.object(plugin, "chat_completion", return_value={"ok": True}) as chat, \
            patch.object(plugin, "list_models", side_effect=AssertionError("should not list")):
        assert plugin.run_action("chat", {"model": "claude-sonnet-5-6", "messages": messages}, DATA) == {
            "ok": True}
    chat.assert_called_once_with(
        BASE, "sk-test", "claude-sonnet-5-6", messages, protocol="openai")

    with patch.object(plugin, "chat_completion", return_value={"ok": True}) as chat, \
            patch.object(plugin, "list_models", return_value=["auto-model"]):
        assert plugin.run_action("chat", {"messages": messages}, DATA) == {"ok": True}
    assert chat.call_args.args[2] == "auto-model"


def test_run_action_errors_and_no_model():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    with patch.object(plugin, "list_models", return_value=[]):
        result = plugin.run_action("chat", {}, DATA)
    assert result["ok"] is False and "无法确定模型" in result["error"]


def test_stream_action_delegates_and_handles_unknown():
    on_delta = lambda text: None  # noqa: E731
    messages = [{"role": "user", "content": "hi"}]
    with patch.object(plugin, "chat_completion_stream", return_value={"ok": True}) as stream:
        result = plugin.stream_action(
            "chat", {"model": "claude-sonnet-5-6", "messages": messages}, DATA, on_delta)
    assert result == {"ok": True}
    stream.assert_called_once_with(
        BASE, "sk-test", "claude-sonnet-5-6", messages, protocol="openai", on_delta=on_delta)
    assert plugin.stream_action("nope", {}, DATA, on_delta) == {
        "ok": False, "error": "未知操作"}


def test_display_summary_and_quota_probe_default_off():
    assert plugin.get_display_summary({}) == f"CommandCode | {BASE}"
    assert plugin.get_display_summary({"base_url": "https://x/v1"}) == "CommandCode | https://x/v1"
    assert callable(plugin.quota_probe)
    assert plugin.quota_probe({"api_key": "sk-test", "base_url": BASE}) is None
