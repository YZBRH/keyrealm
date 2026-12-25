"""Firecrawl API Key 验证插件（plugins/api/ 类别下的独立子插件）。

自带完整的校验与展示逻辑，只复用框架层 backend.plugin_sdk 的通用工具；
复制本目录即可派生出新的服务插件。

- **account_info**：验证通过后 best-effort 查额度（`GET /v2/team/credit-usage`；v2 字段是
  camelCase，拿不到再退 v1 的 snake_case），展示**剩余额度**（单位 credits）；有 `planCredits`
  时一并给出使用率。查不到就不显示——不猜。
- **actions**：`scrape`（form）抓取网页并输出 markdown；`map`（list）列站内链接；
  `search`（list）列标题 / 链接 / 摘要。三者均为只读，按调用消耗额度。
- **端点一律用 v2**：官方已下线整套 v1（`/v1/*` 返回 410 `ENDPOINT_REMOVED`，
  提示改用 v2），故验证与三个操作都走 `/v2/...`；v2 的 `map.links` 是对象数组、
  `search.data` 是 `{web: [...]}` 信封。

参考文档：https://docs.firecrawl.dev/api-reference
参考文档：https://docs.firecrawl.dev/migrate-to-v2
参考文档：https://docs.firecrawl.dev/api-reference/endpoint/map
参考文档：https://docs.firecrawl.dev/api-reference/endpoint/search
"""
from __future__ import annotations

import logging

from backend.plugin_sdk import VerifyResult, body_snippet, guarded, make_client, safe_json

_log = logging.getLogger("plugin")

NAME = "Firecrawl"
DEFAULT_BASE_URL = "https://api.firecrawl.dev"


def _unconfirmed(status: int, snippet: str) -> VerifyResult:
    message = f"无法确认凭证状态 (HTTP {status})"
    if snippet:
        message = f"{message}: {snippet}"
    return VerifyResult(status="error", message=message)


_QUOTA_MARKERS = (
    "insufficient credit",
    "not enough credit",
    "out of credit",
    "credit limit",
    "quota exceeded",
    "exceeded your quota",
    "usage limit",
    "payment required",
    "billing",
)


def _quota_exhausted(status: int, snippet: str) -> bool:
    """402 或响应正文明确说额度 / 配额不足时，欠费不算凭据失效（见 PLUGIN_GUIDE）。"""
    if status == 402:
        return True
    if status not in (400, 403, 429):
        return False
    lowered = (snippet or "").lower()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


