"""HuggingFace 访问令牌验证插件（plugins/dev/ 类别下的独立子插件）。

只读操作复用 Hub 官方接口：``/api/whoami-v2`` 取账号名后，按 ``author`` 过滤
``/api/models``、``/api/datasets``、``/api/spaces``；模型搜索走 ``/api/models?search=``。
列表接口均为 ``limit=50``。

参考文档：https://huggingface.co/docs/hub/api
参考文档：https://huggingface.co/docs/huggingface_hub/package_reference/hf_api
"""
from __future__ import annotations

from typing import Any

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, make_client, safe_json

NAME = "HuggingFace"
TOKEN_KEY = "token"
HUB = "https://huggingface.co"
ENDPOINT = f"{HUB}/api/whoami-v2"
MODELS_ENDPOINT = f"{HUB}/api/models"
DATASETS_ENDPOINT = f"{HUB}/api/datasets"
SPACES_ENDPOINT = f"{HUB}/api/spaces"
LIST_LIMIT = 50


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


def validate(data) -> list[str]:
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]

    errors: list[str] = []
    token = (data.get(TOKEN_KEY) or "").strip()
    if not token:
        errors.append("Token 不能为空")
    return errors


def _verify_huggingface(token: str) -> VerifyResult:
    """HuggingFace 令牌验证：GET /api/whoami-v2。"""
    with make_client() as client:
        resp = client.get(ENDPOINT, headers={"Authorization": f"Bearer {token}"})
    status = resp.status_code
    payload = safe_json(resp)

    if status == 200:
        if not isinstance(payload, dict):
            # 200 但非 JSON（门户 / 边缘拦截页）：无法确认是 Hub 的 whoami 响应
            return VerifyResult(
                status="error", message="响应不是合法 JSON，无法确认凭证状态")
        info: dict[str, Any] = {}
        for key in ("name", "type"):
            value = payload.get(key)
            if value:
                info[key] = value
        if not info.get("name"):
            return VerifyResult(
                status="error", message="响应中没有 name，无法确认凭证状态")
        return VerifyResult(status="valid", message="凭证有效", account_info=info)

    if status == 401:
        return VerifyResult(status="invalid", message="凭证无效 (HTTP 401)")

    return _unconfirmed(status, body_snippet(resp))


@guarded
def verify(data) -> VerifyResult:
    data = data or {}
    token = (data.get(TOKEN_KEY) or "").strip()
    if not token:
        return VerifyResult(status="invalid", message="Token 为空")
    return _verify_huggingface(token)


# ── 可选操作：账号信息 / 我的模型 / 我的数据集 / 我的 Spaces / 模型搜索 ──

