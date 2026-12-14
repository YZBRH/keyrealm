"""npm 访问令牌验证插件（plugins/dev/ 类别下的独立子插件）。

端点：``GET https://registry.npmjs.org/-/whoami``
鉴权：``Authorization: Bearer <token>``。
判定：
- 200 → valid，account_info 取 ``username``（响应形如 ``{"username": "..."}``）
- 401 → invalid（乱写令牌回 401，空 body）
- 其它 → error（拿不准不猜）
``/-/whoami`` 是 npm 官方 registry 的 whoami 端点（npm-whoami 命令同样调用它）。
只读操作另外使用官方 registry 端点：
- ``GET /-/npm/v1/tokens`` 访问令牌列表（令牌 UUID 由服务端脱敏，仅返回 key 指纹）
- ``GET /-/npm/v1/user`` 用户资料（绝不输出 2FA 恢复码）

参考文档：https://docs.npmjs.com/cli/v12/commands/npm-whoami
参考文档：https://github.com/npm/registry/blob/main/docs/user/authentication.md
参考文档：https://github.com/npm/registry/blob/main/docs/user/profile.md
"""
from __future__ import annotations

from typing import Any

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, make_client, safe_json

NAME = "npm"
TOKEN_KEY = "token"
REGISTRY = "https://registry.npmjs.org"
ENDPOINT = f"{REGISTRY}/-/whoami"
TOKENS_ENDPOINT = f"{REGISTRY}/-/npm/v1/tokens"
USER_ENDPOINT = f"{REGISTRY}/-/npm/v1/user"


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


def _verify_npm(token: str) -> VerifyResult:
    """npm 令牌验证：GET /-/whoami。"""
    with make_client() as client:
        resp = client.get(ENDPOINT, headers={"Authorization": f"Bearer {token}"})
    status = resp.status_code
    payload = safe_json(resp)

    if status == 200:
        if not isinstance(payload, dict):
            # 200 但非 JSON（门户 / 边缘拦截页）：无法确认是 registry 的 whoami 响应
            return VerifyResult(
                status="error", message="响应不是合法 JSON，无法确认凭证状态")
        info: dict[str, Any] = {}
        username = payload.get("username")
        if username:
            info["username"] = username
        if not info:
            return VerifyResult(
                status="error", message="响应中没有 username，无法确认凭证状态")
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
    return _verify_npm(token)


# ── 可选操作：当前用户 / 访问令牌列表 / 用户资料 ──────────

def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _error_for(resp, what: str) -> dict:
    """把非 200 响应翻译成用户能看懂的错误（不带任何令牌片段）。"""
    status = resp.status_code
    if status == 401:
        return {"ok": False, "error": "凭证无效或已过期 (HTTP 401)"}
    if status == 403:
        return {"ok": False, "error": f"{what}被拒绝 (HTTP 403)，该令牌可能缺少权限"}
    detail = body_snippet(resp)
    message = f"{what}失败 (HTTP {status})"
    if detail:
        message = f"{message}: {detail}"
    return {"ok": False, "error": message}


def actions(data: dict) -> list[dict]:
    """声明可用操作（凭据含 token 时才提供）。"""
    data = data or {}
    if not (data.get(TOKEN_KEY) or "").strip():
        return []
    return [
        {
            "id": "whoami",
            "name": "当前用户",
            "kind": "form",
            "group": "查看",
            "order": 10,
            "submit": "查询",
            "fields": [],
        },
        {
            "id": "list_tokens",
            "name": "访问令牌列表",
            "kind": "list",
            "group": "查看",
            "order": 20,
            "submit": "刷新",
            "columns": [
                {"key": "fingerprint", "label": "令牌指纹", "mono": True},
                {"key": "readonly", "label": "类型"},
                {"key": "cidr", "label": "IP 白名单"},
                {"key": "created", "label": "创建时间"},
                {"key": "updated", "label": "更新时间"},
            ],
            "empty_text": "该账号没有访问令牌",
        },
        {
            "id": "user_profile",
            "name": "用户资料",
            "kind": "form",
            "group": "查看",
            "order": 30,
            "submit": "查询",
            "fields": [],
        },
    ]


