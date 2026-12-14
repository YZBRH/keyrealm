"""GCP 服务账号验证插件（plugins/cloud/ 类别下的独立子插件）。

判定两步，全部只读：

1. **换 token**（决定有效性）：邮箱 + 私钥签 RS256 JWT 到 token 端点换 access_token。
   换得到 ⇒ 有效；回 ``invalid_grant`` + ``account not found`` / ``Invalid JWT Signature``
   ⇒ 服务账号已删或私钥已轮换 ⇒ 无效。

2. **探项目**（只作补充信息，不参与判定）：带 token 调 Resource Manager
   ``GET /v1/projects/<project_id>``，200 时顺带给出项目号与生命周期状态。
   需额外权限，403/404 一律**不影响**第 1 步结论。

字段按「一行一项」拆平（邮箱 / 私钥 / 密钥 ID / 项目 ID），不接收整段 JSON；只有邮箱与
私钥必需，密钥 ID 只进 JWT 头、项目 ID 只用于第 2 步。协议实现复用同目录 ``google_sa``。

验证之外另提供四个**只读**操作（``kind: "list"``，全部用默认云平台全权限 scope 换到的
token 调用，不产生远端变更）：项目列表（Resource Manager ``projects.list``，每页最多
100 个）· 存储桶列表（Cloud Storage ``buckets.list``）· 云主机列表（Compute Engine
``instances.aggregatedList``，展开各可用区的 ``instances``）· 服务账号列表（IAM
``projects.serviceAccounts.list``）。除项目列表外都接受「项目 ID」参数，留空用凭据里填的
``project_id``。

``capabilities`` 只探一次项目列表来判断操作可用性；探测拿不准（网络异常、未预期的状态码）
时一律抛异常 → 框架按「未知 → 全部可用」fail-open，绝不因为一次抖动把操作全隐藏。

参考文档：https://developers.google.com/identity/protocols/oauth2/service-account
参考文档：https://docs.cloud.google.com/resource-manager/reference/rest/v1/projects/get
参考文档：https://docs.cloud.google.com/resource-manager/reference/rest/v1/projects/list
参考文档：https://docs.cloud.google.com/storage/docs/json_api/v1/buckets/list
参考文档：https://docs.cloud.google.com/compute/docs/reference/rest/v1/instances/aggregatedList
参考文档：https://docs.cloud.google.com/iam/docs/reference/rest/v1/projects.serviceAccounts/list
"""
from __future__ import annotations

from urllib.parse import urlencode

from backend.plugin_sdk import VerifyResult, guarded, log
import google_sa
from google_sa import (
    GoogleSAError,
    PROJECT_ID_RE as _PROJECT_RE,
    bearer,
    classify_token_error,
    get_json,
    is_valid_project_id,
    normalize_sa,
    token_for,
)

NAME = "GCP 服务账号"
REQUIRED = (("client_email", "服务账号邮箱"), ("private_key", "私钥（PEM）"))
DISPLAY_FIELD = "client_email"

CRM_URL = "https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}"

# ── 只读操作端点 ────────────────────────────────────────
PROJECTS_URL = "https://cloudresourcemanager.googleapis.com/v1/projects"
BUCKETS_URL = "https://storage.googleapis.com/storage/v1/b"
INSTANCES_URL = "https://compute.googleapis.com/compute/v1/projects/{project}/aggregated/instances"
SERVICE_ACCOUNTS_URL = "https://iam.googleapis.com/v1/projects/{project}/serviceAccounts"

# 分页：每页 100（projects.pageSize / IAM pageSize 的上限都是 100；Storage / Compute 也都
# 接受 100），最多翻 10 页——再多的项目/资源用「项目列表」逐个项目看，不该在弹窗里无限拉。
_PAGE_SIZE = 100
_MAX_PAGES = 10

# 项目 ID（或项目编号）会被拼进 URL 路径：白名单与 Firebase 共用 ``google_sa`` 里的
# ``PROJECT_ID_RE``（``_PROJECT_RE`` 为兼容别名），挡住斜杠、查询串、片段与 ``..`` 穿越。
# 允许域限定项目 ID（``example.com:my-project``）与纯数字项目编号。


def _identity(sa: dict) -> dict:
    """从归一化后的字段里摘出可展示的身份信息（不含私钥）。"""
    info = {}
    for key in ("client_email", "project_id", "private_key_id"):
        value = str(sa.get(key) or "").strip()
        if value:
            info[key] = value
    return info


