"""字节扣子 Coze API Key 验证插件（plugins/api/ 类别下的独立子插件）。

自带完整的校验与展示逻辑，只复用框架层 backend.plugin_sdk 的通用工具；
复制本目录即可派生出新的服务插件。

参考文档：https://docs.coze.cn/api/open/docs/developer_guides/authentication
参考文档：https://docs.coze.cn/developer_guides_bots_list_draft_published
参考文档：https://docs.coze.cn/developer_guides_get_metadata_draft_published

注：旧接口 ``GET /v1/space/published_bots_list`` 已被官方标记 Deprecated（只列已发布到 API
渠道的 Bot），当前替代为 ``GET /v1/bots?workspace_id=…``，支持 ``page_num`` / ``page_size``
分页与更多发布状态。插件已切换到新接口，见上方「查看智能体列表」文档。
"""
import re
from typing import Any

from backend.plugin_sdk import (
    VerifyResult,
    body_snippet,
    first_list,
    guarded,
    json_any,
    make_client,
)

NAME = "字节扣子 Coze"
DEFAULT_BASE_URL = "https://api.coze.cn"

# Bot ID 会被原样拼进 URL 路径，只允许字母 / 数字 / 下划线 / 连字符，
# 避免 ../、?、/、空格等字符改变请求路径。
_BOT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _parse_workspaces(payload: dict) -> tuple:
    """从 ``/v1/workspaces`` 的响应里取出「工作区列表」与「总数」。

    **verify 与「操作」共用这一个解析器**：原先两处各写一份，verify 只认 ``total_count``、
    操作只认 ``workspace_list`` / ``items``，字段名一旦对不上就会出现
    「凭据列表说 1 个工作区、点了操作却说无工作区」这种自相矛盾。共用之后不可能再分叉。
    """
    if not isinstance(payload, dict):
        return [], None
    data = payload.get("data")
    if isinstance(data, list):
        return data, len(data)
    if not isinstance(data, dict):
        return [], None
    items = first_list(data, "workspace_list", "items", "list", "workspaces")
    total = data.get("total_count")
    try:
        total = int(total) if total is not None else None
    except (TypeError, ValueError):
        total = None
    return items, total


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


# 只有「上游明确说密钥本身失效」的精确短语才判 invalid。**不能**放宽成裸
# ``invalid`` / ``无效``：``invalid scope``、``invalid parameter`` 之类是权限 / 参数语义，
# 误判会把有效凭据标成无效。
_INVALID_KEY_HINTS = (
    "invalid api key",
    "invalid api_key",
    "invalid api token",
    "api token is invalid",
    "invalid access token",
    "invalid token",
    "api key is invalid",
    "token is invalid",
    "invalid credential",
    "invalid authentication",
    "authentication failed",
    "unauthenticated",
    "not authenticated",
    "认证失败",
    "未认证",
    "令牌无效",
    "密钥无效",
)


def _is_success_code(code: Any) -> bool:
    """业务成功码只认整数 ``0`` 或字符串 ``"0"``。

    不能用 ``code in (0, "0")``：Python 里 ``False == 0``、``True == 1``，
    会把布尔值误当成成功码（``{"code": false}`` 不能被判成有效）。
    """
    if isinstance(code, bool):
        return False
    if isinstance(code, int):
        return code == 0
    if isinstance(code, str):
        return code == "0"
    return False

# 403 里明确指向「已认证但权限不足」的语义。
_RESTRICTED_HINTS = (
    "scope",
    "permission",
    "forbidden",
    "access denied",
    "权限不足",
    "无权限",
)


def _looks_like_html(text: str) -> bool:
    stripped = text.lstrip().lower()
    return stripped.startswith("<") and ">" in stripped


def _json_strings(payload) -> list[str]:
    """递归收集已解析 JSON 结构中的字符串值（对象 / 数组 / 顶层字符串），逐值小写。

    HTML 页面文本不算 JSON 证据（兼容代理/门户页返回的 HTML 字符串）。
    """
    pieces: list[str] = []

    def walk(node, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(node, dict):
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth + 1)
        elif isinstance(node, str) and not _looks_like_html(node):
            pieces.append(node.lower())

    walk(payload)
    return pieces


def _json_has_hint(payload, hints) -> bool:
    """逐字符串值独立匹配，不跨字段拼接出人为短语。"""
    return any(hint in text for text in _json_strings(payload) for hint in hints)


def _json_error_shape(payload) -> bool:
    """可解析且非空的 JSON 错误体（对象 / 数组 / 顶层字符串）。"""
    if isinstance(payload, dict):
        return bool(payload)
    if isinstance(payload, list):
        return bool(payload)
    if isinstance(payload, str):
        return bool(payload.strip()) and not _looks_like_html(payload)
    return False