def _run_whoami(token: str) -> dict:
    with make_client() as client:
        resp = client.get(ENDPOINT, headers=_headers(token))
    if resp.status_code != 200:
        return _error_for(resp, "查询当前用户")
    payload = safe_json(resp) or {}
    username = payload.get("username")
    if not username:
        return {"ok": False, "error": "响应中没有 username，无法确认身份"}
    return {"ok": True, "output": f"用户名：{username}"}


def _run_list_tokens(token: str) -> dict:
    with make_client() as client:
        resp = client.get(
            TOKENS_ENDPOINT, headers=_headers(token), params={"perPage": 100})
    if resp.status_code != 200:
        return _error_for(resp, "读取访问令牌列表")
    payload = safe_json(resp) or {}
    objects = payload.get("objects")
    if not isinstance(objects, list):
        return {"ok": False, "error": "响应格式异常：缺少 objects 列表"}
    rows = []
    for item in objects:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        fingerprint = f"{key[:16]}…" if len(key) > 16 else key
        cidr = item.get("cidr_whitelist")
        rows.append({
            "fingerprint": fingerprint or "-",
            "readonly": "只读" if item.get("readonly") else "读写",
            "cidr": ", ".join(str(x) for x in cidr) if isinstance(cidr, list) and cidr else "-",
            "created": item.get("created") or "-",
            "updated": item.get("updated") or "-",
        })
    return {"ok": True, "rows": rows, "total": len(rows)}


def _tfa_state(value) -> str:
    """2FA 状态只做概括，绝不输出恢复码或 otpauth URI。"""
    if not value:
        return "未启用"
    if isinstance(value, dict):
        mode = value.get("mode") or "未知模式"
        # pending=False 表示二次验证已确认启用；pending=True / 缺失才是待确认。
        if value.get("pending") is False:
            return f"已启用（{mode}）"
        return f"待确认（{mode}）"
    if isinstance(value, str) and value.startswith("otpauth://"):
        return "待确认（需扫码绑定）"
    if isinstance(value, list):
        return "已启用（恢复码已生成）"
    return "已启用"


def _run_user_profile(token: str) -> dict:
    with make_client() as client:
        resp = client.get(USER_ENDPOINT, headers=_headers(token))
    if resp.status_code != 200:
        return _error_for(resp, "读取用户资料")
    payload = safe_json(resp)
    if not isinstance(payload, dict) or not payload:
        # 与 verify 口径一致：200 但非 JSON / 空对象都不是可信的 registry 响应
        return {"ok": False, "error": "响应不是合法 JSON 或为空对象，无法确认用户资料"}
    if not str(payload.get("username") or payload.get("name") or "").strip():
        # 与 verify 口径一致：缺少 username/name 等身份字段，不能当作有效资料
        return {"ok": False, "error": "响应中没有 username/name，无法确认用户资料"}
    lines = [
        f"用户名：{payload.get('name') or '-'}",
        f"邮箱：{payload.get('email') or '-'}",
        f"邮箱已验证：{'是' if payload.get('email_verified') else '否'}",
        f"双因素认证：{_tfa_state(payload.get('tfa'))}",
        f"注册时间：{payload.get('created') or '-'}",
        f"资料更新时间：{payload.get('updated') or '-'}",
    ]
    return {"ok": True, "output": "\n".join(lines)}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作；绝不回显令牌。"""
    data = data or {}
    params = params or {}
    token = (data.get(TOKEN_KEY) or "").strip()
    if not token:
        return {"ok": False, "error": "缺少 Token"}
    try:
        if action_id == "whoami":
            return _run_whoami(token)
        if action_id == "list_tokens":
            return _run_list_tokens(token)
        if action_id == "user_profile":
            return _run_user_profile(token)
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
