"""Langfuse Public API 凭据验证插件（plugins/api/langfuse/，自包含实现）。

鉴权：HTTP Basic，用户名是 Public Key（``pk-lf-...``）、密码是 Secret Key（``sk-lf-...``）；
所有端点都在 ``{实例地址}/api/public`` 下，Cloud 与自建实例路径一致。

- 验证：``GET /api/public/projects``（项目级凭据返回其所属项目）；HTTP 200 必须是
  Langfuse Public API 的 JSON 对象且 ``data`` 为列表，否则按 error 处理，避免 SPA
  catch-all 之类返回 200 HTML 造成假绿。403 先要求可解析的非空 JSON 错误体：
  是则判 restricted（已认证但无权访问该项目），空体 / HTML / 非 JSON 判 error
  （可能被 WAF/门户拦截）；操作层同口径。
- 操作：项目列表（``/api/public/projects``）、最近观测数据（``/api/public/v2/observations``）、
  scores 列表（``/api/public/v3/scores``）——全部只读。
- Langfuse Cloud 已移除旧的 traces / scores 读取端点（访问会返回 HTTP 410），插件改用
  现行端点；v2 observations / v3 scores 是 Cloud 上的较新端点，自建实例若返回 404，
  提示会指向对应的 v1 端点（/api/public/observations、/api/public/scores）。

参考文档：https://langfuse.com/docs/api-and-data-platform/features/public-api
参考文档：https://api.reference.langfuse.com/
"""

import base64

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    guarded,
    make_client,
    safe_json,
)

NAME = "Langfuse"
DEFAULT_HOST = "https://cloud.langfuse.com"
# v2 observations 默认只返回 core,basic；latency 属于 metrics 组，必须显式请求。
_OBSERVATION_FIELDS = "core,basic,metrics"
# 200 但正文不是 Langfuse Public API 形状：多半是 SPA / 门户页 / 代理拦截页。
_MALFORMED_RESPONSE = "响应不是 Langfuse 数据（可能是门户页/代理拦截）"


def _base(host: str) -> str:
    """实例根地址：去尾部斜杠；容忍用户把 ``/api/public`` 也一起填进来。"""
    base = (host or DEFAULT_HOST).strip().rstrip("/")
    suffix = "/api/public"
    if base.lower().endswith(suffix):
        base = base[: -len(suffix)].rstrip("/")
    return base or DEFAULT_HOST