def _probe_project(sa: dict, token: str) -> tuple[dict, str]:
    """探一次 GCP 项目，返回 ``(补充信息, 说明后缀)``；失败只降级为说明文本。"""
    project_id = str(sa.get("project_id") or "").strip()
    if not project_id:
        return {}, "（未填 project_id，未探测项目权限）"
    if not is_valid_project_id(project_id):
        # 本地就能判死：别把 ``/``、``?``、``#`` 或 ``..`` 拼进请求路径
        return {}, "（项目 ID 格式不合法，未探测项目）"
    try:
        status, payload = get_json(CRM_URL.format(project_id=project_id), token)
    except Exception as exc:  # noqa: BLE001 - 补充探测失败不影响有效性结论
        return {}, f"（项目探测失败：{type(exc).__name__}）"

    if status == 200:
        info = {"crm_status": "ACTIVE" if payload.get("lifecycleState") == "ACTIVE" else payload.get("lifecycleState") or ""}
        for src, dst in (("projectNumber", "project_number"), ("name", "project_name")):
            value = str(payload.get(src) or "").strip()
            if value:
                info[dst] = value
        suffix = f"，项目 {project_id}"
        if info.get("lifecycleState"):
            suffix += f"（{info['lifecycleState']}）"
        return info, suffix
    if status == 403:
        return {}, "（无 Resource Manager 权限，项目信息不可见）"
    if status == 404:
        return {}, f"（项目 {project_id} 不存在或已删除，不影响凭据有效性）"
    return {}, f"（项目探测未通过：HTTP {status}）"


@guarded
def verify(data) -> VerifyResult:
    try:
        sa = normalize_sa(data)
    except GoogleSAError as exc:
        # 本地就没法把这组字段用起来（缺项 / 邮箱不像 / 私钥解析不了）⇒ 无法认证
        return VerifyResult(status="invalid", message=str(exc))

    info = _identity(sa)
    log(f"校验 GCP 服务账号 {info.get('client_email', '?')}")
    try:
        status, payload, snippet = token_for(sa)
    except GoogleSAError as exc:
        return VerifyResult(status="invalid", message=str(exc))

    if status == 200 and str(payload.get("access_token") or "").strip():
        extra, suffix = _probe_project(sa, payload["access_token"])
        info.update(extra)
        if payload.get("expires_in"):
            info["token_expires_in"] = payload["expires_in"]
        return VerifyResult(
            status="valid",
            message=f"服务账号有效：{info.get('client_email', '')}{suffix}",
            account_info=info,
        )

    kind, message = classify_token_error(status, payload, snippet)
    result_info = dict(info)
    return VerifyResult(status=kind, message=message, account_info=result_info)


def validate(data) -> list[str]:
    try:
        normalize_sa(data)
    except GoogleSAError as exc:
        return [str(exc)]
    return []


# ── 操作（只读） ────────────────────────────────────────


class _UserError(Exception):
    """用户输入问题（缺项目 ID / 格式不对），``str(exc)`` 可直接展示。"""


class _ApiFailure(Exception):
    """上游返回非 200：带上状态码与错误信封里的说明。"""

    def __init__(self, status: int, detail: str = ""):
        super().__init__(detail or f"HTTP {status}")
        self.status = status
        self.detail = detail


class _NetworkFailure(Exception):
    """请求没拿到 HTTP 响应（DNS / 连接 / 超时 / 代理），与 401/403 明确区分。"""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def _field(data, key: str) -> str:
    """取一个扁平字段的字符串值（与 manifest 的「一行一项」一致）。"""
    return str((data or {}).get(key) or "").strip()


def _basename(value) -> str:
    """取 URL 最后一段：实例的 zone / machineType 都是完整资源 URL。"""
    text = str(value or "").strip().rstrip("/")
    return text.rsplit("/", 1)[-1] if text else ""


def _error_detail(payload) -> str:
    """从 Google 的 ``{"error": {"code","message","status"}}`` 信封里抽一行说明。"""
    error = (payload or {}).get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        message = str(error.get("message") or "").strip()
        status = str(error.get("status") or "").strip()
        if message and status:
            return f"{status}: {message}"
        return message or status
    if isinstance(error, str):
        return error.strip()
    return ""


