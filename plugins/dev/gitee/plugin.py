"""Gitee 私人令牌验证插件（plugins/dev/ 类别下的独立子插件）。

只读校验：``GET https://gitee.com/api/v5/user?access_token=<token>``，200 且回包是
预期的 Gitee 用户 JSON（含非空 ``login`` 或 ``id``）才判 ``valid``，并从 ``login`` /
``id`` / ``name`` 提取账号信息；查询串里的令牌与回显到错误正文的令牌统一脱敏。

判定口径：
- 5xx 一律 ``error``（不据响应体判有效 / 无效）；
- 401/403 仅在正文给出明确凭据无效证据（机器可读错误码 / 明确点名令牌无效的文案）时
  判 ``invalid``；403 的 JSON 证据指明权限 / 范围不足时判 ``restricted``；其余（裸
  401/403、HTML、WAF 页、泛化文案）一律 ``error``，避免把有效令牌误报成失效；
- 429 按限流归 ``error``；超时 / 网络异常由 ``guarded`` 兜底。

只读操作（均需令牌，错误正文统一脱敏，绝不回显令牌）：
- ``account_info`` (list) 当前用户信息（``GET /api/v5/user``）
- ``list_repos`` (list) 我的仓库（``GET /api/v5/user/repos``，支持分页；行内「仓库详情」
  /「Issue 列表」/「打包下载」下钻）
- ``repo_detail`` (list) 仓库详情（``GET /api/v5/repos/{owner}/{repo}``）
- ``list_issues`` (list) 仓库 Issue 列表（``GET /api/v5/repos/{owner}/{repo}/issues``）
- ``download_repo`` (form) 打包下载仓库源码 zip 归档（``GET /api/v5/repos/{owner}/{repo}/zip``，
  路径由前端「另存为」选好后经 params 传入）

仅从框架层 backend.plugin_sdk 复用通用工具。
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote, quote_plus

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    download_to_file,
    guarded,
    json_any,
    make_client,
    mask_secret,
)

NAME = "Gitee"
TOKEN_FIELD = "access_token"
API_BASE = "https://gitee.com/api/v5"
ENDPOINT = "https://gitee.com/api/v5/user"

# 4xx 响应体里明确指向凭据无效的证据（大小写不敏感）：
# 机器可读错误码 + 明确点名令牌无效的固定文案；不收泛化的 unauthorized / forbidden。
_INVALID_MARKERS = (
    "invalid_api_key",
    "invalid api key",
    "invalid_client",
    "invalid_credentials",
    "invalid_token",
    "token_expired",
    "authentication_error",
    "invalid_grant",
    "unauthorized_client",
    "invalid_access_token",
    "invalid access token",
    "access token is invalid",
    "access token invalid",
    "私人令牌无效",
    "无效令牌",
    "令牌无效",
)
# 非 JSON（HTML / 纯文本）只认不可能出现在普通 WAF 页面上的机器可读码。
_MACHINE_MARKERS = (
    "invalid_api_key",
    "invalid_client",
    "invalid_token",
    "invalid_credentials",
    "invalid_grant",
    "unauthorized_client",
    "invalid_access_token",
)
# 403 JSON 正文中指向「已认证但权限不足」的证据。
_PERMISSION_MARKERS = (
    "insufficient_scope",
    "insufficient scope",
    "permission denied",
    "forbidden",
    "access denied",
    "not allowed",
    "no permission",
    "权限不足",
    "无权限",
    "没有权限",
    "范围不足",
)


def _field(data: dict, key: str) -> str:
    value = (data or {}).get(key)
    return "" if value is None else str(value).strip()


def _redact(text: str, secret: str) -> str:
    """把正文里回显的令牌（含 URL 编码形态）替换为脱敏展示。"""
    text = text or ""
    if not secret:
        return text
    masked = mask_secret(secret)
    needles = {secret, quote(secret, safe=""), quote_plus(secret)}
    for needle in needles:
        if needle:
            text = text.replace(needle, masked)
    return text


def _collect_strings(value: Any) -> list[str]:
    """递归收集 JSON 结构中的所有字符串值（dict / list / 顶层字符串）。"""
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            out.extend(_collect_strings(item))
    elif isinstance(value, list):
        for item in value:
            out.extend(_collect_strings(item))
    return out


def _credential_invalid_evidence(payload: Any, snippet: str) -> bool:
    """响应体是否明确指向令牌无效（逐个字符串值独立匹配，不跨字段拼接）。"""
    if isinstance(payload, (dict, list, str)):
        texts = [text.lower() for text in _collect_strings(payload)]
        return any(marker in text for text in texts for marker in _INVALID_MARKERS)
    lowered = (snippet or "").lower()
    return any(marker in lowered for marker in _MACHINE_MARKERS)


def _permission_evidence(payload: Any) -> bool:
    """403 的 JSON 正文是否指明权限 / 范围不足。"""
    if not isinstance(payload, (dict, list, str)):
        return False
    texts = [text.lower() for text in _collect_strings(payload)]
    return any(marker in text for text in texts for marker in _PERMISSION_MARKERS)


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]
    errors: list[str] = []
    if not _field(data, TOKEN_FIELD):
        errors.append("私人令牌不能为空")
    return errors


def _account_info(payload: dict) -> dict | None:
    info: dict[str, Any] = {}
    login = payload.get("login")
    if isinstance(login, str) and login.strip():
        info["username"] = login.strip()
    uid = payload.get("id")
    if isinstance(uid, (int, str)) and not isinstance(uid, bool) and str(uid).strip():
        info["user_id"] = uid if isinstance(uid, int) else str(uid).strip()
    name = payload.get("name")
    if isinstance(name, str) and name.strip():
        info["name"] = name.strip()
    return info or None


def _verify_gitee(token: str) -> VerifyResult:
    with make_client() as client:
        resp = client.get(
            ENDPOINT,
            params={"access_token": token},
            headers={"Accept": "application/json", "User-Agent": "Keyrealm"},
        )
    status = resp.status_code
    raw_payload = json_any(resp)
    snippet = _redact(body_snippet(resp), token)

    if status >= 500:
        return VerifyResult(
            status="error",
            message=f"Gitee 服务端错误 (HTTP {status})，无法判定凭证状态",
        )

    if status == 200:
        payload = raw_payload if isinstance(raw_payload, dict) else None
        if payload is None:
            return VerifyResult(
                status="error",
                message="HTTP 200 但回包不是预期的 JSON（可能是门户页或代理拦截），"
                        "无法确认凭证状态",
            )
        login = payload.get("login")
        uid = payload.get("id")
        has_login = isinstance(login, str) and bool(login.strip())
        has_id = (
            isinstance(uid, (int, str))
            and not isinstance(uid, bool)
            and bool(str(uid).strip())
        )
        if not (has_login or has_id):
            return VerifyResult(
                status="error",
                message="HTTP 200 但回包缺少 login / id（不是预期的 Gitee 用户信息），"
                        "无法确认凭证状态",
            )
        return VerifyResult(
            status="valid",
            message="凭证有效",
            account_info=_account_info(payload),
        )

    if status in (401, 403):
        if _credential_invalid_evidence(raw_payload, snippet):
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
        if status == 403 and _permission_evidence(raw_payload):
            message = "凭据已认证但权限不足 (HTTP 403)"
            if snippet:
                message = f"{message}: {snippet}"
            return VerifyResult(status="restricted", message=message)
        message = f"无法确认凭证状态 (HTTP {status})：响应未给出明确的凭据无效证据"
        if snippet:
            message = f"{message}: {snippet}"
        return VerifyResult(status="error", message=message)

    if status == 429:
        return VerifyResult(
            status="error",
            message="请求被 Gitee 限流 (HTTP 429)，暂时无法确认凭证状态",
        )

    return _unconfirmed(status, snippet)


@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    token = _field(data, TOKEN_FIELD)
    if not token:
        return VerifyResult(status="invalid", message="私人令牌为空")
    return _verify_gitee(token)


def get_display_summary(data) -> str:
    return NAME


# ── 可选操作：账号信息 / 仓库 / Issue（均为只读） ──────────

def _headers() -> dict:
    return {"Accept": "application/json", "User-Agent": "Keyrealm"}


def _text(value: Any) -> str:
    return "—" if value is None or value == "" else str(value)


def _int_param(value: Any, default: int, low: int, high: int | None = None) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if high is not None:
        number = min(number, high)
    return max(number, low)


def _repo_path(owner: str, repo: str) -> str:
    return f"{API_BASE}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"


def _action_error(resp: Any, token: str, what: str) -> str:
    status = resp.status_code
    snippet = _redact(body_snippet(resp), token)
    if status == 401:
        message = "鉴权失败或凭证无效 (HTTP 401)"
    elif status == 403:
        message = "请求被拒绝 (HTTP 403)，可能权限不足或触发限流"
    elif status == 404:
        message = f"未找到资源 (HTTP 404)：{what}"
    elif status == 429:
        message = "请求被限流 (HTTP 429)，请稍后重试"
    elif status >= 500:
        message = f"Gitee 服务端错误 (HTTP {status})"
    else:
        message = f"{what}失败 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return message


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含私人令牌时才提供）。"""
    if not _field(data, TOKEN_FIELD):
        return []
    return [
        {
            "id": "account_info",
            "name": "账号信息",
            "kind": "list",
            "group": "账户",
            "order": 10,
            "submit": "刷新",
            "description": "查看当前私人令牌对应的 Gitee 账号信息（只读）",
            "columns": [
                {"key": "field", "label": "字段", "width": 140},
                {"key": "value", "label": "值"},
            ],
            "empty_text": "未获取到账号信息",
        },
        {
            "id": "list_repos",
            "name": "我的仓库",
            "kind": "list",
            "group": "仓库",
            "order": 20,
            "submit": "刷新",
            "description": "当前令牌可见的仓库（按更新时间倒序，支持分页）",
            "fields": [
                {"key": "page", "label": "页码", "type": "number", "default": "1",
                 "hint": "从 1 开始"},
                {"key": "per_page", "label": "每页条数", "type": "number", "default": "20",
                 "hint": "1-100"},
            ],
            "columns": [
                {"key": "name", "label": "名称", "mono": True},
                {"key": "owner", "label": "属主", "width": 140},
                {"key": "private", "label": "可见性", "width": 90, "type": "tag",
                 "tag_types": {"私有": "warning", "公开": "success"}},
                {"key": "language", "label": "语言", "width": 110},
                {"key": "updated_at", "label": "更新时间", "width": 170},
                {"key": "stargazers", "label": "Star", "width": 80, "type": "number"},
                {"key": "forks", "label": "Fork", "width": 80, "type": "number"},
                {"key": "default_branch", "label": "默认分支", "width": 130, "mono": True},
            ],
            "row_actions": [
                {"id": "download_repo", "label": "打包下载",
                 "params": {"owner": "$row.owner", "repo": "$row.name"}},
                {"id": "repo_detail", "label": "仓库详情",
                 "params": {"owner": "$row.owner", "repo": "$row.name"}},
                {"id": "list_issues", "label": "Issue 列表",
                 "params": {"owner": "$row.owner", "repo": "$row.name"}},
            ],
            "empty_text": "该令牌下没有可见的仓库",
        },
        {
            "id": "download_repo",
            "name": "打包下载",
            "kind": "form",
            "group": "仓库",
            "order": 35,
            "description": "下载仓库源码 zip 归档（默认分支或指定分支 / 标签 / Commit）",
            "fields": [
                {"key": "owner", "label": "属主", "type": "text", "required": True,
                 "placeholder": "用户名或组织名"},
                {"key": "repo", "label": "仓库名", "type": "text", "required": True},
                {"key": "ref", "label": "分支/标签/Commit", "type": "text",
                 "placeholder": "留空 = 默认分支"},
            ],
            "submit": "下载",
            "save_to": {"key": "path", "default_name": "$row.name.zip"},
        },
        {
            "id": "repo_detail",
            "name": "仓库详情",
            "kind": "list",
            "group": "仓库",
            "order": 30,
            "submit": "查询",
            "description": "单个仓库的详情（可从「我的仓库」行内下钻）",
            "fields": [
                {"key": "owner", "label": "属主", "type": "text", "required": True,
                 "placeholder": "用户名或组织名"},
                {"key": "repo", "label": "仓库名", "type": "text", "required": True},
            ],
            "columns": [
                {"key": "field", "label": "字段", "width": 160},
                {"key": "value", "label": "值"},
            ],
            "empty_text": "未获取到仓库信息",
        },
        {
            "id": "list_issues",
            "name": "Issue 列表",
            "kind": "list",
            "group": "仓库",
            "order": 40,
            "submit": "查询",
            "description": "指定仓库的 Issue 列表（只读）",
            "fields": [
                {"key": "owner", "label": "属主", "type": "text", "required": True,
                 "placeholder": "用户名或组织名"},
                {"key": "repo", "label": "仓库名", "type": "text", "required": True},
                {"key": "state", "label": "状态", "type": "select", "default": "open",
                 "options": [
                     {"value": "open", "label": "开启"},
                     {"value": "progressing", "label": "处理中"},
                     {"value": "closed", "label": "已关闭"},
                     {"value": "rejected", "label": "已拒绝"},
                     {"value": "all", "label": "全部"},
                 ]},
                {"key": "page", "label": "页码", "type": "number", "default": "1"},
                {"key": "per_page", "label": "每页条数", "type": "number", "default": "20",
                 "hint": "1-100"},
            ],
            "columns": [
                {"key": "number", "label": "编号", "width": 90, "mono": True},
                {"key": "title", "label": "标题"},
                {"key": "state", "label": "状态", "width": 100, "type": "tag",
                 "tag_types": {"open": "success", "progressing": "warning",
                               "closed": "info", "rejected": "danger"}},
                {"key": "user", "label": "创建者", "width": 140},
                {"key": "comments", "label": "评论", "width": 80, "type": "number"},
                {"key": "created_at", "label": "创建时间", "width": 170},
                {"key": "updated_at", "label": "更新时间", "width": 170},
            ],
            "empty_text": "没有匹配的 Issue（或该仓库未开启 Issue）",
        },
    ]