def _auth_headers(public_key: str, secret_key: str) -> dict:
    token = base64.b64encode(f"{public_key}:{secret_key}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _projects_from(payload) -> list:
    if not isinstance(payload, dict):
        return []
    items = payload.get("data")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _data_list(resp):
    """取 Public API 的 ``data`` 数组；响应不是 dict 或 data 不是 list 时返回 None。

    返回 None 表示「整体形状不对」（门户页 / 代理拦截 / catch-all），调用方应报错，
    而不是把它当成空列表返回 ok=True。
    """
    payload = safe_json(resp)
    if not isinstance(payload, dict):
        return None
    items = payload.get("data")
    return items if isinstance(items, list) else None


def _summary_text(projects: list) -> str:
    names = [str(item.get("name") or "").strip() for item in projects]
    names = [name for name in names if name]
    if not names:
        return "凭证有效"
    if len(names) == 1:
        return f"凭证有效（项目 {names[0]}）"
    shown = "、".join(names[:3])
    extra = f" 等 {len(names)} 个" if len(names) > 3 else f"，共 {len(names)} 个"
    return f"凭证有效（项目 {shown}{extra}）"


def _json_error_body(resp) -> bool:
    """403 的错误体必须是可解析的非空 JSON 对象，才视为上游明确拒绝。

    HTML / 空体 / 非 JSON 更像 WAF、门户页或代理拦截页，不能据此判 restricted。
    """
    payload = safe_json(resp)
    return isinstance(payload, dict) and bool(payload)


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


# 输出净化：Basic 认证令牌 = base64(public_key:secret_key)，框架的 ``redact.secrets_of``
# 只认识 ``secret_key`` 原始值（public_key 也不是 sensitive 字段），base64 令牌会原样
# 穿过。上游把 Authorization 回显进错误正文时，这里必须自己把令牌与两把 Key 都盖掉。
_MIN_SECRET_LEN = 6


def _secrets(data: dict) -> tuple[str, ...]:
    """本凭据可能出现在上游响应里的秘密材料。"""
    public_key = (data.get("public_key") or "").strip()
    secret_key = (data.get("secret_key") or "").strip()
    values = [public_key, secret_key]
    if public_key and secret_key:
        token = base64.b64encode(f"{public_key}:{secret_key}".encode("utf-8")).decode("ascii")
        values.extend([token, f"Basic {token}"])
    return tuple(v for v in values if v and len(v) >= _MIN_SECRET_LEN)


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    """把秘密值替换成 ``***``；只处理 ≥6 字符的串，避免误伤短字符串。"""
    for secret in secrets:
        text = text.replace(secret, "***")
    return text


def _redact_deep(value, secrets: tuple[str, ...]):
    """递归净化结果（列表类操作的 rows 也会回显上游原文）。"""
    if isinstance(value, str):
        return _redact(value, secrets)
    if isinstance(value, dict):
        return {k: _redact_deep(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_deep(v, secrets) for v in value]
    return value


def validate(data):
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]

    errors = []
    if not (data.get("public_key") or "").strip():
        errors.append("Public Key 不能为空")
    if not (data.get("secret_key") or "").strip():
        errors.append("Secret Key 不能为空")

    host = (data.get("host") or "").strip()
    if host and not host.lower().startswith(("http://", "https://")):
        errors.append("实例地址需以 http:// 或 https:// 开头")
    return errors


def _verify_impl(data: dict) -> VerifyResult:
    """验证 Langfuse Public API 凭据是否有效。"""
    public_key = (data.get("public_key") or "").strip()
    secret_key = (data.get("secret_key") or "").strip()
    if not public_key or not secret_key:
        return VerifyResult(status="invalid", message="Public Key 或 Secret Key 为空")

    url = _base(data.get("host")) + "/api/public/projects"
    with make_client() as client:
        resp = client.get(url, headers=_auth_headers(public_key, secret_key))

    status = resp.status_code
    if status == 200:
        payload = safe_json(resp)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            return VerifyResult(
                status="error",
                message="HTTP 200 但响应不是 Langfuse Public API 格式"
                        "（可能命中了网页/代理的 catch-all 响应），无法确认凭证状态",
            )
        projects = _projects_from(payload)
        return VerifyResult(status="valid", message=_summary_text(projects), account_info=None)
    if status == 401:
        return VerifyResult(
            status="invalid",
            message="凭证无效（HTTP 401）：Public Key 或 Secret Key 不正确",
        )
    if status == 403:
        if not _json_error_body(resp):
            return VerifyResult(
                status="error",
                message="无法确认凭证状态（HTTP 403）：响应不是可解析的 JSON 错误体"
                        "（可能被 WAF/门户拦截）",
            )
        return VerifyResult(
            status="restricted",
            message="凭据已认证，但无权访问该项目（HTTP 403），请确认使用的是项目级 Public/Secret Key",
        )
    if status == 404:
        return VerifyResult(
            status="error",
            message="实例地址不正确，或该实例未启用 Public API（HTTP 404）",
        )
    return _unconfirmed(status, body_snippet(resp))


@guarded
def verify(data):
    """验证凭据；出口统一净化，任何路径都不回显 Public/Secret Key 或 Basic 令牌。"""
    data = data or {}
    result = _verify_impl(data)
    secrets = _secrets(data)
    if secrets:
        result.message = _redact(result.message, secrets)
        result.account_info = _redact_deep(result.account_info, secrets)
    return result


def get_display_summary(data):
    data = data or {}
    return f"{NAME} · {_base(data.get('host'))}"


# ── 可选操作：只读查询 ──────────────────────────────────

def _as_limit(value, default: int = 20) -> int:
    """返回条数：兼容数字字符串；非法值回落默认，夹在 1..100。"""
    try:
        limit = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(1, min(limit, 100))


def actions(data):
    """声明可用操作（凭据齐全时提供三个只读列表）。"""
    data = data or {}
    if not (data.get("public_key") or "").strip() or not (data.get("secret_key") or "").strip():
        return []
    return [
        {
            "id": "list_projects",
            "name": "项目列表",
            "kind": "list",
            "group": "查看",
            "order": 10,
            "submit": "刷新",
            "columns": [
                {"key": "name", "label": "项目名称"},
                {"key": "id", "label": "项目 ID", "mono": True},
            ],
            "empty_text": "暂无项目",
        },
        {
            "id": "list_observations",
            "name": "最近观测数据",
            "kind": "list",
            "group": "查看",
            "order": 20,
            "submit": "刷新",
            "fields": [
                {"key": "limit", "label": "返回条数", "type": "number", "default": "20"},
            ],
            "columns": [
                {"key": "id", "label": "Observation ID", "mono": True},
                {"key": "name", "label": "名称"},
                {"key": "type", "label": "类型"},
                {"key": "startTime", "label": "开始时间"},
                {"key": "latency", "label": "延迟（秒）", "type": "number"},
            ],
            "empty_text": "暂无观测数据",
        },
        {
            "id": "list_scores",
            "name": "scores 列表",
            "kind": "list",
            "group": "查看",
            "order": 30,
            "submit": "刷新",
            "fields": [
                {"key": "limit", "label": "返回条数", "type": "number", "default": "20"},
            ],
            "columns": [
                {"key": "id", "label": "Score ID", "mono": True},
                {"key": "name", "label": "名称"},
                {"key": "value", "label": "分值"},
                {"key": "timestamp", "label": "时间"},
            ],
            "empty_text": "暂无 scores",
        },
    ]


# 各只读端点 404 的含义不同：v2 observations / v3 scores 是 Cloud 上的较新端点，
# 自建实例往往只提供 v1 端点。提示必须指向可用的 v1 端点，而不是误导用户「升级」。
_ACTION_404_HINTS = {
    "list_projects": "接口不存在（HTTP 404）：实例地址可能不正确，或该实例未启用 Public API",
    "list_observations": (
        "接口不存在（HTTP 404）：/api/public/v2/observations 是 Langfuse Cloud 的 beta 端点，"
        "自建实例请改用 v1 端点 /api/public/observations"),
    "list_scores": (
        "接口不存在（HTTP 404）：/api/public/v3/scores 是 Langfuse Cloud 的较新端点，"
        "自建实例请改用 v1 端点 /api/public/scores"),
}


def _action_error(action: str, status: int, resp) -> dict:
    """把操作请求的非 200 响应翻译成用户能看懂的原因。"""
    if status == 401:
        return {"ok": False, "error": "凭据无效（HTTP 401）：Public Key 或 Secret Key 不正确"}
    if status == 403:
        # 与 verify 同口径：只有可解析的非空 JSON 错误体才视为上游明确拒绝；
        # 空体 / HTML / 非 JSON 更像 WAF、门户页或代理拦截，不能判权限受限。
        if not _json_error_body(resp):
            return {
                "ok": False,
                "error": "无法确认（HTTP 403）：响应不是可解析的 JSON 错误体"
                         "（可能被 WAF/门户拦截）",
            }
        return {"ok": False, "error": "无权访问该资源（HTTP 403），请确认 Key 的项目权限"}
    if status == 404:
        return {
            "ok": False,
            "error": _ACTION_404_HINTS.get(
                action,
                "接口不存在（HTTP 404）：实例地址可能不正确，或该实例未启用 Public API"),
        }
    snippet = body_snippet(resp)
    message = f"查询失败（HTTP {status}）"
    if snippet:
        message = f"{message}: {snippet}"
    return {"ok": False, "error": message}


def _get(data: dict, path: str, params: dict = None):
    public_key = (data.get("public_key") or "").strip()
    secret_key = (data.get("secret_key") or "").strip()
    with make_client() as client:
        return client.get(
            _base(data.get("host")) + path,
            headers=_auth_headers(public_key, secret_key),
            params=params or None,
        )


def _run_action_impl(action_id: str, params: dict, data: dict) -> dict:
    """执行只读查询操作。"""
    data = data or {}
    params = params or {}
    try:
        if action_id not in ("list_projects", "list_observations", "list_scores"):
            return {"ok": False, "error": "未知操作"}
        if not (data.get("public_key") or "").strip() or not (data.get("secret_key") or "").strip():
            return {"ok": False, "error": "缺少 Public Key 或 Secret Key"}

        if action_id == "list_projects":
            resp = _get(data, "/api/public/projects")
            if resp.status_code != 200:
                return _action_error(action_id, resp.status_code, resp)
            items = _data_list(resp)
            if items is None:
                return {"ok": False, "error": _MALFORMED_RESPONSE}
            projects = [item for item in items if isinstance(item, dict)]
            rows = [
                {"name": str(item.get("name") or ""), "id": str(item.get("id") or "")}
                for item in projects
            ]
            return {"ok": True, "rows": rows, "total": len(rows)}

        limit = _as_limit(params.get("limit"))
        if action_id == "list_observations":
            # metrics 组提供 latency / timeToFirstToken；不请求就只有 core,basic，
            # latency 列会永远为空。
            resp = _get(data, "/api/public/v2/observations",
                        {"limit": limit, "fields": _OBSERVATION_FIELDS})
            if resp.status_code != 200:
                return _action_error(action_id, resp.status_code, resp)
            items = _data_list(resp)
            if items is None:
                return {"ok": False, "error": _MALFORMED_RESPONSE}
            rows = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                rows.append({
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "type": str(item.get("type") or ""),
                    "startTime": str(item.get("startTime") or ""),
                    "latency": item.get("latency"),
                })
            return {"ok": True, "rows": rows, "total": len(rows)}

        # list_scores
        resp = _get(data, "/api/public/v3/scores", {"limit": limit})
        if resp.status_code != 200:
            return _action_error(action_id, resp.status_code, resp)
        items = _data_list(resp)
        if items is None:
            return {"ok": False, "error": _MALFORMED_RESPONSE}
        rows = []
        for item in items:
            if not isinstance(item, dict):
                continue
            value = item.get("value")
            rows.append({
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "value": "" if value is None else value,
                "timestamp": str(item.get("timestamp") or ""),
            })
        return {"ok": True, "rows": rows, "total": len(rows)}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读查询操作；出口统一净化，不回显任何密钥或 Basic 令牌。"""
    data = data or {}
    result = _run_action_impl(action_id, params or {}, data)
    secrets = _secrets(data)
    return _redact_deep(result, secrets) if secrets else result
