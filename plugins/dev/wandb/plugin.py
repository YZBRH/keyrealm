"""Weights & Biases API Key 验证插件（plugins/dev/ 类别下的独立子插件）。

只读操作走 W&B 公共 GraphQL 端点 ``POST https://api.wandb.ai/graphql``：
``viewer { username teams { edges { node { name projects(first: 50) ... } } } }``
取当前账号可见的团队与项目；只做项目列表，不碰任何写操作。

参考文档：https://docs.wandb.ai/models/ref/python/public-api/api
"""
from __future__ import annotations

from typing import Any

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, json_any, make_client, safe_json

NAME = "Weights & Biases"
TOKEN_KEY = "api_key"
ENDPOINT = "https://api.wandb.ai/graphql"


def _mask(secret: str) -> str:
    """脱敏展示：保留前 4 位，其余以 * 代替。"""
    secret = secret or ""
    if len(secret) <= 4:
        return "*" * len(secret)
    return secret[:4] + "*" * 6


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


# 明确表达「已认证但被拒绝」的 GraphQL 错误特征。403 只有命中这些才判 restricted；
# HTML / 边缘拦截页（非 JSON）无法确认认证状态，必须判 error。
_AUTH_ERROR_MARKERS = (
    "unauthorized", "unauthenticated", "not authenticated", "authentication failed",
    "authentication required", "invalid api key", "invalid api_key", "invalid_api_key",
    "invalid token", "invalid_token", "invalid key", "invalid authentication",
    "permission denied", "forbidden", "access denied", "not authorized",
    "must be logged in", "please log in",
)


def _graphql_error_details(payload) -> str:
    """拼出 GraphQL 错误文本（message + extensions.code），用于判定与展示。"""
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    errors = payload.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if not isinstance(item, dict):
                continue
            if item.get("message"):
                parts.append(str(item["message"]))
            extensions = item.get("extensions")
            if isinstance(extensions, dict) and extensions.get("code"):
                parts.append(str(extensions["code"]))
    if payload.get("message"):
        parts.append(str(payload["message"]))
    return " ".join(" ".join(parts).split())[:300]


def _collect_strings(value) -> list[str]:
    """递归收集已解析 JSON 结构中的所有字符串值（对象 / 数组 / 顶层字符串）。"""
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


def _explicit_auth_error(payload) -> bool:
    """响应体是否明确指向鉴权 / 权限失败（而非网关、HTML 拦截页）。

    已解析 JSON（对象 / 数组 / 顶层字符串）逐字符串值独立匹配，不跨字段拼接。
    """
    if not isinstance(payload, (dict, list, str)):
        return False
    texts = [text.lower() for text in _collect_strings(payload)]
    return any(
        bool(text) and any(marker in text for marker in _AUTH_ERROR_MARKERS)
        for text in texts
    )


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]

    errors: list[str] = []
    api_key = (data.get(TOKEN_KEY) or "").strip()
    if not api_key:
        errors.append("API Key 不能为空")
    return errors


def _verify_wandb(api_key: str) -> VerifyResult:
    """Weights & Biases API Key 验证：POST /graphql 查询 viewer。"""
    with make_client() as client:
        resp = client.post(
            ENDPOINT,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={"query": "query { viewer { username email } }"},
        )
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None

    if status == 401:
        return VerifyResult(status="invalid", message="凭证无效 (HTTP 401)")
    if status == 403:
        # 403 也可能来自边缘节点 / IP 策略（实测会返回 HTML）。只有响应体明确是
        # JSON 鉴权 / 权限错误时才 restricted；否则无法确认认证状态，判 error。
        if _explicit_auth_error(raw_payload):
            detail = _graphql_error_details(payload)
            if not detail:
                strings = _collect_strings(raw_payload)
                detail = " ".join(s.strip() for s in strings if s.strip())[:300]
            return VerifyResult(
                status="restricted",
                message=f"访问被拒绝 (HTTP 403)：{detail}",
            )
        return VerifyResult(
            status="error",
            message="访问被拒绝 (HTTP 403)，响应不是可识别的 JSON 鉴权错误"
                    "（可能是边缘拦截 / 网络策略），无法确认凭证状态",
        )

    if status == 200:
        if payload is None:
            return VerifyResult(
                status="error", message="响应不是合法 JSON，无法确认凭证状态")
        viewer = None
        if isinstance(payload, dict):
            data_node = payload.get("data")
            if isinstance(data_node, dict):
                viewer = data_node.get("viewer")
        if isinstance(viewer, dict) and viewer:
            info: dict[str, Any] = {}
            for key in ("username", "email"):
                value = viewer.get(key)
                if value:
                    info[key] = value
            return VerifyResult(status="valid", message="凭证有效", account_info=info or None)
        # HTTP 200 但无 viewer：GraphQL 以 errors 表达认证失败
        detail = _graphql_error_details(payload)
        if _explicit_auth_error(raw_payload):
            return VerifyResult(
                status="invalid",
                message=f"凭证无效：{detail}" if detail else "凭证无效（响应中没有 viewer）",
            )
        return VerifyResult(
            status="error",
            message="响应中没有 viewer，无法确认凭证状态" + (f"：{detail}" if detail else ""),
        )

    return _unconfirmed(status, body_snippet(resp))