def _account_rows(payload: dict) -> list[dict]:
    return [
        {"field": "用户名", "value": _text(payload.get("login"))},
        {"field": "昵称", "value": _text(payload.get("name"))},
        {"field": "用户 ID", "value": _text(payload.get("id"))},
        {"field": "类型", "value": _text(payload.get("type"))},
        {"field": "邮箱", "value": _text(payload.get("email"))},
        {"field": "公开仓库数", "value": _text(payload.get("public_repos"))},
        {"field": "关注者", "value": _text(payload.get("followers"))},
        {"field": "关注", "value": _text(payload.get("following"))},
        {"field": "创建时间", "value": _text(payload.get("created_at"))},
    ]


def _repo_rows(repos: list) -> list[dict]:
    rows: list[dict] = []
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        owner = repo.get("owner")
        namespace = repo.get("namespace")
        owner_login = None
        if isinstance(owner, dict):
            owner_login = owner.get("login")
        if not owner_login and isinstance(namespace, dict):
            owner_login = namespace.get("path")
        stars = repo.get("stargazers_count")
        forks = repo.get("forks_count")
        rows.append({
            "name": repo.get("name") or repo.get("path") or "—",
            "owner": owner_login or "—",
            "private": "私有" if repo.get("private") else "公开",
            "language": repo.get("language") or "—",
            "updated_at": repo.get("updated_at") or "—",
            "stargazers": stars if isinstance(stars, int) else "—",
            "forks": forks if isinstance(forks, int) else "—",
            "default_branch": repo.get("default_branch") or "—",
        })
    return rows