def _http_error_message(status: int, payload) -> str:
    """非 2xx 的操作错误文案；403 需要区分「密钥失效 / 权限不足 / 无法确认」。"""
    if status != 403:
        return f"查询失败（HTTP {status}）"
    if not _json_error_shape(payload):
        return "查询失败（HTTP 403）：响应不是可解析的 JSON 错误体，可能被 WAF/门户拦截"
    # 权限 / 作用域语义优先于 invalid：诸如「token is invalid or insufficient scope」
    # 同时命中两边，但语义是权限不足，不能误报成密钥失效。
    if _json_has_hint(payload, _RESTRICTED_HINTS):
        return "查询失败（HTTP 403）：当前密钥权限不足"
    if _json_has_hint(payload, _INVALID_KEY_HINTS):
        return "查询失败（HTTP 403）：密钥被上游拒绝"
    return "查询失败（HTTP 403）：无法确认失败原因（响应未提供密钥失效或权限证据）"


def _verify_coze(base_url: str, api_key: str) -> VerifyResult:
    url = base_url.rstrip("/") + "/v1/workspaces"
    with make_client() as client:
        resp = client.get(url, headers={"Authorization": f"Bearer {api_key}"})
    status = resp.status_code
    raw_payload = json_any(resp)
    payload = raw_payload if isinstance(raw_payload, dict) else None

    # 判定以 HTTP 状态优先：非 2xx 绝不判 valid。401 是明确的未认证；
    # 403 必须拿到可解析的非空 JSON 错误体，才有资格区分「密钥失效 / 权限不足」，
    # 其余（空体、HTML 门户页、WAF 拦截）一律 error，不声称已认证。
    if not (200 <= status < 300):
        if status == 401:
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
        if status == 403:
            if not _json_error_shape(raw_payload):
                return VerifyResult(
                    status="error",
                    message=(
                        f"无法确认凭证状态 (HTTP {status})："
                        "响应不是可解析的 JSON 错误体，可能被 WAF/门户拦截"
                    ),
                )
            # 权限 / 作用域语义优先于 invalid（与操作层 _http_error_message 一致）：
            # 「token is invalid or insufficient scope」应判 restricted，不是 invalid。
            if _json_has_hint(raw_payload, _RESTRICTED_HINTS):
                return VerifyResult(
                    status="restricted", message=f"凭据已认证，但权限不足 (HTTP {status})")
            if _json_has_hint(raw_payload, _INVALID_KEY_HINTS):
                return VerifyResult(
                    status="invalid", message=f"凭证无效 (HTTP {status})：密钥被上游拒绝")
            return VerifyResult(
                status="error",
                message=(
                    f"无法确认凭证状态 (HTTP {status})："
                    "响应 JSON 未提供密钥失效或权限不足的证据"
                ),
            )
        return _unconfirmed(status, body_snippet(resp))

    # 2xx：必须是 JSON 对象，且业务 code == 0 才算成功。
    if not isinstance(payload, dict):
        return VerifyResult(
            status="error",
            message=f"响应不是 JSON（HTTP {status}），无法确认凭证状态",
        )
    code = payload.get("code")
    if not _is_success_code(code):
        if code is None:
            return VerifyResult(
                status="error",
                message="响应缺少业务 code，无法确认凭证状态",
            )
        detail = payload.get("msg") or payload.get("message") or ""
        message = f"凭证无效 (code {code})" if str(code) == "4100" else f"接口返回业务错误 (code {code})"
        if detail:
            message = f"{message}: {detail}"
        # 4100 是扣子的鉴权失败；其余业务错误（如工作区不存在）不能据此断定凭据失效。
        kind = "invalid" if str(code) == "4100" else "error"
        return VerifyResult(status=kind, message=message)

    info: dict[str, Any] = {}
    items, total = _parse_workspaces(payload)
    count = total if total is not None else len(items)
    if count:
        info["workspace_count"] = count
    return VerifyResult(status="valid", message="凭证有效", account_info=info or None)


def validate(data):
    """校验配置，返回错误列表（空列表表示通过）。"""
    if not data:
        return ["配置数据为空"]

    errors: list[str] = []

    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        errors.append("API Key 不能为空")

    base_url = (data.get("base_url") or "").strip()
    if not DEFAULT_BASE_URL and not base_url:
        errors.append(f"服务「{NAME}」需要填写 Base URL")

    return errors


@guarded
def verify(data):
    """验证字节扣子 Coze API Key 是否有效。"""
    data = data or {}

    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return VerifyResult(status="error", message=f"服务「{NAME}」需要填写 Base URL")

    return _verify_coze(base_url, api_key)