def _get_checked(url: str, token: str) -> dict:
    """只读 GET；把「没拿到响应」「非 200」「200 但非 JSON 对象」分成三类异常。

    这里直接发请求（而不是复用 ``get_json``），才能区分「200 返回了 HTML/数组」与
    「200 返回空对象」：前者是上游异常页，必须 ok=False；后者才是合法的空结果。
    """
    try:
        with google_sa.make_client() as client:
            resp = client.get(url, headers=bearer(token))
    except Exception as exc:  # noqa: BLE001 - 统一归为网络层失败，不透出内部异常文本
        raise _NetworkFailure(type(exc).__name__) from exc

    status = resp.status_code
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 - HTML / 空正文 / 截断 JSON 都属于「不是 JSON」
        payload = None

    if status != 200:
        raise _ApiFailure(status, _error_detail(payload))
    if not isinstance(payload, dict):
        raise _ApiFailure(status, "响应不是 JSON 对象")
    return payload


def _api_error_message(failure: _ApiFailure) -> str:
    """把非 200 拍成人话：401/403（权限 / API 未启用）与其它状态分开说。"""
    suffix = f"：{failure.detail}" if failure.detail else ""
    if failure.status == 401:
        return (
            f"认证失败 (HTTP 401){suffix}。access_token 未被接受"
            "（可能已过期或无效），不代表凭据失效"
        )
    if failure.status == 403:
        return f"权限不足或 API 未启用 (HTTP 403){suffix}"
    if failure.status == 404:
        return f"项目或接口不存在 (HTTP 404){suffix}"
    if failure.status == 429:
        return f"请求过于频繁 (HTTP 429){suffix}"
    return f"查询失败 (HTTP {failure.status}){suffix}"


def _project_param(params, data) -> str:
    """操作级项目参数：表单优先，留空回落凭据里的 project_id，并校验路径安全。"""
    project = str((params or {}).get("project") or "").strip() or _field(data, "project_id")
    if not project:
        raise _UserError("请在操作表单或凭据里填写「项目 ID」")
    if not is_valid_project_id(project):
        raise _UserError(f"项目 ID 格式不合法：{project}")
    return project


def _paged_list(url, token, base_params, list_key, size_param):
    """按 ``pageToken`` / ``nextPageToken`` 翻页，最多 ``_MAX_PAGES`` 页。"""
    rows: list[dict] = []
    page_token = ""
    has_more = False
    for _ in range(_MAX_PAGES):
        params = dict(base_params)
        params[size_param] = _PAGE_SIZE
        if page_token:
            params["pageToken"] = page_token
        payload = _get_checked(f"{url}?{urlencode(params)}", token)
        batch = payload.get(list_key)
        if isinstance(batch, list):
            rows.extend(item for item in batch if isinstance(item, dict))
        page_token = str(payload.get("nextPageToken") or "").strip()
        if not page_token:
            break
    else:
        has_more = True
    return rows, has_more


_PROJECT_COLUMNS = [
    {"key": "projectId", "label": "项目 ID", "mono": True},
    {"key": "name", "label": "项目名称", "width": 180},
    {"key": "projectNumber", "label": "项目编号", "mono": True, "width": 140},
    {"key": "lifecycleState", "label": "状态", "width": 140, "type": "tag"},
]

_BUCKET_COLUMNS = [
    {"key": "name", "label": "桶名", "mono": True},
    {"key": "location", "label": "位置", "width": 130},
    {"key": "storageClass", "label": "存储类别", "width": 130},
    {"key": "timeCreated", "label": "创建时间", "width": 200},
]

_INSTANCE_COLUMNS = [
    {"key": "name", "label": "实例名", "mono": True},
    {"key": "zone", "label": "可用区", "width": 150},
    {"key": "status", "label": "状态", "width": 110, "type": "tag"},
    {"key": "machineType", "label": "机型", "mono": True, "width": 180},
]

_SERVICE_ACCOUNT_COLUMNS = [
    {"key": "email", "label": "邮箱", "mono": True},
    {"key": "displayName", "label": "显示名", "width": 160},
    {"key": "disabled", "label": "已禁用", "width": 90, "type": "tag"},
    {"key": "uniqueId", "label": "唯一 ID", "mono": True, "width": 180},
]

_ALL_ACTIONS = (
    "list_projects",
    "list_buckets",
    "list_instances",
    "list_service_accounts",
)


def _project_field(data: dict) -> dict:
    """操作表单里的「项目 ID」输入项：凭据有值时预填。"""
    field = {"key": "project", "label": "项目 ID", "placeholder": "留空使用凭据里的项目 ID"}
    project = _field(data, "project_id")
    if project:
        field["default"] = project
    return field


