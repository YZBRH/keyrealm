"""Gitee 插件单测：validate + verify + actions 分支（FakeClient，不联网）。"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PLUGIN_PATH = ROOT / "plugins" / "dev" / "gitee" / "plugin.py"
spec = importlib.util.spec_from_file_location("gitee_plugin_test", PLUGIN_PATH)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

TOKEN = "fake-gitee-token-0123456789"
DATA = {"access_token": TOKEN}
_NOT_JSON = object()


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self._payload = payload
        self.status_code = status
        if text is not None:
            self.text = text
        elif payload is _NOT_JSON:
            self.text = "<html>portal page</html>"
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is _NOT_JSON:
            raise ValueError("not json")
        return self._payload


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self._payload = payload
        self.status_code = status
        if text is not None:
            self.text = text
        elif payload is _NOT_JSON:
            self.text = "<html>portal page</html>"
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if self._payload is _NOT_JSON:
            raise ValueError("not json")
        return self._payload


class FakeStreamResponse:
    """流式响应桩：download_to_file 只用 status_code 与 iter_bytes。"""

    def __init__(self, chunks, status=200):
        self._chunks = list(chunks)
        self.status_code = status

    def iter_bytes(self, chunk_size):
        for chunk in self._chunks:
            yield chunk


class FakeClient:
    def __init__(self, response=None):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None, params=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    def stream(self, method, url, headers=None, params=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        if isinstance(self.response, Exception):
            raise self.response
        return contextlib.nullcontext(self.response)


class SeqClient(FakeClient):
    """按顺序返回多个响应，供一次操作测试多次请求（当前操作均为单请求）。"""
    def __init__(self, *responses):
        super().__init__()
        self.responses = list(responses)

    def _next(self):
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def get(self, url, headers=None, params=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        return self._next()

    def stream(self, method, url, headers=None, params=None, **kwargs):
        self.calls.append({"url": url, "headers": headers or {}, "params": params or {}})
        return contextlib.nullcontext(self._next())


def _verify(response, data=None):
    client = FakeClient(response)
    original = plugin.make_client
    plugin.make_client = lambda *a, **k: client
    try:
        result = plugin.verify(data if data is not None else DATA)
    finally:
        plugin.make_client = original
    return result, client


def _action(action_id, params=None, data=None, *responses):
    client = SeqClient(*responses)
    original = plugin.make_client
    plugin.make_client = lambda *a, **k: client
    try:
        result = plugin.run_action(action_id, params or {}, data if data is not None else DATA)
    finally:
        plugin.make_client = original
    return result, client


def test_validate():
    assert plugin.validate(None) == ["配置数据为空"]
    assert plugin.validate({}) == ["配置数据为空"]
    assert plugin.validate({"access_token": "   "}) == ["私人令牌不能为空"]
    assert plugin.validate(DATA) == []


def test_verify_valid_extracts_account_info_and_uses_expected_endpoint():
    result, client = _verify(FakeResponse(
        {"id": 12345, "login": "alice", "name": "Alice"}))
    assert result.status == "valid", result
    assert result.account_info == {
        "username": "alice", "user_id": 12345, "name": "Alice"}
    call = client.calls[0]
    assert call["url"] == "https://gitee.com/api/v5/user"
    assert call["params"] == {"access_token": TOKEN}
    assert call["headers"]["Accept"] == "application/json"


def test_verify_valid_minimal_shapes():
    for payload, info in (
        ({"login": "bob"}, {"username": "bob"}),
        ({"id": "99"}, {"user_id": "99"}),
    ):
        result, _ = _verify(FakeResponse(payload))
        assert result.status == "valid", (payload, result)
        assert result.account_info == info


def test_verify_missing_token():
    for data in ({}, {"access_token": "  "}):
        result, client = _verify(FakeResponse({}), data)
        assert result.status == "invalid"
        assert "为空" in result.message
        assert client.calls == []


def test_verify_200_non_expected_json_is_error():
    for response in (
        FakeResponse(_NOT_JSON, 200),
        FakeResponse({}, 200),
        FakeResponse({"message": "ok"}, 200),
        FakeResponse(["not", "a", "user"], 200),
        FakeResponse({"login": "", "id": None}, 200),
    ):
        result, _ = _verify(response)
        assert result.status == "error", (response.text, result)
        assert "无法确认" in result.message


def test_verify_401_invalid_evidence_vs_bare():
    result, _ = _verify(FakeResponse({"error": "invalid_token"}, 401))
    assert result.status == "invalid"
    assert "401" in result.message

    result, _ = _verify(FakeResponse({"message": "401 Unauthorized"}, 401))
    assert result.status == "error", result

    result, _ = _verify(FakeResponse(_NOT_JSON, 401))
    assert result.status == "error", result


def test_verify_403_permission_restricted_and_invalid_evidence():
    result, _ = _verify(FakeResponse({"message": "没有权限执行此操作"}, 403))
    assert result.status == "restricted", result
    assert "403" in result.message

    result, _ = _verify(FakeResponse({"error": "invalid_access_token"}, 403))
    assert result.status == "invalid", result

    result, _ = _verify(FakeResponse({"message": "request rejected"}, 403))
    assert result.status == "error", result

    result, _ = _verify(FakeResponse(_NOT_JSON, 403))
    assert result.status == "error", result


def test_verify_5xx_and_429_are_error():
    result, _ = _verify(FakeResponse({"error": "invalid_token"}, 500))
    assert result.status == "error"
    assert "500" in result.message

    result, _ = _verify(FakeResponse({"message": "slow down"}, 429))
    assert result.status == "error"
    assert "429" in result.message


def test_verify_timeout_and_network_errors_do_not_leak_token():
    result, _ = _verify(httpx.ReadTimeout(f"timeout for {TOKEN}"))
    assert result.status == "error"
    assert "超时" in result.message
    assert TOKEN not in result.message

    result, _ = _verify(httpx.ConnectError(f"boom {TOKEN}"))
    assert result.status == "error"
    assert "网络请求失败" in result.message
    assert TOKEN not in result.message


def test_verify_redacts_token_in_error_snippet():
    body = json.dumps({"message": f"token {TOKEN} rejected"})
    result, _ = _verify(FakeResponse({"message": "x"}, status=400, text=body))
    assert result.status == "error"
    assert TOKEN not in result.message
    assert "rejected" in result.message


def test_actions_declared_only_with_token():
    assert plugin.actions(None) == []
    assert plugin.actions({}) == []
    assert plugin.actions({"access_token": "   "}) == []

    acts = plugin.actions(DATA)
    assert [a["id"] for a in acts] == [
        "account_info", "list_repos", "download_repo", "repo_detail", "list_issues"]
    by_id = {a["id"]: a for a in acts}
    assert by_id["list_repos"]["kind"] == "list"
    assert [f["key"] for f in by_id["list_repos"]["fields"]] == ["page", "per_page"]
    # 行内动作 label 必须唯一且明确（右键菜单不能出现重复文案）
    row_actions = {r["id"]: r for r in by_id["list_repos"]["row_actions"]}
    assert row_actions["repo_detail"]["label"] == "仓库详情"
    assert row_actions["list_issues"]["label"] == "Issue 列表"
    assert row_actions["download_repo"]["label"] == "打包下载"
    labels = [r["label"] for r in by_id["list_repos"]["row_actions"]]
    assert len(labels) == len(set(labels))
    for rid in ("repo_detail", "list_issues", "download_repo"):
        assert row_actions[rid]["params"] == {"owner": "$row.owner", "repo": "$row.name"}
    assert [f["key"] for f in by_id["repo_detail"]["fields"]] == ["owner", "repo"]
    assert by_id["repo_detail"]["fields"][0]["required"] is True
    assert "state" in {f["key"] for f in by_id["list_issues"]["fields"]}
    # download_repo：form 型 + save_to
    assert by_id["download_repo"]["kind"] == "form"
    assert by_id["download_repo"]["save_to"] == {"key": "path", "default_name": "$row.name.zip"}
    assert [f["key"] for f in by_id["download_repo"]["fields"]] == ["owner", "repo", "ref"]


def test_action_account_info_success_and_errors():
    payload = {
        "id": 1938200, "login": "alice", "name": "Alice", "type": "User",
        "email": None, "public_repos": 15, "followers": 2, "following": 3,
        "created_at": "2018-05-16T14:27:34+08:00",
    }
    result, client = _action("account_info", {}, DATA, FakeResponse(payload))
    assert result["ok"] is True, result
    fields = {row["field"]: row["value"] for row in result["rows"]}
    assert fields["用户名"] == "alice"
    assert fields["用户 ID"] == "1938200"
    assert fields["邮箱"] == "—"
    call = client.calls[0]
    assert call["url"] == "https://gitee.com/api/v5/user"
    assert call["params"] == {"access_token": TOKEN}

    result, _ = _action(
        "account_info", {}, DATA,
        FakeResponse({"message": f"bad token {TOKEN}"}, status=401))
    assert result["ok"] is False
    assert "401" in result["error"]
    assert TOKEN not in result["error"]

    result, _ = _action("account_info", {}, DATA, FakeResponse({"message": "ok"}))
    assert result["ok"] is False
    assert "无法确认账号信息" in result["error"]

    result, _ = _action("account_info", {}, DATA, FakeResponse(_NOT_JSON, 200))
    assert result["ok"] is False
    assert "不是预期的 JSON" in result["error"]


def test_action_list_repos_success_pagination_and_errors():
    repos = [
        {
            "name": "repo-a", "private": True, "language": "Python",
            "updated_at": "2026-12-01T00:00:00+08:00",
            "stargazers_count": 3, "forks_count": 1, "default_branch": "main",
            "owner": {"login": "alice"},
        },
        {
            "name": "repo-b", "private": False, "language": None,
            "updated_at": "2026-11-01T00:00:00+08:00",
            "stargazers_count": 0, "forks_count": 0, "default_branch": "master",
            "namespace": {"path": "org-a"},
        },
    ]
    result, client = _action(
        "list_repos", {"page": "2", "per_page": "2"}, DATA, FakeResponse(repos))
    assert result["ok"] is True, result
    assert result["total"] == 2 and result["has_more"] is True
    assert result["rows"][0]["name"] == "repo-a"
    assert result["rows"][0]["owner"] == "alice"
    assert result["rows"][0]["private"] == "私有"
    assert result["rows"][1]["owner"] == "org-a"
    assert result["rows"][1]["private"] == "公开"
    assert result["rows"][1]["language"] == "—"
    call = client.calls[0]
    assert call["url"] == "https://gitee.com/api/v5/user/repos"
    assert call["params"] == {
        "access_token": TOKEN, "page": 2, "per_page": 2, "sort": "updated"}

    result, client = _action(
        "list_repos", {"page": "0", "per_page": "999"}, DATA, FakeResponse([]))
    assert result["ok"] is True and result["total"] == 0
    assert client.calls[0]["params"]["page"] == 1
    assert client.calls[0]["params"]["per_page"] == 100

    result, _ = _action("list_repos", {}, DATA, FakeResponse({"message": "x"}))
    assert result["ok"] is False
    assert "格式异常" in result["error"]

    result, _ = _action(
        "list_repos", {}, DATA,
        FakeResponse({"message": f"denied {TOKEN}"}, status=403))
    assert result["ok"] is False
    assert TOKEN not in result["error"]


def test_action_repo_detail_success_errors_and_path_encoding():
    payload = {
        "full_name": "alice/repo-a", "private": False, "description": "demo",
        "language": "Python", "default_branch": "main",
        "stargazers_count": 3, "forks_count": 1, "watchers_count": 3,
        "open_issues_count": 2, "license": "MIT",
        "created_at": "2026-01-01T00:00:00+08:00",
        "updated_at": "2026-12-01T00:00:00+08:00",
        "pushed_at": "2026-12-02T00:00:00+08:00",
        "html_url": "https://gitee.com/alice/repo-a", "owner": {"login": "alice"},
    }
    result, client = _action(
        "repo_detail", {"owner": "a b", "repo": "r/x"}, DATA, FakeResponse(payload))
    assert result["ok"] is True, result
    fields = {row["field"]: row["value"] for row in result["rows"]}
    assert fields["全名"] == "alice/repo-a"
    assert fields["许可证"] == "MIT"
    assert client.calls[0]["url"] == "https://gitee.com/api/v5/repos/a%20b/r%2Fx"
    assert client.calls[0]["params"] == {"access_token": TOKEN}

    for params in ({}, {"owner": "alice"}, {"repo": "repo-a"}):
        result, _ = _action("repo_detail", params, DATA, FakeResponse(payload))
        assert result["ok"] is False
        assert "缺少 owner 或 repo" in result["error"]

    result, _ = _action(
        "repo_detail", {"owner": "alice", "repo": "missing"}, DATA,
        FakeResponse({"message": f"not found {TOKEN}"}, status=404))
    assert result["ok"] is False
    assert "404" in result["error"]
    assert TOKEN not in result["error"]

    result, _ = _action(
        "repo_detail", {"owner": "alice", "repo": "repo-a"}, DATA,
        FakeResponse(["not", "object"]))
    assert result["ok"] is False
    assert "格式异常" in result["error"]


def test_action_list_issues_success_and_errors():
    issues = [
        {
            "number": 7, "title": "Fix bug", "state": "open",
            "user": {"login": "bob"}, "comments": 2,
            "created_at": "2026-12-01T00:00:00+08:00",
            "updated_at": "2026-12-02T00:00:00+08:00",
        },
        {"id": 99, "title": "Closed", "state": "closed", "user": {"name": "Amy"}},
    ]
    result, client = _action(
        "list_issues",
        {"owner": "alice", "repo": "repo-a", "state": "all", "per_page": "10"},
        DATA, FakeResponse(issues))
    assert result["ok"] is True, result
    assert result["total"] == 2
    assert result["rows"][0]["number"] == 7
    assert result["rows"][0]["user"] == "bob"
    assert result["rows"][1]["number"] == 99
    assert result["rows"][1]["user"] == "Amy"
    call = client.calls[0]
    assert call["url"] == "https://gitee.com/api/v5/repos/alice/repo-a/issues"
    assert call["params"] == {
        "access_token": TOKEN, "state": "all", "page": 1, "per_page": 10}

    result, client = _action(
        "list_issues", {"owner": "alice", "repo": "repo-a", "state": "weird"},
        DATA, FakeResponse([]))
    assert result["ok"] is True
    assert client.calls[0]["params"]["state"] == "open"

    result, _ = _action("list_issues", {"owner": "alice"}, DATA, FakeResponse([]))
    assert result["ok"] is False
    assert "缺少 owner 或 repo" in result["error"]

    result, _ = _action(
        "list_issues", {"owner": "alice", "repo": "repo-a"}, DATA,
        FakeResponse({"message": f"bad {TOKEN}"}, status=401))
    assert result["ok"] is False
    assert TOKEN not in result["error"]


def test_action_errors_missing_token_unknown_and_exception_redaction():
    result, client = _action("account_info", {}, {}, FakeResponse({}))
    assert result["ok"] is False
    assert "缺少私人令牌" in result["error"]
    assert client.calls == []

    result, _ = _action("nope", {}, DATA, FakeResponse({}))
    assert result["ok"] is False
    assert "未知操作" in result["error"]

    result, _ = _action(
        "account_info", {}, DATA, httpx.ConnectError(f"boom {TOKEN}"))
    assert result["ok"] is False
    assert "执行异常" in result["error"]
    assert TOKEN not in result["error"]


def test_action_download_repo_success_ref_and_path():
    import tempfile

    tmp_path = Path(tempfile.mkdtemp(prefix="gitee-dl-"))
    target = tmp_path / "repo.zip"
    result, client = _action(
        "download_repo",
        {"owner": "a b", "repo": "r/x", "ref": "feature/x", "path": str(target)},
        DATA, FakeStreamResponse([b"PK\x03\x04", b"payload"]))
    assert result["ok"] is True, result
    assert "已保存到" in result["output"]
    assert target.read_bytes() == b"PK\x03\x04payload"
    assert not (tmp_path / "repo.zip.part").exists()
    call = client.calls[0]
    # ref 里的 "/" 保留给 Gitee 解析，其余字符转义；access_token 走查询串
    assert call["url"] == "https://gitee.com/api/v5/repos/a%20b/r%2Fx/zip/feature/x"
    assert call["params"] == {"access_token": TOKEN}


def test_action_download_repo_missing_params():
    result, _ = _action("download_repo", {"repo": "r"}, DATA, FakeStreamResponse([b"x"]))
    assert result["ok"] is False
    assert "缺少 owner 或 repo" in result["error"]

    result, _ = _action(
        "download_repo", {"owner": "a", "repo": "r"}, DATA, FakeStreamResponse([b"x"]))
    assert result["ok"] is False
    assert "未指定保存路径" in result["error"]


def test_action_download_repo_http_errors_redact_token():
    import tempfile

    tmp_path = Path(tempfile.mkdtemp(prefix="gitee-dl-err-"))
    target = tmp_path / "missing.zip"
    result, _ = _action(
        "download_repo",
        {"owner": "alice", "repo": "missing", "path": str(target)},
        DATA, FakeStreamResponse([b"x"], status=404))
    assert result["ok"] is False
    assert "404" in result["error"]
    assert TOKEN not in result["error"]
    assert not target.exists()

    result, _ = _action(
        "download_repo",
        {"owner": "alice", "repo": "private", "path": str(target)},
        DATA, FakeStreamResponse([b"x"], status=403))
    assert result["ok"] is False
    assert "403" in result["error"]
    assert TOKEN not in result["error"]


def test_display_summary():
    assert plugin.get_display_summary(DATA) == "Gitee"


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