# ── 可选操作：工作区 → Bot 列表 → Bot 详情 ──────────────

def _payload_error(payload) -> str:
    """Coze 业务错误常藏在 HTTP 200 里（``code != 0``）。返回可展示的错误文本。"""
    if not isinstance(payload, dict):
        return ""
    code = payload.get("code")
    if code is None or _is_success_code(code):
        return ""
    msg = str(payload.get("msg") or "").strip()
    return msg or f"code={code}"


def _read_payload(resp):
    """2xx 且响应为带成功业务码的 JSON 对象时返回 ``(payload, None)``；否则返回错误文本。

    非 2xx 的 403 与 verify 同口径：只有可解析的非空 JSON 才能区分密钥失效 / 权限不足，
    空体或 HTML 门户页一律提示可能被 WAF/门户拦截。
    """
    raw_payload = json_any(resp)
    if not (200 <= resp.status_code < 300):
        return None, _http_error_message(resp.status_code, raw_payload)
    payload = raw_payload if isinstance(raw_payload, dict) else None
    if not isinstance(payload, dict):
        return None, f"响应不是 JSON（HTTP {resp.status_code}）"
    if not _is_success_code(payload.get("code")):
        return None, _payload_error(payload) or "响应缺少业务 code，无法确认结果"
    return payload, None


def _headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


def _bot_rows(payload) -> tuple:
    """从 ``GET /v1/bots`` 的响应里取 Bot 列表与总数。

    新接口把列表放在 ``data.items``、总数放在 ``data.total``；同时保留旧字段名
    （``space_bots`` / ``total_count``）以容忍代理或旧版本返回。
    """
    if not isinstance(payload, dict):
        return [], None
    data = payload.get("data")
    if not isinstance(data, dict):
        return [], None
    items = first_list(data, "items", "space_bots", "bots", "list")
    total = data.get("total", data.get("total_count"))
    try:
        total = int(total) if total is not None else None
    except (TypeError, ValueError):
        total = None
    return items, total


def _as_positive_int(value, default: int, high: int) -> int:
    """分页参数兼容 int / 数字字符串；非法或越界时夹到 1..high。"""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(1, min(number, high))


def actions(data):
    """声明可用操作（凭据含 api_key 时提供工作区 / Bot 查询）。"""
    data = data or {}
    if not (data.get("api_key") or "").strip():
        return []
    return [
        {
            "id": "workspaces",
            "name": "查看工作区",
            "kind": "list",
            "group": "查看",
            "order": 10,
            "submit": "刷新",
            "description": "列出账号下的工作区，右键可下钻已发布的 Bot（调用 Coze 接口，计入 API 调用配额）",
            "columns": [
                {"key": "name", "label": "名称"},
                {"key": "id", "label": "ID", "mono": True},
            ],
            "row_actions": [
                {"id": "list_bots", "label": "查看 Bot", "params": {"space_id": "$row.id"}},
            ],
            "empty_text": "该账号下没有工作区",
        },
        {
            "id": "list_bots",
            "name": "Bot 列表",
            "kind": "list",
            "group": "查看",
            "order": 20,
            "submit": "查询",
            "description": (
                "列出指定工作区中的 Bot（GET /v1/bots，支持分页；每次调用计入 Coze API 调用配额）"
            ),
            "fields": [
                {"key": "space_id", "label": "工作区 ID", "type": "text", "required": True},
                {"key": "page", "label": "页码（从 1 开始）", "type": "text", "default": "1"},
                {"key": "page_size", "label": "每页条数（1–100）", "type": "text", "default": "20"},
            ],
            "columns": [
                {"key": "bot_id", "label": "Bot ID", "mono": True},
                {"key": "name", "label": "名称"},
                {"key": "description", "label": "描述"},
                {"key": "status", "label": "状态"},
            ],
            "row_actions": [
                {"id": "bot_detail", "label": "详情", "params": {"bot_id": "$row.bot_id"}},
            ],
            "empty_text": "该工作区没有已发布的 Bot",
        },
        {
            "id": "bot_detail",
            "name": "Bot 详情",
            "kind": "form",
            "group": "查看",
            "order": 30,
            "submit": "查询",
            "description": "查看指定 Bot 已发布版本的配置（每次调用计入 Coze API 调用配额）",
            "fields": [
                {"key": "bot_id", "label": "Bot ID", "type": "text", "required": True},
            ],
        },
    ]