def _credits(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if 0 <= result < float("inf") else None


def _fetch_credit_usage(base_url: str, api_key: str) -> dict | None:
    """查剩余额度（best-effort，失败返回 None）。

    Firecrawl 两代 API 的路径与字段名不同：v2 是 ``remainingCredits`` / ``planCredits``
    （camelCase，现行接口），v1 是 ``remaining_credits`` / ``plan_credits``（snake_case，已下线）。
    先试 v2，再退 v1；都拿不到就返回 None——**不猜、不编**。
    """
    base = base_url.rstrip("/")
    for path in ("/v2/team/credit-usage", "/v1/team/credit-usage"):
        try:
            with make_client() as client:
                resp = client.get(
                    base + path,
                    headers={"Authorization": f"Bearer {api_key}"},
                )
        except Exception as exc:  # noqa: BLE001 - 余额只是附加信息，失败不影响验证结论
            _log.debug("Firecrawl 额度查询异常 %s: %s", path, type(exc).__name__)
            return None
        if resp.status_code != 200:
            _log.debug("Firecrawl 额度查询 %s → HTTP %s", path, resp.status_code)
            continue
        payload = safe_json(resp) or {}
        # 文档里 200 响应带 success=true；这里不强制该字段，只要 data 里能取到额度就算数
        if not isinstance(payload, dict) or payload.get("success") is False:
            _log.debug("Firecrawl 额度查询 %s → 响应异常: %s", path, body_snippet(resp))
            continue
        data = payload.get("data")
        if not isinstance(data, dict):
            continue
        remaining = data.get("remaining_credits", data.get("remainingCredits"))
        plan = data.get("plan_credits", data.get("planCredits"))
        remaining_f = _credits(remaining)
        if remaining_f is None:
            continue
        info: dict = {"balance": remaining_f, "currency": "credits"}
        plan_f = _credits(plan)
        if plan_f is not None and plan_f > 0:
            used = max(0.0, plan_f - remaining_f)
            info["usage_rate"] = round(min(1.0, used / plan_f), 6)
        return info
    return None


def _verify_firecrawl(base_url: str, api_key: str) -> VerifyResult:
    url = base_url.rstrip("/") + "/v2/scrape"
    with make_client() as client:
        resp = client.post(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"url": "https://example.com"},
        )
    status = resp.status_code
    payload = safe_json(resp)
    snippet = body_snippet(resp)
    if status == 200:
        if isinstance(payload, dict) and payload.get("success") and isinstance(payload.get("data"), dict):
            return VerifyResult(
                status="valid",
                message="凭证有效",
                account_info=_fetch_credit_usage(base_url, api_key),
            )
        return VerifyResult(status="error", message=f"响应异常: {snippet}")
    if _quota_exhausted(status, snippet):
        # 欠费 / 额度不足不是「凭证失效」：仍判有效，把原因与余额写进提示 / 附加信息。
        message = f"凭证有效，但账户欠费或无可用额度 (HTTP {status})"
        if snippet:
            message = f"{message}：{snippet}"
        return VerifyResult(
            status="valid",
            message=message,
            account_info=_fetch_credit_usage(base_url, api_key),
        )
    if status == 401:
        return VerifyResult(status="invalid", message=f"凭证无效 (HTTP {status})")
    if status == 403:
        # 走到这里说明 403 正文里没有额度 / 配额证据：裸 403 可能是 WAF / 代理拦截，
        # 有效 Key 也会命中，不能判无效。
        message = (
            "无法确认凭证状态 (HTTP 403)：有效 Key 也可能被 WAF/代理拦截，"
            "不能据此判定无效"
        )
        if snippet:
            message = f"{message}：{snippet}"
        return VerifyResult(status="error", message=message)
    return _unconfirmed(status, snippet)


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
    """验证 Firecrawl API Key 是否有效。"""
    data = data or {}

    api_key = (data.get("api_key") or "").strip()
    if not api_key:
        return VerifyResult(status="invalid", message="API Key 为空")

    base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL
    if not base_url:
        return VerifyResult(status="error", message=f"服务「{NAME}」需要填写 Base URL")

    return _verify_firecrawl(base_url, api_key)


# ── 可选操作：抓取网页 / 站点地图 / 搜索 ────────────────

def _as_limit(value, default: int, high: int) -> int:
    """条数兼容 int / 数字字符串；非法或越界时夹到 1..high。"""
    try:
        count = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(1, min(count, high))


def _post(base_url: str, api_key: str, path: str, body: dict):
    with make_client() as client:
        return client.post(
            base_url.rstrip("/") + path,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=body,
        )


def actions(data):
    """声明可用操作（凭据含 api_key 时提供抓取 / 站点地图 / 搜索）。"""
    data = data or {}
    if not (data.get("api_key") or "").strip():
        return []
    return [
        {
            "id": "scrape",
            "name": "抓取网页",
            "kind": "form",
            "group": "查看",
            "order": 10,
            "submit": "抓取",
            "description": "抓取单个网页并输出 markdown（每次调用消耗 Firecrawl 额度）",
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
            "order": 20,
            "submit": "获取",
            "description": "根据站点地图 / 爬取发现站内链接（每次调用消耗 Firecrawl 额度）",
            "fields": [
                {"key": "url", "label": "站点 URL", "type": "text",
                 "placeholder": "https://example.com", "required": True},
                {"key": "limit", "label": "最多链接数（1–100）", "type": "text", "default": "100"},
            ],
            "columns": [{"key": "url", "label": "URL", "mono": True}],
            "empty_text": "未发现链接",
        },
        {
            "id": "search",
            "name": "搜索",
            "kind": "list",
            "group": "查看",
            "order": 30,
            "submit": "搜索",
            "description": "搜索网页并列出标题 / 链接 / 摘要（每次调用消耗 Firecrawl 额度）",
            "fields": [
                {"key": "query", "label": "搜索词", "type": "text",
                 "placeholder": "例如：latest AI news", "required": True},
                {"key": "limit", "label": "结果条数（1–20）", "type": "text", "default": "10"},
            ],
            "columns": [
                {"key": "title", "label": "标题"},
                {"key": "url", "label": "URL", "mono": True},
                {"key": "description", "label": "摘要"},
            ],
            "empty_text": "没有搜索结果",
        },
    ]