def _repo_detail_rows(payload: dict) -> list[dict]:
    owner = payload.get("owner")
    owner_login = owner.get("login") if isinstance(owner, dict) else None
    license_info = payload.get("license")
    license_name = license_info
    if isinstance(license_info, dict):
        license_name = license_info.get("name") or license_info.get("spdx_id")
    return [
        {"field": "全名", "value": _text(payload.get("full_name"))},
        {"field": "属主", "value": _text(owner_login)},
        {"field": "可见性", "value": "私有" if payload.get("private") else "公开"},
        {"field": "描述", "value": _text(payload.get("description"))},
        {"field": "语言", "value": _text(payload.get("language"))},
        {"field": "默认分支", "value": _text(payload.get("default_branch"))},
        {"field": "Star / Fork / Watch",
         "value": f"{_text(payload.get('stargazers_count'))} / "
                  f"{_text(payload.get('forks_count'))} / "
                  f"{_text(payload.get('watchers_count'))}"},
        {"field": "开放 Issue", "value": _text(payload.get("open_issues_count"))},
        {"field": "许可证", "value": _text(license_name)},
        {"field": "创建时间", "value": _text(payload.get("created_at"))},
        {"field": "更新时间", "value": _text(payload.get("updated_at"))},
        {"field": "推送时间", "value": _text(payload.get("pushed_at"))},
        {"field": "仓库地址", "value": _text(payload.get("html_url"))},
    ]


