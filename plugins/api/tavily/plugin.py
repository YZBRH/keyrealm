"""Tavily API Key 验证插件（plugins/api/ 类别下的独立子插件）。

自带完整的校验与展示逻辑，只复用框架层 backend.plugin_sdk 的通用工具；
复制本目录即可派生出新的服务插件。

- **account_info**：验证通过后 best-effort 查用量（`GET /usage`），展示套餐与使用率
  （`account.plan_usage / plan_limit`）。查不到就不显示——不猜。

参考文档：https://docs.tavily.com/documentation/api-reference/endpoint/search
参考文档：https://docs.tavily.com/documentation/api-reference/endpoint/extract
参考文档：https://docs.tavily.com/documentation/api-reference/endpoint/map
"""

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, make_client, safe_json

NAME = "Tavily"
DEFAULT_BASE_URL = "https://api.tavily.com"


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


def _fetch_usage(base_url: str, api_key: str) -> dict | None:
    """查用量（best-effort，失败返回 None）。

    响应里 ``key`` 是当前 Key 的用量、``account`` 是账号维度；这里用 ``account`` 的
    ``plan_usage / plan_limit`` 算使用率，并带上 ``current_plan``（套餐）。
    """
    try:
        with make_client() as client:
            resp = client.get(
                base_url.rstrip("/") + "/usage",
                headers={"Authorization": f"Bearer {api_key}"},
            )
        if resp.status_code != 200:
            return None
        payload = safe_json(resp) or {}
        if not isinstance(payload, dict):
            return None
        acct = payload.get("account")
        acct = acct if isinstance(acct, dict) else {}
        info: dict = {}
        plan = str(acct.get("current_plan") or "").strip()
        if plan:
            info["plan"] = plan
        try:
            used = float(acct.get("plan_usage"))
            limit = float(acct.get("plan_limit"))
        except (TypeError, ValueError):
            used = limit = 0.0
        if limit > 0:
            info["usage_rate"] = round(min(1.0, max(0.0, used / limit)), 6)
        return info or None
    except Exception:  # noqa: BLE001 - 用量只是附加信息，失败不影响验证结论
        return None


def _search_payload(payload) -> bool:
    """Tavily 搜索响应形状：JSON 对象且 ``results`` 为列表。"""
    return isinstance(payload, dict) and isinstance(payload.get("results"), list)


def _verify_tavily(base_url: str, api_key: str) -> VerifyResult:
    url = base_url.rstrip("/") + "/search"
    with make_client() as client:
        resp = client.post(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"query": "hello", "max_results": 1},
        )
    status = resp.status_code
    # 判定以 HTTP 状态优先：非 2xx 绝不判 valid（429 也不能证明凭据有效）。
    # 但 432/433 是上游「Key 已接受、额度用尽」的明确语义（与 Firecrawl 402 一致），
    # 凭据本身仍然有效，只把额度原因写进提示。
    if not (200 <= status < 300):
        if status == 432:
            return VerifyResult(
                status="valid",
                message="凭证有效，但计划额度已用尽（HTTP 432）；额度重置或升级套餐后即可正常调用",
            )
        if status == 433:
            return VerifyResult(
                status="valid",
                message="凭证有效，但 PAYGO 额度已用尽（HTTP 433）；充值或调整用量上限后即可正常调用",
            )
        if status == 401:
            return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
        # 裸 403 没有业务码 / JSON 证据：有效 Key 也可能被 WAF / 代理拦截，不能判无效。
        if status == 403:
            message = (
                "无法确认凭证状态 (HTTP 403)：有效 Key 也可能被 WAF/代理拦截，"
                "不能据此判定无效"
            )
            snippet = body_snippet(resp)
            if snippet:
                message = f"{message}：{snippet}"
            return VerifyResult(status="error", message=message)
        return _unconfirmed(status, body_snippet(resp))

    payload = safe_json(resp)
    if not _search_payload(payload):
        return VerifyResult(
            status="error",
            message=f"响应不是预期的 JSON 结构（HTTP {status}），无法确认凭证状态",
        )
    return VerifyResult(
        status="valid",
        message="凭证有效",
        account_info=_fetch_usage(base_url, api_key),
    )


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
    """验证 Tavily API Key 是否有效。"""
    data = data or {}

    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return VerifyResult(status="error", message=f"服务「{NAME}」需要填写 Base URL")

    return _verify_tavily(base_url, api_key)


# ── 可选操作：搜索 / 网页抽取 / 站点地图 ────────────────

def _as_count(value, default: int = 5, low: int = 1, high: int = 20) -> int:
    """条数兼容 int / 数字字符串；非法或越界时回落默认值。"""
    try:
        count = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(count, high))


def _as_depth(value, default: int = 1, high: int = 5) -> int:
    """站点地图深度：1–5；非法时回落默认值。"""
    try:
        depth = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(1, min(depth, high))


def _post(base_url: str, api_key: str, path: str, body: dict):
    with make_client() as client:
        return client.post(
            base_url.rstrip("/") + path,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=body,
        )