def actions(data: dict) -> list[dict]:
    """声明四个只读查询操作（**不联网**、无副作用）。

    字段齐了就全部声明；某个 API 是否可用交给 ``capabilities`` 探测后裁剪。
    """
    data = data or {}
    if not (_field(data, "client_email") and _field(data, "private_key")):
        return []
    project_field = _project_field(data)
    return [
        {
            "id": "list_projects",
            "name": "项目列表",
            "kind": "list",
            "group": "查看",
            "order": 10,
            "description": (
                "Resource Manager projects.list（只读，每页最多 100 个）；"
                "列出该服务账号有 resourcemanager.projects.get 权限的项目"
            ),
            "columns": _PROJECT_COLUMNS,
            "empty_text": "该服务账号看不到任何项目（可能缺少列举项目的权限）",
        },
        {
            "id": "list_buckets",
            "name": "存储桶列表",
            "kind": "list",
            "group": "存储",
            "order": 20,
            "description": "Cloud Storage buckets.list（只读）；项目留空用凭据里的「项目 ID」",
            "fields": [project_field],
            "submit": "查询",
            "columns": _BUCKET_COLUMNS,
            "empty_text": "该项目下暂无存储桶",
        },
        {
            "id": "list_instances",
            "name": "云主机列表",
            "kind": "list",
            "group": "计算",
            "order": 30,
            "description": (
                "Compute Engine instances.aggregatedList（只读，展开所有可用区的实例）；"
                "项目留空用凭据里的「项目 ID」"
            ),
            "fields": [project_field],
            "submit": "查询",
            "columns": _INSTANCE_COLUMNS,
            "empty_text": "该项目下暂无云主机实例",
        },
        {
            "id": "list_service_accounts",
            "name": "服务账号列表",
            "kind": "list",
            "group": "身份",
            "order": 40,
            "description": (
                "IAM projects.serviceAccounts.list（只读，每页最多 100 个）；"
                "项目留空用凭据里的「项目 ID」"
            ),
            "fields": [project_field],
            "submit": "查询",
            "columns": _SERVICE_ACCOUNT_COLUMNS,
            "empty_text": "该项目下暂无服务账号",
        },
    ]


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行只读操作，绝不产生远端变更（没有写类操作，故不接进度 / 取消钩子）。"""
    params = params or {}
    data = data or {}
    if action_id not in _ALL_ACTIONS:
        return {"ok": False, "error": "未知操作"}

    try:
        sa = normalize_sa(data)
    except GoogleSAError as exc:
        return {"ok": False, "error": str(exc)}

    try:
        status, payload, snippet = token_for(sa)
    except GoogleSAError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 网络 / 代理异常与上游判定分开说
        return {"ok": False, "error": f"网络请求失败（{type(exc).__name__}），无法换取 access_token"}

    token = str(payload.get("access_token") or "").strip()
    if status != 200 or not token:
        _kind, message = classify_token_error(status, payload, snippet)
        return {"ok": False, "error": f"换取 access_token 失败：{message}"}

    try:
        if action_id == "list_projects":
            return _run_list_projects(token)
        if action_id == "list_buckets":
            return _run_list_buckets(token, params, data)
        if action_id == "list_instances":
            return _run_list_instances(token, params, data)
        return _run_list_service_accounts(token, params, data)
    except _UserError as exc:
        return {"ok": False, "error": str(exc)}
    except _ApiFailure as exc:
        return {"ok": False, "error": _api_error_message(exc)}
    except _NetworkFailure as exc:
        return {"ok": False, "error": f"网络请求失败（{exc.kind}），请检查网络或代理后重试"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底，绝不抛出
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def _list_result(rows, columns, empty_text, has_more=False) -> dict:
    return {
        "ok": True,
        "rows": rows,
        "columns": columns,
        "total": len(rows),
        "has_more": bool(has_more),
        "empty_text": empty_text,
    }


def _run_list_projects(token: str) -> dict:
    items, has_more = _paged_list(PROJECTS_URL, token, {}, "projects", "pageSize")
    rows = [
        {
            "projectId": str(item.get("projectId") or "").strip() or "—",
            "name": str(item.get("name") or "").strip() or "—",
            "projectNumber": str(item.get("projectNumber") or "").strip() or "—",
            "lifecycleState": str(item.get("lifecycleState") or "").strip() or "—",
        }
        for item in items
    ]
    return _list_result(rows, _PROJECT_COLUMNS, "该服务账号看不到任何项目", has_more)


def _run_list_buckets(token: str, params: dict, data: dict) -> dict:
    project = _project_param(params, data)
    items, has_more = _paged_list(
        BUCKETS_URL, token, {"project": project}, "items", "maxResults"
    )
    rows = [
        {
            "name": str(item.get("name") or "").strip() or "—",
            "location": str(item.get("location") or "").strip() or "—",
            "storageClass": str(item.get("storageClass") or "").strip() or "—",
            "timeCreated": str(item.get("timeCreated") or "").strip() or "—",
        }
        for item in items
    ]
    return _list_result(rows, _BUCKET_COLUMNS, "该项目下暂无存储桶", has_more)


def _run_list_instances(token: str, params: dict, data: dict) -> dict:
    project = _project_param(params, data)
    url = INSTANCES_URL.format(project=project)
    rows: list[dict] = []
    page_token = ""
    has_more = False
    for _ in range(_MAX_PAGES):
        query = {"maxResults": _PAGE_SIZE}
        if page_token:
            query["pageToken"] = page_token
        payload = _get_checked(f"{url}?{urlencode(query)}", token)
        items = payload.get("items")
        if isinstance(items, dict):
            for place, entry in items.items():
                if not isinstance(entry, dict):
                    continue
                instances = entry.get("instances")
                if not isinstance(instances, list):
                    continue
                for inst in instances:
                    if not isinstance(inst, dict):
                        continue
                    rows.append({
                        "name": str(inst.get("name") or "").strip() or "—",
                        "zone": _basename(inst.get("zone")) or _basename(place) or "—",
                        "status": str(inst.get("status") or "").strip() or "—",
                        "machineType": _basename(inst.get("machineType")) or "—",
                    })
        page_token = str(payload.get("nextPageToken") or "").strip()
        if not page_token:
            break
    else:
        has_more = True
    return _list_result(rows, _INSTANCE_COLUMNS, "该项目下暂无云主机实例", has_more)


def _run_list_service_accounts(token: str, params: dict, data: dict) -> dict:
    project = _project_param(params, data)
    url = SERVICE_ACCOUNTS_URL.format(project=project)
    items, has_more = _paged_list(url, token, {}, "accounts", "pageSize")
    rows = [
        {
            "email": str(item.get("email") or "").strip() or "—",
            "displayName": str(item.get("displayName") or "").strip() or "—",
            "disabled": "是" if item.get("disabled") else "否",
            "uniqueId": str(item.get("uniqueId") or "").strip() or "—",
        }
        for item in items
    ]
    return _list_result(rows, _SERVICE_ACCOUNT_COLUMNS, "该项目下暂无服务账号", has_more)


def capabilities(data: dict) -> dict:
    """报告当前服务账号**真正能用**的操作（只探一次项目列表）。

    - 字段本地拼不成服务账号、或换 token 时 Google 明确回「账号已删 / 签名不符」
      → 任何操作都跑不起来，直接隐藏；
    - 项目列表回 200 → 四个操作都放行（其余三个按各自 API 的实际 IAM 权限执行）；
    - 其余情况（401/403、网络异常、看不懂的状态码）→ **抛异常**，交给框架按
      「未知 → 全部可用」fail-open 兜底。绝不为了省事返回空列表：那会把一次网络抖动
      变成「操作凭空消失」。
    """
    try:
        sa = normalize_sa(data)
    except GoogleSAError:
        return {"available": [], "note": "服务账号字段不完整，无法执行操作"}

    try:
        status, payload, snippet = token_for(sa)
    except Exception as exc:  # noqa: BLE001 - 探测失败一律 fail-open
        raise RuntimeError(
            f"换取 access_token 失败（{type(exc).__name__}），无法判断操作可用性"
        ) from exc

    token = str(payload.get("access_token") or "").strip()
    if status != 200 or not token:
        kind, message = classify_token_error(status, payload, snippet)
        if kind == "invalid":
            return {"available": [], "note": message}
        raise RuntimeError(f"换取 access_token 未通过（HTTP {status}），无法判断操作可用性")

    try:
        _get_checked(f"{PROJECTS_URL}?{urlencode({'pageSize': 1})}", token)
    except _ApiFailure as exc:
        raise RuntimeError(
            f"项目列表探测返回 HTTP {exc.status}，无法判断操作可用性"
        ) from exc
    except _NetworkFailure as exc:
        raise RuntimeError(
            f"项目列表探测网络失败（{exc.kind}），无法判断操作可用性"
        ) from exc

    return {
        "available": list(_ALL_ACTIONS),
        "note": "项目列表可访问；其余操作按对应 API 的实际权限执行",
    }


def get_display_summary(data) -> str:
    """凭据列表里的简短展示：只取邮箱，绝不回显私钥。"""
    email = str((data or {}).get(DISPLAY_FIELD) or "").strip()
    return f"{NAME} | {email}" if email else NAME