def _scrape(base_url: str, api_key: str, target: str) -> dict:
    resp = _post(base_url, api_key, "/v2/scrape", {"url": target, "formats": ["markdown"]})
    if resp.status_code != 200:
        return {"ok": False, "error": f"抓取失败（HTTP {resp.status_code}）"}

    payload = safe_json(resp) or {}
    if not payload.get("success"):
        return {"ok": False, "error": "抓取失败：接口返回 success=false"}
    info = payload.get("data")
    info = info if isinstance(info, dict) else {}
    markdown = str(info.get("markdown", "")).strip()
    if not markdown:
        return {"ok": False, "error": "未取到 markdown 内容"}
    lines = [f"{target} 抓取成功，markdown 前 1500 字：", "", markdown[:1500]]
    return {"ok": True, "output": "\n".join(lines)}


def _map(base_url: str, api_key: str, target: str, limit: int) -> dict:
    resp = _post(base_url, api_key, "/v2/map", {"url": target, "limit": limit})
    if resp.status_code != 200:
        return {"ok": False, "error": f"获取站点地图失败（HTTP {resp.status_code}）"}

    payload = safe_json(resp) or {}
    if not payload.get("success"):
        return {"ok": False, "error": "获取站点地图失败：接口返回 success=false"}
    links = payload.get("links")
    links = links if isinstance(links, list) else []
    rows = []
    for link in links:
        url = link if isinstance(link, str) else (
            link.get("url") if isinstance(link, dict) else "")
        url = str(url or "").strip()
        if url:
            rows.append({"url": url})
    return {"ok": True, "rows": rows, "total": len(rows)}


def _search(base_url: str, api_key: str, query: str, limit: int) -> dict:
    resp = _post(base_url, api_key, "/v2/search", {"query": query, "limit": limit})
    if resp.status_code != 200:
        return {"ok": False, "error": f"搜索失败（HTTP {resp.status_code}）"}

    payload = safe_json(resp) or {}
    if not payload.get("success"):
        return {"ok": False, "error": "搜索失败：接口返回 success=false"}
    data = payload.get("data")
    if isinstance(data, dict):
        items = data.get("web")
    elif isinstance(data, list):
        items = data
    else:
        items = None
    items = items if isinstance(items, list) else []
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rows.append({
            "title": str(item.get("title") or ""),
            "url": str(item.get("url") or ""),
            "description": str(item.get("description") or ""),
        })
    return {"ok": True, "rows": rows, "total": len(rows)}


def run_action(action_id: str, params: dict, data: dict) -> dict:
    """执行操作：抓取 / 站点地图 / 搜索（只读，不回显 API Key）。"""
    data = data or {}
    params = params or {}
    try:
        api_key = (data.get("api_key") or "").strip()
        if not api_key:
            return {"ok": False, "error": "缺少 API Key"}
        base_url = (data.get("base_url") or "").strip() or DEFAULT_BASE_URL

        if action_id == "scrape":
            target = (params.get("url") or "").strip()
            if not target:
                return {"ok": False, "error": "请填写网页 URL"}
            return _scrape(base_url, api_key, target)

        if action_id == "map":
            target = (params.get("url") or "").strip()
            if not target:
                return {"ok": False, "error": "请填写站点 URL"}
            limit = _as_limit(params.get("limit"), 100, 100)
            return _map(base_url, api_key, target, limit)

        if action_id == "search":
            query = (params.get("query") or "").strip()
            if not query:
                return {"ok": False, "error": "请填写搜索词"}
            limit = _as_limit(params.get("limit"), 10, 20)
            return _search(base_url, api_key, query, limit)

        return {"ok": False, "error": "未知操作"}
    except Exception as exc:  # noqa: BLE001 - 操作边界兜底
        return {"ok": False, "error": f"执行异常：{type(exc).__name__}"}


def get_display_summary(data):
    """凭据列表中的简短展示文本。"""
    data = data or {}
    base_url = data.get("base_url") or DEFAULT_BASE_URL
    return f"{NAME} | {base_url}"