def actions(data):
    """声明可用操作（凭据含 api_key 时提供搜索 / 抽取 / 站点地图）。"""
    data = data or {}
    if not (data.get("api_key") or "").strip():
        return []
    return [
        {
            "id": "search",
            "name": "执行搜索",
            "kind": "form",
            "group": "查看",
            "order": 10,
            "submit": "搜索",
            "description": "搜索网页并列出标题 / 链接 / 摘要（每次调用消耗 Tavily 额度）",
            "fields": [
                {"key": "query", "label": "搜索词", "type": "text",
                 "placeholder": "例如：latest AI news", "required": True},
                {"key": "max_results", "label": "结果条数（1–20）", "type": "text", "default": "5"},
            ],
        },
        {
            "id": "extract",
            "name": "网页抽取",
            "kind": "form",
            "group": "查看",
            "order": 20,
            "submit": "抽取",
            "description": "抽取单个网页的正文内容（每次调用消耗 Tavily 额度）",
            "fields": [
                {"key": "url", "label": "网页 URL", "type": "text",
                 "placeholder": "https://example.com", "required": True},
            ],
        },
        {
            "id": "map",
            "name": "站点地图",
            "kind": "list",
            "group": "查看",
            "order": 30,
            "submit": "获取",
            "description": "从站点根地址发现页面链接（每次调用消耗 Tavily 额度）",
            "fields": [
                {"key": "url", "label": "站点 URL", "type": "text",
                 "placeholder": "https://docs.example.com", "required": True},
                {"key": "max_depth", "label": "最大深度（1–5，可留空）", "type": "text", "default": ""},
            ],
            "columns": [{"key": "url", "label": "URL", "mono": True}],
            "empty_text": "未发现页面链接",
        },
    ]


def _search(base_url: str, api_key: str, query: str, max_results: int) -> dict:
    resp = _post(base_url, api_key, "/search",
                 {"query": query, "max_results": max_results})
    if not (200 <= resp.status_code < 300):
        return {"ok": False, "error": f"搜索失败（HTTP {resp.status_code}）"}

    payload = safe_json(resp)
    if not _search_payload(payload):
        return {"ok": False,
                "error": f"搜索失败：响应不是预期的 JSON 结构（HTTP {resp.status_code}）"}
    results = payload.get("results")
    results = results if isinstance(results, list) else []
    lines = [f"「{query}」共返回 {len(results)} 条结果：", ""]
    for index, item in enumerate(results, 1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip() or "(无标题)"
        url = str(item.get("url", "")).strip()
        content = " ".join(str(item.get("content", "")).split())[:200]
        lines.append(f"{index}. {title}")
        if url:
            lines.append(f"   {url}")
        if content:
            lines.append(f"   {content}")
    return {"ok": True, "output": "\n".join(lines)}


def _extract(base_url: str, api_key: str, target: str) -> dict:
    resp = _post(base_url, api_key, "/extract", {"urls": [target]})
    if not (200 <= resp.status_code < 300):
        return {"ok": False, "error": f"抽取失败（HTTP {resp.status_code}）"}

    payload = safe_json(resp)
    if not (isinstance(payload, dict) and (
            isinstance(payload.get("results"), list)
            or isinstance(payload.get("failed_results"), list))):
        return {"ok": False,
                "error": f"抽取失败：响应不是预期的 JSON 结构（HTTP {resp.status_code}）"}
    results = payload.get("results")
    results = results if isinstance(results, list) else []
    failed = payload.get("failed_results")
    failed = failed if isinstance(failed, list) else []

    lines = []
    for index, item in enumerate(results, 1):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or target).strip()
        raw = str(item.get("raw_content") or "").strip()
        lines.append(f"{index}. {url}")
        if raw:
            lines.append(raw[:1500])
        lines.append("")
    if not results:
        if failed:
            first = failed[0] if isinstance(failed[0], dict) else {}
            reason = str(first.get("error") or "抽取失败").strip()
            return {"ok": False, "error": f"抽取失败：{reason}"}
        return {"ok": True, "output": "未取到抽取内容"}
    if failed:
        lines.append("以下 URL 抽取失败：")
        for item in failed:
            if isinstance(item, dict):
                url = str(item.get("url") or "").strip()
                reason = str(item.get("error") or "").strip()
                lines.append(f"- {url} {reason}".rstrip())
    return {"ok": True, "output": "\n".join(lines).rstrip()}


def _map(base_url: str, api_key: str, target: str, max_depth) -> dict:
    body = {"url": target}
    if max_depth is not None and str(max_depth).strip():
        body["max_depth"] = _as_depth(max_depth)
    resp = _post(base_url, api_key, "/map", body)
    if not (200 <= resp.status_code < 300):
        return {"ok": False, "error": f"获取站点地图失败（HTTP {resp.status_code}）"}

    payload = safe_json(resp)
    if not (isinstance(payload, dict) and isinstance(payload.get("results"), list)):
        return {"ok": False,
                "error": f"获取站点地图失败：响应不是预期的 JSON 结构（HTTP {resp.status_code}）"}
    results = payload.get("results")
    results = results if isinstance(results, list) else []
    rows = []
    for item in results:
        url = item if isinstance(item, str) else (
            item.get("url") if isinstance(item, dict) else "")
        url = str(url or "").strip()
        if url:
            rows.append({"url": url})
    return {"ok": True, "rows": rows, "total": len(rows)}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：搜索 / 网页抽取 / 站点地图（只读，不回显 API Key）。"""
    data = data or {}
    params = params or {}
    try:
        api_key = (data.get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "error": "缺少 API Key"}
        base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL

        if action_id == "search":
            query = (params.get("query") or "").strip()
            if not query:
                return {"ok": False, "error": "请填写搜索词"}
            max_results = _as_count(params.get("max_results"), 5, 1, 20)
            return _search(base_url, api_key, query, max_results)

        if action_id == "extract":
            target = (params.get("url") or "").strip()
            if not target:
                return {"ok": False, "error": "请填写网页 URL"}
            return _extract(base_url, api_key, target)

        if action_id == "map":
            target = (params.get("url") or "").strip()
            if not target:
                return {"ok": False, "error": "请填写站点 URL"}
            return _map(base_url, api_key, target, params.get("max_depth"))

        return {"ok": False, "error": "未知操作"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def get_display_summary(data):
    """凭据列表中的简短展示文本。"""
    data = data or {}
    base_url = data.get("base_url") or DEFAULT_BASE_URL
    return f"{NAME} | {base_url}"