def _issue_rows(issues: list) -> list[dict]:
    rows: list[dict] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        user = issue.get("user")
        user_login = None
        if isinstance(user, dict):
            user_login = user.get("login") or user.get("name")
        number = issue.get("number")
        if number is None:
            number = issue.get("id")
        comments = issue.get("comments")
        rows.append({
            "number": number if number is not None else "—",
            "title": issue.get("title") or "—",
            "state": issue.get("state") or "—",
            "user": user_login or "—",
            "comments": comments if isinstance(comments, int) else "—",
            "created_at": issue.get("created_at") or "—",
            "updated_at": issue.get("updated_at") or "—",
        })
    return rows


def _run_list(action_id: str, params: dict, token: str) -> dict:
    if action_id == "account_info":
        with make_client() as client:
            resp = client.get(ENDPOINT, params={"access_token": token}, headers=_headers())
        if resp.status_code != 200:
            return {"ok": False, "error": _action_error(resp, token, "查询账号信息")}
        payload = json_any(resp)
        if not isinstance(payload, dict):
            return {"ok": False, "error": (
                "HTTP 200 但回包不是预期的 JSON（可能是门户页或代理拦截），"
                "无法确认账号信息")}
        login = payload.get("login")
        uid = payload.get("id")
        has_login = isinstance(login, str) and bool(login.strip())
        has_id = isinstance(uid, (int, str)) and not isinstance(uid, bool) and bool(str(uid).strip())
        if not (has_login or has_id):
            return {"ok": False, "error": (
                "HTTP 200 但回包缺少 login / id（不是预期的 Gitee 用户信息），"
                "无法确认账号信息")}
        rows = _account_rows(payload)
        return {"ok": True, "rows": rows, "total": len(rows)}

    if action_id == "list_repos":
        page = _int_param(params.get("page"), 1, 1)
        per_page = _int_param(params.get("per_page"), 20, 1, 100)
        with make_client() as client:
            resp = client.get(
                f"{ENDPOINT}/repos",
                params={"access_token": token, "page": page, "per_page": per_page,
                        "sort": "updated"},
                headers=_headers(),
            )
        if not (200 <= resp.status_code < 300):
            return {"ok": False, "error": _action_error(resp, token, "查询仓库列表")}
        repos = json_any(resp)
        if not isinstance(repos, list):
            return {"ok": False, "error": (
                f"仓库列表响应格式异常（HTTP {resp.status_code}）："
                "不是预期的 JSON 数组（可能是错误对象、门户页或代理拦截）")}
        rows = _repo_rows(repos)
        return {
            "ok": True,
            "rows": rows,
            "total": len(rows),
            "has_more": len(rows) >= per_page,
            "empty_text": "该令牌下没有可见的仓库",
        }

    if action_id == "repo_detail":
        owner = (params.get("owner") or "").strip()
        repo = (params.get("repo") or "").strip()
        if not owner or not repo:
            return {"ok": False, "error": "缺少 owner 或 repo"}
        with make_client() as client:
            resp = client.get(_repo_path(owner, repo),
                              params={"access_token": token}, headers=_headers())
        if resp.status_code != 200:
            return {"ok": False, "error": _action_error(resp, token, f"{owner}/{repo}")}
        payload = json_any(resp)
        if not isinstance(payload, dict):
            return {"ok": False, "error": "仓库详情响应格式异常（不是预期的 JSON 对象）"}
        rows = _repo_detail_rows(payload)
        return {"ok": True, "rows": rows, "total": len(rows)}

    if action_id == "list_issues":
        owner = (params.get("owner") or "").strip()
        repo = (params.get("repo") or "").strip()
        if not owner or not repo:
            return {"ok": False, "error": "缺少 owner 或 repo"}
        state = (params.get("state") or "open").strip()
        if state not in ("open", "progressing", "closed", "rejected", "all"):
            state = "open"
        page = _int_param(params.get("page"), 1, 1)
        per_page = _int_param(params.get("per_page"), 20, 1, 100)
        with make_client() as client:
            resp = client.get(
                f"{_repo_path(owner, repo)}/issues",
                params={"access_token": token, "state": state, "page": page,
                        "per_page": per_page},
                headers=_headers(),
            )
        if not (200 <= resp.status_code < 300):
            return {"ok": False, "error": _action_error(resp, token, f"{owner}/{repo} Issue 列表")}
        issues = json_any(resp)
        if not isinstance(issues, list):
            return {"ok": False, "error": (
                f"Issue 列表响应格式异常（HTTP {resp.status_code}）："
                "不是预期的 JSON 数组（可能是错误对象、门户页或代理拦截）")}
        rows = _issue_rows(issues)
        return {
            "ok": True,
            "rows": rows,
            "total": len(rows),
            "has_more": len(rows) >= per_page,
            "empty_text": "没有匹配的 Issue（或该仓库未开启 Issue）",
        }

    return {"ok": False, "error": "未知操作"}


