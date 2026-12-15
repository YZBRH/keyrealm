"""字节扣子 Coze 插件：清单、工作区 / Bot 列表 / Bot 详情操作（FakeClient，不联网）。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "api" / "coze" / "plugin.py"
spec = importlib.util.spec_from_file_location("coze_actions_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

DATA = {"api_key": "pat_test", "base_url": "https://api.coze.cn"}


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def _pick(self, url):
        for key, value in self.responses.items():
            if key in url:
                return value
        return FakeResponse({"code": 0, "data": {}})

    def get(self, url, headers=None, params=None):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        return self._pick(url)


def use_client(client):
    plugin.make_client = lambda *a, **k: client


def test_manifest_identity_and_quota_hint():
    manifest = json.loads((PLUGIN_PATH.parent / "manifest.json").read_text())
    assert manifest["credential_type"] == "api_coze"
    assert manifest["version"] == "1.1.1"
    api_key = next(f for f in manifest["fields"] if f["key"] == "api_key")
    assert api_key["sensitive"] is True
    assert "配额" in api_key["hint"]


def test_actions_are_local_and_well_formed():
    assert plugin.actions({}) == []
    items = plugin.actions(DATA)
    ids = [item["id"] for item in items]
    assert ids == ["workspaces", "list_bots", "bot_detail"]
    by_id = {item["id"]: item for item in items}
    assert by_id["workspaces"]["kind"] == "list"
    assert by_id["list_bots"]["kind"] == "list"
    assert by_id["bot_detail"]["kind"] == "form"
    assert [c["key"] for c in by_id["list_bots"]["columns"]] == [
        "bot_id", "name", "description", "status"]
    # 行内下钻目标必须在同一个 actions() 里声明
    for item in items:
        for row_action in item.get("row_actions", []):
            assert row_action["id"] in ids
    assert by_id["workspaces"]["row_actions"][0]["params"]["space_id"] == "$row.id"
    assert by_id["list_bots"]["row_actions"][0]["params"]["bot_id"] == "$row.bot_id"
    assert [f["key"] for f in by_id["list_bots"]["fields"]] == [
        "space_id", "page", "page_size"]


def test_workspaces_list_rows():
    client = FakeClient({"/v1/workspaces": FakeResponse({
        "code": 0,
        "data": {"workspace_list": [{"id": "ws1", "name": "空间一"}], "total_count": 1},
    })})
    use_client(client)
    result = plugin.run_action("workspaces", {}, DATA)
    assert result["ok"] is True
    assert result["rows"] == [{"name": "空间一", "id": "ws1"}]
    assert result["total"] == 1
    assert client.calls[0]["headers"]["Authorization"] == "Bearer pat_test"


def test_workspaces_total_without_details_has_empty_text():
    # total > 0 但拿不到明细：字段可能变了，必须给出可诊断提示而不是「没有工作区」。
    client = FakeClient({"/v1/workspaces": FakeResponse({
        "code": 0, "data": {"total_count": 3},
    })})
    use_client(client)
    result = plugin.run_action("workspaces", {}, DATA)
    assert result == {
        "ok": True,
        "rows": [],
        "total": 3,
        "empty_text": "共 3 个工作区，但接口未返回明细（响应字段可能已变更）",
    }


def test_list_bots_rows_and_request_params():
    client = FakeClient({"/v1/bots": FakeResponse({
        "code": 0,
        "data": {"items": [{
            "id": "bot1", "name": "新闻助手",
            "description": "推送 AI 新闻", "is_published": True,
        }], "total": 1},
    })})
    use_client(client)
    result = plugin.run_action("list_bots", {"space_id": "ws1"}, DATA)
    assert result["ok"] is True
    assert result["rows"] == [{
        "bot_id": "bot1", "name": "新闻助手",
        "description": "推送 AI 新闻", "status": "已发布",
    }]
    assert result["total"] == 1
    assert result["has_more"] is False
    assert client.calls[0]["url"] == "https://api.coze.cn/v1/bots"
    assert client.calls[0]["params"] == {
        "workspace_id": "ws1", "page_num": 1, "page_size": 20}


def test_list_bots_pagination_and_has_more():
    client = FakeClient({"/v1/bots": FakeResponse({
        "code": 0,
        "data": {"items": [{"id": "bot1", "name": "A", "is_published": False}],
                 "total": 45},
    })})
    use_client(client)
    result = plugin.run_action(
        "list_bots", {"space_id": "ws1", "page": "1", "page_size": "20"}, DATA)
    assert result["ok"] is True
    assert result["total"] == 45
    assert result["has_more"] is True
    assert result["rows"][0]["status"] == "未发布"
    assert client.calls[0]["params"] == {
        "workspace_id": "ws1", "page_num": 1, "page_size": 20}

    use_client(client)
    result = plugin.run_action(
        "list_bots", {"space_id": "ws1", "page": "3", "page_size": "20"}, DATA)
    assert result["has_more"] is False
    # 越界 / 非法值被夹到合法范围
    use_client(client)
    plugin.run_action("list_bots", {"space_id": "ws1", "page": "0", "page_size": "999"}, DATA)
    assert client.calls[-1]["params"] == {
        "workspace_id": "ws1", "page_num": 1, "page_size": 100}


def test_list_bots_falls_back_to_legacy_envelope():
    client = FakeClient({"/v1/bots": FakeResponse({
        "code": 0,
        "data": {"space_bots": [{"bot_id": "bot1", "bot_name": "旧接口"}],
                 "total_count": 1},
    })})
    use_client(client)
    result = plugin.run_action("list_bots", {"space_id": "ws1"}, DATA)
    assert result["ok"] is True
    assert result["rows"][0]["status"] == "已发布"
    assert result["total"] == 1


def test_list_bots_business_error_in_200():
    use_client(FakeClient({"/v1/bots": FakeResponse(
        {"code": 4000, "msg": "space not found"})}))
    result = plugin.run_action("list_bots", {"space_id": "ws1"}, DATA)
    assert result["ok"] is False
    assert "space not found" in result["error"]


def test_list_bots_requires_space_id():
    use_client(FakeClient({}))
    result = plugin.run_action("list_bots", {}, DATA)
    assert result["ok"] is False
    assert "工作区 ID" in result["error"]


def test_bot_detail_output_and_path():
    client = FakeClient({"/v1/bots/": FakeResponse({
        "code": 0,
        "data": {"bot_id": "bot1", "name": "新闻助手", "description": "推送 AI 新闻",
                 "version": "1.2.3", "create_time": 1700000000},
    })})
    use_client(client)
    result = plugin.run_action("bot_detail", {"bot_id": "bot1"}, DATA)
    assert result["ok"] is True
    assert "新闻助手" in result["output"]
    assert "1.2.3" in result["output"]
    assert client.calls[0]["url"] == "https://api.coze.cn/v1/bots/bot1"


def test_bot_detail_missing_id_and_http_error():
    use_client(FakeClient({}))
    assert "Bot ID" in plugin.run_action("bot_detail", {}, DATA)["error"]
    use_client(FakeClient({"/v1/bots/": FakeResponse({"code": 7000}, 404)}))
    result = plugin.run_action("bot_detail", {"bot_id": "nope"}, DATA)
    assert result["ok"] is False
    assert "404" in result["error"]


def test_bot_detail_rejects_unsafe_ids_without_network():
    # bot_id 会拼进 URL 路径：路径穿越 / 查询串 / 空格 / 斜杠都必须本地拒绝。
    for bad in ("../workspaces", "a?b", "a b", "a/b", "..", "", "a#b"):
        client = FakeClient({})
        use_client(client)
        result = plugin.run_action("bot_detail", {"bot_id": bad}, DATA)
        assert result == {"ok": False, "error": "Bot ID 格式不正确"}, (bad, result)
        assert client.calls == [], bad


def test_bot_detail_accepts_letters_digits_underscore_hyphen():
    client = FakeClient({"/v1/bots/": FakeResponse({
        "code": 0, "data": {"bot_id": "Bot_1-a", "name": "合法 ID"},
    })})
    use_client(client)
    result = plugin.run_action("bot_detail", {"bot_id": "Bot_1-a"}, DATA)
    assert result["ok"] is True
    assert client.calls[0]["url"] == "https://api.coze.cn/v1/bots/Bot_1-a"


def test_unknown_action_and_missing_key():
    assert plugin.run_action("nope", {}, DATA) == {"ok": False, "error": "未知操作"}
    assert plugin.run_action("workspaces", {}, {}) == {"ok": False, "error": "缺少 API Key"}


def test_verify_200_business_error_is_not_valid():
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 4100, "msg": "authentication failed"})}))
    result = plugin.verify(DATA)
    assert result.status != "valid"
    assert result.status in ("invalid", "error")
    assert "4100" in result.message


def test_verify_403_invalid_key_body_is_invalid():
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 4100, "msg": "invalid api key"}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "invalid"
    assert "403" in result.message


def test_verify_403_permission_semantics_wins_over_invalid_phrase():
    """同时含 invalid 短语与权限/作用域语义时权限优先判 restricted，避免假红。"""
    cases = (
        {"code": 4003, "msg": "token is invalid or insufficient scope"},
        {"code": 4003, "msg": "invalid api key due to missing permission"},
    )
    for payload in cases:
        use_client(FakeClient({"/v1/workspaces": FakeResponse(payload, 403)}))
        result = plugin.verify(DATA)
        assert result.status == "restricted", (payload, result)
        assert "403" in result.message


def test_verify_403_permission_body_is_restricted():
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 4003, "msg": "permission denied"}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "restricted"
    assert "403" in result.message


def test_verify_403_empty_or_html_body_is_error_not_restricted():
    """403 空体 / HTML 门户页不能判 restricted，更不能声称已认证。"""
    for payload in (None, {}, "<html><body>403 Forbidden</body></html>"):
        use_client(FakeClient({"/v1/workspaces": FakeResponse(payload, 403)}))
        result = plugin.verify(DATA)
        assert result.status == "error", (payload, result)
        assert "403" in result.message
        assert "JSON" in result.message
        assert "WAF" in result.message or "门户" in result.message


def test_verify_403_scope_permission_is_restricted_not_invalid():
    """``invalid scope`` 是权限语义，不能因裸 ``invalid`` 子串误判成密钥无效。"""
    cases = (
        {"code": 4003, "msg": "invalid scope"},
        {"code": 4003, "msg": "permission denied"},
        {"code": 4003, "msg": "access denied"},
        {"code": 4003, "msg": "权限不足"},
    )
    for payload in cases:
        use_client(FakeClient({"/v1/workspaces": FakeResponse(payload, 403)}))
        result = plugin.verify(DATA)
        assert result.status == "restricted", (payload, result)
        assert "403" in result.message


def test_verify_403_unclassified_json_is_error():
    """403 JSON 既没说密钥失效、也没说权限不足时只能报 error，不能猜。"""
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 9999, "msg": "unexpected upstream failure"}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "403" in result.message
    assert "未提供" in result.message


def test_verify_401_is_invalid():
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 4100, "msg": "authentication failed"}, 401)}))
    result = plugin.verify(DATA)
    assert result.status == "invalid"
    assert "401" in result.message


def test_verify_200_boolean_code_is_error():
    """布尔 False 在 Python 里等于 0，不能被当成成功业务码。"""
    for code in (False, True):
        use_client(FakeClient({"/v1/workspaces": FakeResponse(
            {"code": code, "msg": "not a real success"})}))
        result = plugin.verify(DATA)
        assert result.status == "error", (code, result.status)


def test_verify_403_invalid_api_token_phrase_is_invalid():
    """``Invalid API token`` 才是指向密钥失效的精确短语（不能用裸 invalid）。"""
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 4100, "msg": "Invalid API token"}, 403)}))
    result = plugin.verify(DATA)
    assert result.status == "invalid", result
    assert "403" in result.message


def test_workspaces_200_boolean_code_is_error():
    """操作层与 verify 同口径：布尔 code 不是成功码。"""
    for code in (False, True):
        use_client(FakeClient({"/v1/workspaces": FakeResponse(
            {"code": code, "msg": "not a real success"})}))
        result = plugin.run_action("workspaces", {}, DATA)
        assert result["ok"] is False, (code, result)


def test_verify_200_non_json_is_error():
    use_client(FakeClient({"/v1/workspaces": FakeResponse("<html>not json")}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "JSON" in result.message


def test_verify_200_code_zero_is_valid():
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 0, "data": {"workspace_list": [], "total_count": 0}})}))
    result = plugin.verify(DATA)
    assert result.status == "valid"


def test_verify_200_missing_business_code_is_error():
    """200 但缺业务 code（门户页/代理页/异常网关）不能判有效。"""
    use_client(FakeClient({"/v1/workspaces": FakeResponse({})}))
    result = plugin.verify(DATA)
    assert result.status == "error"
    assert "code" in result.message.lower()

    use_client(FakeClient({"/v1/workspaces": FakeResponse({"foo": "bar"})}))
    result = plugin.verify(DATA)
    assert result.status == "error"


def test_verify_non_2xx_is_never_valid():
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 0, "data": {"workspace_list": []}}, 500)}))
    result = plugin.verify(DATA)
    assert result.status != "valid"
    assert result.status == "error"


def test_workspaces_200_non_json_is_error():
    use_client(FakeClient({"/v1/workspaces": FakeResponse("<html>not json")}))
    result = plugin.run_action("workspaces", {}, DATA)
    assert result["ok"] is False
    assert "JSON" in result["error"]


def test_workspaces_200_missing_business_code_is_error():
    for payload in ({}, {"detail": "proxy"}):
        use_client(FakeClient({"/v1/workspaces": FakeResponse(payload)}))
        result = plugin.run_action("workspaces", {}, DATA)
        assert result["ok"] is False, (payload, result)
        assert "code" in result["error"].lower() or "业务" in result["error"]


def test_workspaces_operation_403_permission_semantics_wins_over_invalid_phrase():
    """操作层与 verify 同口径：权限语义优先于 invalid 短语。"""
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 4003, "msg": "token is invalid or insufficient scope"}, 403)}))
    result = plugin.run_action("workspaces", {}, DATA)
    assert result["ok"] is False
    assert "权限不足" in result["error"]


def test_workspaces_operation_403_messages_are_evidence_based():
    """操作层 403 与 verify 同口径：权限 JSON 提示权限不足，空体/HTML 提示可能被拦截。"""
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 4003, "msg": "permission denied"}, 403)}))
    result = plugin.run_action("workspaces", {}, DATA)
    assert result["ok"] is False and "权限不足" in result["error"]

    for payload in (None, {}, "<html>403</html>"):
        use_client(FakeClient({"/v1/workspaces": FakeResponse(payload, 403)}))
        result = plugin.run_action("workspaces", {}, DATA)
        assert result["ok"] is False, (payload, result)
        assert "JSON" in result["error"]
        assert "WAF" in result["error"] or "门户" in result["error"]

    # 明确 invalid 短语时给出「密钥被拒绝」
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 4100, "msg": "invalid token"}, 403)}))
    result = plugin.run_action("workspaces", {}, DATA)
    assert result["ok"] is False and "上游拒绝" in result["error"]

    # 无法分类的 JSON 不猜
    use_client(FakeClient({"/v1/workspaces": FakeResponse(
        {"code": 9999, "msg": "upstream broken"}, 403)}))
    result = plugin.run_action("workspaces", {}, DATA)
    assert result["ok"] is False and "无法确认" in result["error"]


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