_MODEL_COLUMNS = [
    {"key": "id", "label": "模型", "mono": True},
    {"key": "pipeline_tag", "label": "任务"},
    {"key": "downloads", "label": "下载量", "type": "number"},
    {"key": "likes", "label": "点赞", "type": "number"},
    {"key": "private", "label": "可见性"},
    {"key": "lastModified", "label": "更新时间"},
]
_DATASET_COLUMNS = [
    {"key": "id", "label": "数据集", "mono": True},
    {"key": "downloads", "label": "下载量", "type": "number"},
    {"key": "likes", "label": "点赞", "type": "number"},
    {"key": "private", "label": "可见性"},
    {"key": "lastModified", "label": "更新时间"},
]
_SPACE_COLUMNS = [
    {"key": "id", "label": "Space", "mono": True},
    {"key": "sdk", "label": "SDK"},
    {"key": "likes", "label": "点赞", "type": "number"},
    {"key": "private", "label": "可见性"},
    {"key": "lastModified", "label": "更新时间"},
]


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 token 时才提供）。"""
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
            "id": "my_models",
            "name": "我的模型",
            "kind": "list",
            "group": "查看",
            "order": 20,
            "submit": "刷新",
            "columns": _MODEL_COLUMNS,
            "empty_text": "该账号还没有模型",
        },
        {
            "id": "my_datasets",
            "name": "我的数据集",
            "kind": "list",
            "group": "查看",
            "order": 30,
            "submit": "刷新",
            "columns": _DATASET_COLUMNS,
            "empty_text": "该账号还没有数据集",
        },
        {
            "id": "my_spaces",
            "name": "我的 Spaces",
            "kind": "list",
            "group": "查看",
            "order": 40,
            "submit": "刷新",
            "columns": _SPACE_COLUMNS,
            "empty_text": "该账号还没有 Spaces",
        },
        {
            "id": "search_models",
            "name": "模型搜索",
            "kind": "list",
            "group": "查看",
            "order": 50,
            "submit": "搜索",
            "fields": [
                {"key": "q", "label": "关键词", "type": "text", "required": True,
                 "placeholder": "如 bert、llama"},
            ],
            "columns": _MODEL_COLUMNS,
            "empty_text": "没有匹配的模型",
        },
    ]


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _http_error(resp, what: str) -> dict:
    status = resp.status_code
    if status == 401:
        return {"ok": False, "error": f"{what}：凭证无效 (HTTP 401)"}
    if status == 403:
        return {"ok": False, "error": f"{what}：访问被拒绝 (HTTP 403)，令牌可能缺少权限"}
    detail = body_snippet(resp)
    message = f"{what}失败 (HTTP {status})"
    if detail:
        message = f"{message}: {detail}"
    return {"ok": False, "error": message}


def _whoami(client, token: str) -> tuple[int, dict]:
    resp = client.get(ENDPOINT, headers=_headers(token))
    if resp.status_code != 200:
        return resp.status_code, {}
    payload = safe_json(resp) or {}
    return 200, payload


def _repo_rows(items, kind: str) -> list[dict]:
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        base = {
            "id": item.get("id") or item.get("modelId") or "-",
            "likes": item.get("likes", 0),
            "private": "私有" if item.get("private") else "公开",
            "lastModified": item.get("lastModified") or "-",
        }
        if kind == "models":
            base["pipeline_tag"] = item.get("pipeline_tag") or "-"
            base["downloads"] = item.get("downloads", 0)
        elif kind == "datasets":
            base["downloads"] = item.get("downloads", 0)
        else:
            base["sdk"] = item.get("sdk") or "-"
        rows.append(base)
    return rows


def _list_repos(token: str, endpoint: str, kind: str) -> dict:
    label = {"models": "模型", "datasets": "数据集", "spaces": "Spaces"}.get(kind, kind)
    with make_client() as client:
        status, profile = _whoami(client, token)
        if status != 200:
            message = "凭证无效 (HTTP 401)" if status == 401 else f"获取账号信息失败 (HTTP {status})"
            return {"ok": False, "error": message}
        username = (profile.get("name") or "").strip()
        if not username:
            return {"ok": False, "error": "账号信息中没有用户名，无法按作者过滤"}
        resp = client.get(
            endpoint, headers=_headers(token),
            params={"author": username, "limit": LIST_LIMIT})
    if resp.status_code != 200:
        return _http_error(resp, f"读取{label}")
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 - 上游返回非 JSON
        return {"ok": False, "error": "响应不是合法 JSON"}
    if not isinstance(payload, list):
        return {"ok": False, "error": "响应格式异常：预期列表"}
    rows = _repo_rows(payload, kind)
    return {"ok": True, "rows": rows, "total": len(rows)}


def _search_models(token: str, query: str) -> dict:
    query = (query or "").strip()
    if not query:
        return {"ok": False, "error": "关键词不能为空"}
    with make_client() as client:
        resp = client.get(
            MODELS_ENDPOINT, headers=_headers(token),
            params={"search": query, "limit": LIST_LIMIT})
    if resp.status_code != 200:
        return _http_error(resp, "搜索模型")
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 - 上游返回非 JSON
        return {"ok": False, "error": "响应不是合法 JSON"}
    if not isinstance(payload, list):
        return {"ok": False, "error": "响应格式异常：预期列表"}
    rows = _repo_rows(payload, "models")
    return {"ok": True, "rows": rows, "total": len(rows)}


def _account_info(token: str) -> dict:
    with make_client() as client:
        resp = client.get(ENDPOINT, headers=_headers(token))
    if resp.status_code == 401:
        return {"ok": False, "error": "凭证无效 (HTTP 401)"}
    if resp.status_code != 200:
        return {"ok": False, "error": f"请求失败 (HTTP {resp.status_code})"}
    payload = safe_json(resp)
    if not isinstance(payload, dict) or not payload:
        # 与 verify 口径一致：200 但非 JSON / 空对象都不是可信的 Hub 响应
        return {"ok": False, "error": "响应不是合法 JSON 或为空对象，无法确认账号信息"}
    if not str(payload.get("name") or "").strip():
        # 与 verify 口径一致：缺少 name 说明不是可信的 whoami 响应
        return {"ok": False, "error": "响应中没有 name，无法确认账号信息"}
    lines = [
        f"名称：{payload.get('name') or '-'}",
        f"类型：{payload.get('type') or '-'}",
    ]
    plan = payload.get("plan")
    if plan:
        lines.append(f"计划：{plan}")
    return {"ok": True, "output": "\n".join(lines)}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作；绝不回显 token。"""
    data = data or {}
    params = params or {}
    token = (data.get(TOKEN_KEY) or "").strip()
    if not token:
        return {"ok": False, "error": "缺少 Token"}
    try:
        if action_id == "account_info":
            return _account_info(token)
        if action_id == "my_models":
            return _list_repos(token, MODELS_ENDPOINT, "models")
        if action_id == "my_datasets":
            return _list_repos(token, DATASETS_ENDPOINT, "datasets")
        if action_id == "my_spaces":
            return _list_repos(token, SPACES_ENDPOINT, "spaces")
        if action_id == "search_models":
            return _search_models(token, params.get("q") or "")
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