def _run_download(params: dict, token: str) -> dict:
    owner = (params.get("owner") or "").strip()
    repo = (params.get("repo") or "").strip()
    ref = (params.get("ref") or "").strip()
    path = (params.get("path") or "").strip()
    if not owner or not repo:
        return {"ok": False, "error": "缺少 owner 或 repo"}
    if not path:
        return {"ok": False, "error": "未指定保存路径"}

    # ref 里可能含 "/"（如 feature/x），保留斜杠交给 Gitee 解析；其余字符转义
    url = f"{_repo_path(owner, repo)}/zip"
    params_qs = {"access_token": token}
    if ref:
        url += f"/{quote(ref, safe='/')}"

    with make_client() as client:
        with client.stream("GET", url, params=params_qs, headers=_headers()) as resp:
            if resp.status_code != 200:
                return {"ok": False,
                        "error": _action_error(resp, token, f"{owner}/{repo} 打包下载")}
            ok, message = download_to_file(resp, path)
    if not ok:
        return {"ok": False, "error": message}
    return {"ok": True, "output": f"已保存到 {message}"}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作：账号信息 / 仓库列表 / 仓库详情 / Issue 列表 / 打包下载（绝不回显令牌）。"""
    data = data or {}
    params = params or {}
    token = _field(data, TOKEN_FIELD)
    if not token:
        return {"ok": False, "error": "缺少私人令牌"}
    params = {k: v for k, v in params.items()
              if k in ("owner", "repo", "state", "page", "per_page", "ref", "path")}
    try:
        if action_id == "download_repo":
            return _run_download(params, token)
        return _run_list(action_id, params, token)
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}