@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    api_key = (data.get(TOKEN_KEY) or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")
    return _verify_wandb(api_key)


# ── 可选操作：账号信息 / 项目列表 ───────────────────────

_VIEWER_QUERY = "query { viewer { username email } }"
_PROJECTS_QUERY = (
    "query { viewer { username teams { edges { node { name "
    "projects(first: 50) { edges { node { name description } } } } } } } }"
)


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 api_key 时才提供）。"""
    data = data or {}
    if not (data.get(TOKEN_KEY) or "").strip():
        return []
    return [
        {
            "id": "account_info",
            "name": "查看账号信息",
            "kind": "form",
            "group": "查看",
            "order": 10,
            "submit": "查询",
            "fields": [],
        },
        {
            "id": "list_projects",
            "name": "项目列表",
            "kind": "list",
            "group": "查看",
            "order": 20,
            "submit": "刷新",
            "columns": [
                {"key": "entity", "label": "团队", "mono": True},
                {"key": "project", "label": "项目", "mono": True},
                {"key": "description", "label": "描述"},
            ],
            "empty_text": "该账号还没有可见的项目",
        },
    ]


def _headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def _graphql_error(payload: dict) -> str:
    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict) and first.get("message"):
            return " ".join(str(first["message"]).split())[:300]
    return ""


def _run_account_info(api_key: str) -> dict:
    with make_client() as client:
        resp = client.post(ENDPOINT, headers=_headers(api_key), json={"query": _VIEWER_QUERY})
    if resp.status_code == 401:
        return {"ok": False, "error": "凭证无效 (HTTP 401)"}
    if resp.status_code == 403:
        return {"ok": False, "error": "访问被拒绝 (HTTP 403)，可能是权限或网络策略限制"}
    if resp.status_code != 200:
        return {"ok": False, "error": f"请求失败 (HTTP {resp.status_code})"}
    payload = safe_json(resp)
    if payload is None:
        return {"ok": False, "error": "响应不是合法 JSON，无法确认结果"}
    viewer = None
    node = payload.get("data")
    if isinstance(node, dict):
        viewer = node.get("viewer")
    if not isinstance(viewer, dict) or not viewer:
        detail = _graphql_error(payload)
        return {"ok": False, "error": detail or "凭证无效或无 viewer 数据"}
    lines = [
        f"用户名：{viewer.get('username') or '-'}",
        f"邮箱：{viewer.get('email') or '-'}",
    ]
    return {"ok": True, "output": "\n".join(lines)}


def _run_list_projects(api_key: str) -> dict:
    with make_client() as client:
        resp = client.post(ENDPOINT, headers=_headers(api_key), json={"query": _PROJECTS_QUERY})
    if resp.status_code == 401:
        return {"ok": False, "error": "凭证无效 (HTTP 401)"}
    if resp.status_code == 403:
        return {"ok": False, "error": "访问被拒绝 (HTTP 403)，可能是权限或网络策略限制"}
    if resp.status_code != 200:
        return {"ok": False, "error": f"请求失败 (HTTP {resp.status_code})"}
    payload = safe_json(resp)
    if payload is None:
        return {"ok": False, "error": "响应不是合法 JSON，无法确认结果"}
    node = payload.get("data")
    viewer = node.get("viewer") if isinstance(node, dict) else None
    if not isinstance(viewer, dict) or not viewer:
        detail = _graphql_error(payload)
        return {"ok": False, "error": detail or "凭证无效或无 viewer 数据"}
    teams = viewer.get("teams")
    edges = teams.get("edges") if isinstance(teams, dict) else None
    if not isinstance(edges, list):
        return {"ok": False, "error": "响应格式异常：缺少 teams.edges 列表"}
    rows = []
    for edge in edges:
        team = edge.get("node") if isinstance(edge, dict) else None
        if not isinstance(team, dict):
            continue
        entity = team.get("name") or "-"
        projects = team.get("projects")
        project_edges = projects.get("edges") if isinstance(projects, dict) else None
        if not isinstance(project_edges, list):
            continue
        for project_edge in project_edges:
            project = project_edge.get("node") if isinstance(project_edge, dict) else None
            if not isinstance(project, dict):
                continue
            rows.append({
                "entity": entity,
                "project": project.get("name") or "-",
                "description": project.get("description") or "-",
            })
    return {"ok": True, "rows": rows, "total": len(rows)}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作；绝不回显 api_key。"""
    data = data or {}
    params = params or {}
    api_key = (data.get(TOKEN_KEY) or "").strip()
    if not api_key:
        return {"ok": False, "error": "缺少 API Key"}
    try:
        if action_id == "account_info":
            return _run_account_info(api_key)
        if action_id == "list_projects":
            return _run_list_projects(api_key)
        return {"ok": False, "error": "未知操作"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def get_display_summary(data) -> str:
    """凭据列表中的简短展示文本。"""
    data = data or {}
    secret = (data.get(TOKEN_KEY) or "").strip()
    if not secret:
        return NAME
    return f"{NAME} | {_mask(secret)}"