def _list_workspaces(base_url: str, api_key: str) -> dict:
    with make_client() as client:
        resp = client.get(
            base_url.rstrip("/") + "/v1/workspaces",
            headers=_headers(api_key),
        )
    payload, read_error = _read_payload(resp)
    if read_error:
        return {"ok": False, "error": read_error}
    error = _payload_error(payload)
    if error:
        return {"ok": False, "error": f"查询失败：{error}"}

    items, total = _parse_workspaces(payload)
    count = total if total is not None else len(items)
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rows.append({
            "name": str(item.get("name", "")),
            "id": str(item.get("id", "")),
        })
    result = {"ok": True, "rows": rows, "total": count}
    if count and not rows:
        # 总数有值但拿不到明细：字段名可能变了，给前端可诊断的提示而不是显示「没有工作区」。
        result["empty_text"] = f"共 {count} 个工作区，但接口未返回明细（响应字段可能已变更）"
    return result


def _list_bots(base_url: str, api_key: str, space_id: str,
               page: int = 1, page_size: int = 20) -> dict:
    """GET /v1/bots（``workspace_id`` + ``page_num`` / ``page_size``）。

    官方文档：https://docs.coze.cn/developer_guides_bots_list_draft_published
    旧接口 ``/v1/space/published_bots_list`` 已弃用，故不再调用。
    """
    with make_client() as client:
        resp = client.get(
            base_url.rstrip("/") + "/v1/bots",
            headers=_headers(api_key),
            params={
                "workspace_id": space_id,
                "page_num": page,
                "page_size": page_size,
            },
        )
    payload, read_error = _read_payload(resp)
    if read_error:
        return {"ok": False, "error": read_error}
    error = _payload_error(payload)
    if error:
        return {"ok": False, "error": f"查询失败：{error}"}

    items, total = _bot_rows(payload)
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        published = item.get("is_published")
        if published is True:
            status = "已发布"
        elif published is False:
            status = "未发布"
        else:
            # 旧字段没有 is_published：该接口只返回已发布 Bot
            status = "已发布"
        rows.append({
            "bot_id": str(item.get("bot_id") or item.get("id") or ""),
            "name": str(item.get("bot_name") or item.get("name") or ""),
            "description": str(item.get("description", "")),
            "status": status,
        })
    count = total if total is not None else len(rows)
    if total is not None:
        has_more = page * page_size < total
    else:
        has_more = len(items) >= page_size
    return {"ok": True, "rows": rows, "total": count, "has_more": has_more}


def _bot_detail(base_url: str, api_key: str, bot_id: str) -> dict:
    with make_client() as client:
        resp = client.get(
            base_url.rstrip("/") + f"/v1/bots/{bot_id}",
            headers=_headers(api_key),
        )
    payload, read_error = _read_payload(resp)
    if read_error:
        return {"ok": False, "error": read_error}
    error = _payload_error(payload)
    if error:
        return {"ok": False, "error": f"查询失败：{error}"}

    info = payload.get("data")
    info = info if isinstance(info, dict) else {}
    if not info:
        return {"ok": False, "error": "接口未返回 Bot 配置（响应字段可能已变更）"}
    lines = [
        f"Bot：{info.get('name', '')}",
        f"ID：{info.get('bot_id', bot_id)}",
    ]
    description = str(info.get("description") or "").strip()
    if description:
        lines.append(f"描述：{description}")
    version = str(info.get("version") or "").strip()
    if version:
        lines.append(f"版本：{version}")
    for key, label in (("create_time", "创建时间"), ("update_time", "更新时间")):
        value = info.get(key)
        if value not in (None, "", 0, "0"):
            lines.append(f"{label}：{value}")
    return {"ok": True, "output": "\n".join(lines)}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：工作区 / Bot 列表与 Bot 详情（只读，不回显 API Key）。"""
    data = data or {}
    params = params or {}
    try:
        api_key = (data.get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "error": "缺少 API Key"}
        base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL

        if action_id == "workspaces":
            return _list_workspaces(base_url, api_key)
        if action_id == "list_bots":
            space_id = str(params.get("space_id") or "").strip()
            if not space_id:
                return {"ok": False, "error": "请填写工作区 ID"}
            page = _as_positive_int(params.get("page"), 1, 1_000_000)
            page_size = _as_positive_int(params.get("page_size"), 20, 100)
            return _list_bots(base_url, api_key, space_id, page, page_size)
        if action_id == "bot_detail":
            bot_id = str(params.get("bot_id") or "").strip()
            # 非法值（空 / 含 ../、?、/、空格等）直接拒绝，不发起请求
            if not _BOT_ID_RE.match(bot_id):
                return {"ok": False, "error": "Bot ID 格式不正确"}
            return _bot_detail(base_url, api_key, bot_id)
        return {"ok": False, "error": "未知操作"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def get_display_summary(data):
    """凭据列表中的简短展示文本。"""
    data = data or {}
    base_url = data.get("base_url") or DEFAULT_BASE_URL
    return f"{NAME} | {base_url}"
