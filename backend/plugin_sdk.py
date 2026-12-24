"""插件 SDK：框架向插件暴露的**唯一**接口层。

提供：结果类型 `VerifyResult`；日志 `log`/`log_debug`；代理 `proxy` 与客户端 `make_client`；
TLS 策略 `tls_version()` / `tls_verify()` 与 `ssl_context()`（版本 `auto`/`1.0`/`1.1`/`1.2`/`1.3`；
**证书校验默认关闭**、凭据保留键 `_tls_verify="on"` 可开启；`make_client` 自动应用，
**走裸 TCP 的插件**（如邮箱的 smtplib / imaplib）用 `ssl_context()` 复用同一策略）；
`make_client()` 返回**进程内共享**的 httpx 客户端租约（同样的键复用同一条连接池，批量验证
不再反复做 TCP+TLS 握手；`VAULT_HTTP_POOL=0` 可退回每次新建，见 `make_client` 文档）；
响应解析 `safe_json`/`body_snippet`；异常兜底 `guarded`；超时 `TIMEOUT`（默认值）与
`timeout()`（实际生效值，读 `VAULT_TIMEOUT`）；写/列表辅助 `download_to_file`/`first_list`；
脱敏 `mask_secret`（写日志/提示时用，**不要自己切字符串**）。

**插件只允许 `import backend.plugin_sdk`，不得 import backend 的其它模块** —— 本模块是框架
与插件之间唯一被承诺稳定的边界，backend 内部实现可自由重构而不影响插件。

本模块是**叶子模块**：只依赖标准库，不 import 任何 backend 模块——自包含、可单独
拷出去用，也不会与 backend 内部形成循环依赖。httpx 与 TLS 传输类延迟到
``make_client()`` 时才导入（见 ``backend/http_transport.py``），保证不发请求的
命令不必为它付启动时间。

插件需实现的接口（标「可选」的未实现即视为不支持，框架侧在 `backend/plugin_base.py` 做
鸭子类型适配，签名对不上也不报错）：

============================== =================================================
`verify(data) -> VerifyResult`  **必选**：验证凭据 → valid / restricted / invalid / error
`validate(data) -> list`        可选：字段错误列表（空 = 通过）
`get_display_summary(data)`     可选：凭据列表中的简短展示文本
`actions(data) -> list`         可选：声明可用操作
`run_action(id, params, data)`  可选：执行操作 → `{"ok", "output", "error"}`
`capabilities(data) -> dict`    可选：报告当前凭据**真正能用**的操作（fail-open）
`list_models(data, force)`      可选：可用模型名列表（force=用户手动刷新，穿透清单缓存）
`stream_action(...)`            可选：流式执行操作（回报进度、支持取消）
`quota_probe(data) -> dict`     可选：未查到余额 / 套餐时的欠费探测
============================== =================================================
"""
from __future__ import annotations

import atexit
import logging
import os
import re
import ssl
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional


# 连接阶段脱敏诊断存放点：由 http_transport.TlsPolicyTransport 在捕获连接异常时
# 挂到异常对象上，guarded / call_verify 再带入 VerifyResult.diagnostics，最终落到
# status_detail，避免只有服务端日志能看见失败阶段。
CONNECT_DIAGNOSTIC_ATTR = "_vault_connect_diagnostic"
_CONNECT_DIAGNOSTIC_KEYS = (
    "stage", "tls", "verify", "proxy", "chain", "runtime",
    "initial_stage", "initial_tls",
)


@dataclass
class VerifyResult:
    """插件验证结果（框架与插件共用的权威定义）"""

    status: str  # valid / restricted（有效但受限）/ invalid / error
    message: str = ""
    account_info: Optional[dict] = None
    diagnostics: Optional[dict] = None

    def to_dict(self) -> dict:
        data = {
            "status": self.status,
            "message": self.message,
            "account_info": self.account_info,
        }
        if self.diagnostics:
            data["diagnostics"] = dict(self.diagnostics)
        return data


def get_connect_diagnostic(exc: BaseException) -> Optional[dict]:
    """取连接异常上的脱敏诊断摘要（白名单字段，防止偶然带出请求或凭据）。"""
    raw = getattr(exc, CONNECT_DIAGNOSTIC_ATTR, None)
    if not isinstance(raw, dict):
        return None
    out = {key: str(raw[key]) for key in _CONNECT_DIAGNOSTIC_KEYS if key in raw}
    return out or None


# 请求超时（秒）—— 模块默认值；实际生效值走 timeout()
TIMEOUT = 20.0


def timeout(fallback: float = TIMEOUT) -> float:
    """实际使用的超时秒数：``VAULT_TIMEOUT`` > ``fallback``。

    ``VAULT_TIMEOUT`` 每个请求现读，改完即时生效、无需重启；缺失或非法时用 ``fallback``。
    ``fallback`` 供类别层复用（邮箱类默认 15 秒：``def timeout(): return sdk.timeout(15.0)``）。
    """
    raw = os.environ.get("VAULT_TIMEOUT")
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return fallback


# 响应正文截断长度，用于错误消息
_BODY_LIMIT = 240


_logger = logging.getLogger("plugin")


def log(message: str) -> None:
    """插件日志 → 应用统一日志（根 logger 落盘到 data/logs/keyrealm.log）。

    不要用 print(..., file=sys.stderr)：打包成 GUI 程序后没有 stdio，
    输出会被静默丢弃（在 windowed 模式下写 stderr 甚至直接抛异常），
    结果就是插件的告警与异常在系统日志里完全不可见。
    """
    _logger.info("%s", message)


def log_debug(message: str) -> None:
    """DEBUG 级日志：只在日志级别调到 DEBUG 时才落盘。

    用于「对排查有用、但不该展示给用户」的细节（例如权限探测逐项失败的原始码），
    避免把这些说明塞进前端提示里。
    """
    _logger.debug("%s", message)


def mask_secret(value: str) -> str:
    """脱敏展示一个敏感值（保留首尾少量字符，如 ``sk-123…abcd``）。

    **写日志、拼用户可见提示时一律用它，不要自己切字符串** ——
    手写的 ``api_key[:8]`` 会把密钥片段写进日志文件与凭据的 ``status_detail``，
    与框架在 ``plugin_manager`` 出口做的净化不是一个通道，净化拦不住。

    空值返回空串；过短的值只保留首 2 位（见 `backend/crypto.py` 的权威实现）。
    """
    # 懒加载：本模块承诺「叶子模块」（只依赖标准库 + httpx），
    # 所以在函数内 import 框架模块，保住这条不变量。
    from backend.crypto import mask_secret as _impl

    return _impl(value or "")


# ── 请求封装 ─────────────────────────────────────────────

def _ensure_proxy_not_direct() -> None:
    """匿名模式下，插件在拿到「无代理」结果时直接失败，避免绕过入口检查。"""
    try:
        from . import anonymous
        enabled = anonymous.enabled()
    except Exception:  # noqa: BLE001 - DB 未就绪时按未开启处理
        enabled = False
    if enabled:
        raise RuntimeError("匿名模式已开启：拒绝直连请求")


def proxy() -> Optional[str]:
    """本次请求使用的代理。

    优先取**框架按调用注入**的覆盖值（``vault_proxy_ctx``）——批量验证时每条凭据各一份、
    线程隔离，所以「不同凭据走不同代理」不会互相踩；没有覆盖时回退环境变量：
    ``VAULT_PROXY``（应用设置写入）> 标准代理变量。

    覆盖值为 ``DIRECT`` 表示该凭据选了「直连」，此时**压过**上面所有环境变量；
    匿名模式下「实际会直连」的结果会被直接拒绝（抛 ``RuntimeError``）。
    """
    ctx = sys.modules.get("vault_proxy_ctx")
    if ctx is not None:
        value = ctx.current()
        if value is not ctx.UNSET:
            if value is ctx.DIRECT:
                _ensure_proxy_not_direct()
                return None
            return value
    for key in ("VAULT_PROXY", "ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy"):
        value = os.environ.get(key)
        if value:
            return value
    _ensure_proxy_not_direct()
    return None


# ── TLS 版本策略（框架级） ────────────────────────────────

# 固定版本 → ssl.TLSVersion
_PINNED_VERSIONS = {
    "1.0": ssl.TLSVersion.TLSv1,
    "1.1": ssl.TLSVersion.TLSv1_1,
    "1.2": ssl.TLSVersion.TLSv1_2,
    "1.3": ssl.TLSVersion.TLSv1_3,
}
_VALID_MODES = ("auto", *_PINNED_VERSIONS)

# 「旧版」两个固定档：固定它们时要**一并放宽 OpenSSL 安全级别**，否则老服务器提供的
# 套件（如 AES256-SHA）在默认 SECLEVEL=2 下被挡掉，服务端回 sslv3 alert handshake
# failure——「固定成 1.1 却仍然握手失败」，等于这个档位形同虚设。
_LEGACY_PINS = ("1.0", "1.1")

# OpenSSL 3 起不再默认允许「对端不支持 RFC 5746 安全重协商」的握手，于是**任何会改写
# ServerHello 的前置中间设备**（企业网关、部分代理客户端）都会让握手死在
# `UNSAFE_LEGACY_RENEGOTIATION_DISABLED`。这里恢复 OpenSSL 1.1 的默认行为——只放宽
# 「允许连接」，**不**开 `ALLOW_UNSAFE_LEGACY_RENEGOTIATION`（那才是 CVE-2009-3555 那一类）。
# `getattr` 兜底：旧版 Python（<3.12）没有这个常量，0x4 是 OpenSSL 里的同一个位。
_OP_LEGACY_SERVER_CONNECT = getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x00000004)


def tls_version() -> str:
    """本次请求的 TLS 版本策略：``auto``（默认）/ ``1.0`` / ``1.1`` / ``1.2`` / ``1.3``。

    顺序：按调用注入（``vault_tls_ctx``）> 环境变量 ``VAULT_TLS`` > ``auto``。
    ``auto`` = 先按标准协商，仅当连接阶段握手失败才回退 TLS 1.2 重试一次；固定版本 = 锁死范围。
    """
    ctx = sys.modules.get("vault_tls_ctx")
    if ctx is not None:
        value = ctx.current()
        if value is not ctx.UNSET:
            return str(value)
    raw = os.environ.get("VAULT_TLS")
    if raw:
        text = raw.strip().lower()
        if text in _VALID_MODES:
            return text
    return "auto"


def tls_verify() -> bool:
    """本次请求是否校验 TLS 证书。**默认不校验**（``False``）。

    Keyrealm 的验证目标常是自签证书的自建站（LLM 中转、内网服务），默认校验会让
    这类站点一律 ``ConnectError (CERTIFICATE_VERIFY_FAILED)``，验证根本做不了——
    故默认关闭；想开标准校验的凭据在「证书校验」里选「开启」（保留键 ``_tls_verify="on"``）。

    顺序：按调用注入（``vault_tls_ctx``）> 环境变量 ``VAULT_TLS_VERIFY``（``on`` = 校验）>
    默认不校验。与 TLS **版本**策略（``tls_version()``）互相独立，可组合生效。
    """
    ctx = sys.modules.get("vault_tls_ctx")
    if ctx is not None:
        value = ctx.current_verify()
        if value is not ctx.UNSET:
            return str(value).strip().lower() == "on"
    raw = os.environ.get("VAULT_TLS_VERIFY", "")
    return raw.strip().lower() == "on"


def _ssl_context(pinned: Optional[str], verify, *, legacy: bool = True) -> ssl.SSLContext:
    """按策略建 SSL 上下文：``pinned`` 为空 = auto；``verify=False`` 关证书校验。

    ``legacy`` 只在需要兼容会改写 ServerHello 的中间设备时才开启：自动模式主路径
    保持与普通 httpx 默认上下文一致，避免兼容选项反被部分代理/网关重置连接；显式
    固定版本及标准库插件仍默认开启以保留既有兼容行为。
    """
    context = ssl.create_default_context()
    if verify is False:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if pinned in _PINNED_VERSIONS:
        context.minimum_version = context.maximum_version = _PINNED_VERSIONS[pinned]
        if pinned in _LEGACY_PINS:
            try:
                context.set_ciphers("DEFAULT@SECLEVEL=0")
            except ssl.SSLError:
                pass   # 个别 OpenSSL 不认 @SECLEVEL 语法：保持默认密码表即可
    if legacy:
        context.options |= _OP_LEGACY_SERVER_CONNECT
    return context


def _is_legacy_renegotiation_failure(exc: BaseException) -> bool:
    """异常链是否明确为”对端不支持 RFC 5746 安全重协商”。"""
    return any(
        isinstance(item, ssl.SSLError)
        and "UNSAFE_LEGACY_RENEGOTIATION_DISABLED" in str(item)
        for item in _exception_chain(exc)
    )


def _is_tls_failure(exc: BaseException) -> bool:
    """异常链里是否为连接阶段的 TLS 失败（证书校验失败不算）。"""
    seen: set[int] = set()
    chain: list[BaseException] = []
    node: Optional[BaseException] = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        chain.append(node)
        node = node.__cause__ or node.__context__
    if any(isinstance(item, ssl.SSLCertVerificationError) for item in chain):
        return False
    return any(isinstance(item, (ssl.SSLError, ConnectionResetError)) for item in chain)


def _exception_chain(exc: BaseException, limit: int = 8) -> list[BaseException]:
    """按 cause/context 展开异常链（有环保护、长度上限）。"""
    seen: set[int] = set()
    chain: list[BaseException] = []
    node: Optional[BaseException] = exc
    while node is not None and id(node) not in seen and len(chain) < limit:
        seen.add(id(node))
        chain.append(node)
        node = node.__cause__ or node.__context__
    return chain


def _redact_log_text(text: str) -> str:
    """脱敏异常文本中的 URL 凭据、常见鉴权头与查询参数密钥。"""
    text = re.sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@", r"\1***@", text)
    text = re.sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 ***", text)
    text = re.sub(
        r"(?i)\b(authorization|proxy-authorization|x-api-key|api-key)\s*[:=]\s*[^\s,;]+",
        r"\1: ***", text)
    text = re.sub(
        r"(?i)([?&](?:api[_-]?key|key|token|access_token|secret|password)=)[^&#\s]+",
        r"\1***", text)
    return text


def _chain_text(exc: BaseException, limit: int = 4) -> str:
    """异常链压成一行，供日志定位（区分 RST / 证书 / 超时；敏感片段已脱敏）。"""
    parts = []
    for node in _exception_chain(exc, limit):
        message = " ".join(_redact_log_text(str(node)).split())[:120]
        parts.append(f"{type(node).__name__}: {message}")
    return " <- ".join(parts)


# TLS 传输层（需要 httpx）在 backend/http_transport.py，由 make_client() 延迟导入。


# ── 进程内 httpx 客户端池 ────────────────────────────────
#
# 插件普遍写成 ``with make_client() as client:``：每次进入都新建 httpx.Client，退出即
# 关闭 —— 批量验证同一主机的几十把 Key 就是几十次 TCP+TLS 握手。这里把「建客户端」
# 换成「借客户端」：同样的配置（代理 / TLS / verify / 重定向 / 超时）复用同一个
# httpx.Client，连接池里的 keep-alive 连接因此跨操作存活。
#
# 线程安全：httpx.Client 本身可并发使用（插件已有跨线程共享 client 的用法）；
# 池字典只在自己的锁内读写，**建客户端放在锁外**（TLS 上下文构建可能慢），
# 竞态下多建的客户端会在锁外关掉。淘汰/关闭一律在锁外做，避免持锁时阻塞网络收尾。
#
# 失效策略：代理、TLS 版本等环境一变，键就不同，天然拿到新客户端，不做显式失效。

_POOL_LIMIT = 32            # 池内最多保留的客户端数（超出时淘汰最久未用的空闲项）
_POOL_IDLE_SECONDS = 300.0  # 空闲超过该秒数的客户端在下次借用时清掉


class _PoolEntry:
    __slots__ = ("client", "refs", "last_used")

    def __init__(self, client):
        self.client = client
        self.refs = 0                    # 当前活跃租约数；>0 时绝不淘汰/关闭
        self.last_used = time.monotonic()


_pool: dict[tuple, _PoolEntry] = {}
_pool_lock = threading.Lock()


def _close_clients(clients) -> None:
    """在锁外关闭一批客户端；单个关闭失败不影响其余项。"""
    for client in clients:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 收尾路径，绝不能抛出
            pass


def _collect_expired_locked(now: float, sink: list) -> None:
    """（持锁调用）把空闲超时的客户端摘出池并放进 sink，调用方在锁外关闭。"""
    for key, entry in list(_pool.items()):
        if entry.refs == 0 and now - entry.last_used >= _POOL_IDLE_SECONDS:
            sink.append(_pool.pop(key).client)


def _evict_overflow_locked(sink: list) -> None:
    """（持锁调用）池超上限时，按最久未用淘汰空闲项；在用的一律不动。"""
    overflow = len(_pool) - _POOL_LIMIT
    if overflow <= 0:
        return
    idle = sorted(
        ((entry.last_used, key) for key, entry in _pool.items() if entry.refs == 0),
        key=lambda item: item[0],
    )
    for _, key in idle[:overflow]:
        sink.append(_pool.pop(key).client)


def _pool_acquire(key: tuple, factory) -> object:
    """借一个底层客户端（或新建并放入池）。返回的客户端 refs 已 +1。"""
    now = time.monotonic()
    stale: list = []
    with _pool_lock:
        entry = _pool.get(key)
        if entry is not None:
            entry.refs += 1
            entry.last_used = now
            _collect_expired_locked(now, stale)
            client = entry.client
        else:
            client = None
    if client is not None:
        _close_clients(stale)
        return client

    # 建客户端放锁外：TLS 上下文构建 / 导入的开销不阻塞其他线程借还。
    created = factory()
    with _pool_lock:
        entry = _pool.get(key)
        if entry is not None:
            # 并发下别的线程先建好了：用它的，自己建的稍后在锁外关掉。
            entry.refs += 1
            entry.last_used = time.monotonic()
            stale.append(created)
            client = entry.client
        else:
            entry = _PoolEntry(created)
            _pool[key] = entry
            entry.refs = 1
            client = created
            _evict_overflow_locked(stale)
    _close_clients(stale)
    return client


def _pool_release(key: tuple) -> None:
    """归还一个租约（不关闭底层客户端，留给后续请求复用）。"""
    with _pool_lock:
        entry = _pool.get(key)
        if entry is None:
            return
        if entry.refs > 0:
            entry.refs -= 1
        entry.last_used = time.monotonic()


def _pool_close_all() -> None:
    """进程退出时统一关闭池内客户端（atexit 注册）。"""
    with _pool_lock:
        clients = [entry.client for entry in _pool.values()]
        _pool.clear()
    _close_clients(clients)


atexit.register(_pool_close_all)


def _pool_enabled() -> bool:
    """池默认开启；``VAULT_HTTP_POOL=0``（或 off/false/no）退回「每次新建」。"""
    return os.environ.get("VAULT_HTTP_POOL", "").strip().lower() not in (
        "0", "off", "false", "no")


class _ClientLease:
    """``make_client()`` 返回的租约包装：对插件透明的 httpx 客户端外壳。

    - ``with make_client() as client:`` 进入返回**同一个底层客户端**（池内共享），
      退出只归还租约、不关闭 —— 连接因此能跨操作复用；
    - ``get``/``post``/``request``/``stream``/``send``/… 全部委托给底层客户端
      （属性经 ``__getattr__`` 转发）；
    - ``close()`` 只释放本租约，绝不关闭底层客户端（它归池管理）。重复 ``close`` 安全。
    """

    __slots__ = ("_client", "_key", "_released")

    def __init__(self, client, key=None):
        self._client = client
        self._key = key
        self._released = False

    @property
    def client(self):
        """底层 httpx.Client（一般无需直接触碰；留作调试/特殊场景）。"""
        return self._client

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self) -> None:
        if self._released:
            return
        self._released = True
        _pool_release(self._key)

    def __getattr__(self, name):
        # 只会在常规属性（slots）找不到时触发，即 get/post/stream/send/headers 等。
        return getattr(self._client, name)

    def __repr__(self) -> str:
        return f"<ClientLease key={self._key!r} released={self._released}>"


def make_client(follow_redirects: bool = True,
                request_timeout: Optional[float] = None,
                verify: Optional[bool] = None):
    """借一个 httpx 客户端（自动带上代理、超时与 TLS 策略），返回租约包装。

    ``request_timeout`` 为空时用全局超时 ``timeout()``。
    ``verify`` 控制**证书校验**：``None``（默认）按「证书校验」设置解析——
    凭据 ``_tls_verify`` > 插件/类别预设 > 全局，**默认不校验**（自签内网自建直接能连）；
    显式传 ``False`` / ``True`` 则强制关闭 / 开启（不受上述设置影响）。

    行为对插件透明：照旧 ``with make_client() as client:`` 使用即可。同配置（代理 /
    TLS 版本 / verify / 重定向 / 超时）复用同一个底层客户端与连接池；退出 ``with``
    不会关闭它，因此批量验证同一主机时不必反复 TCP+TLS 握手。``client.close()``
    只释放本次租约。需要「每次全新客户端」时设 ``VAULT_HTTP_POOL=0``。
    """
    # httpx 与 TLS 传输类按需导入：本函数的调用方必然是发请求的插件，此时多付一次
    # 约 35ms 的导入是值得的；而 status / list 这类命令完全不会走到这里。
    import httpx
    from .http_transport import TlsPolicyTransport

    # 每项都解析成**值**再入键：环境（代理 / TLS / 超时）一变，键就不同，天然新建。
    # proxy() 在匿名模式下会拒绝直连（抛 RuntimeError），保持与改前一致的失败语义。
    resolved_proxy = proxy()
    tls_mode = tls_version()
    if verify is None:
        verify = tls_verify()
    verify_flag = bool(verify)
    resolved_timeout = timeout() if request_timeout is None else request_timeout
    key = (resolved_proxy, tls_mode, verify_flag, follow_redirects, resolved_timeout)

    def _create():
        transport = TlsPolicyTransport(
            tls_mode=tls_mode,
            verify=verify_flag,
            proxy=resolved_proxy,
        )
        return httpx.Client(
            timeout=resolved_timeout,
            follow_redirects=follow_redirects,
            transport=transport,
        )

    if not _pool_enabled():
        # 逃生舱：退回「每次新建、退出即关」的旧行为（排障 / 对照基线用）。
        return _DirectClient(_create())
    return _ClientLease(_pool_acquire(key, _create), key)


class _DirectClient(_ClientLease):
    """池关闭时的直通包装：``close()`` 真的关闭底层客户端（旧行为）。"""

    __slots__ = ()

    def close(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            self._client.close()
        except Exception:  # noqa: BLE001 - 收尾路径，绝不能抛出
            pass


def ssl_context(verify: Optional[bool] = None) -> ssl.SSLContext:
    """按当前 TLS 版本策略（``tls_version()``）建一个 SSL 上下文。

    给**不走 httpx** 的插件复用同一套策略：它们用不了 ``make_client()``，但可以拿本函数
    拿到「按 凭据 > 插件预设 > 类别预设 > 全局默认 解析出的 TLS 版本」建好的上下文。
    典型是邮箱——标准库 ``smtplib`` / ``imaplib`` 走裸 TCP，只认一个 ``ssl_context``。

    ``verify`` 控制**证书校验**：``None``（默认）按「证书校验」设置解析（同
    ``make_client`` 的 ``_tls_verify`` 链），**默认不校验**；显式传 ``False`` / ``True``
    则强制关闭 / 开启。语义同 ``make_client(verify=...)``。

    与 ``auto`` 的差别：``auto``（默认）就是「按标准协商（≥TLS 1.2）、**不降级**」——
    要连只开 TLS 1.0/1.1 的老服务器，把「TLS 版本」固定成 ``1.0`` / ``1.1``（该档位会自动
    放宽 OpenSSL 安全级别，否则旧套件协商不出来）。
    """
    mode = tls_version()
    pinned = mode if mode in _PINNED_VERSIONS else None
    if verify is None:
        verify = tls_verify()
    return _ssl_context(pinned, verify=bool(verify))


def safe_json(response: httpx.Response) -> Optional[dict]:
    """响应体解析为 dict；不是 JSON 或顶层非 dict 时返回 None。"""
    try:
        data = response.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def json_any(response: httpx.Response) -> Any:
    """响应体解析为任意顶层 JSON 值（对象 / 数组 / 字符串等）；非 JSON 返回 None。"""
    try:
        return response.json()
    except Exception:
        return None


def body_snippet(response: httpx.Response) -> str:
    """响应正文压成一行并截断，用于把上游的原始报错带进提示里。"""
    try:
        text = response.text or ""
    except Exception:
        return ""
    return " ".join(text.split())[:_BODY_LIMIT]


def guarded(fn):
    """装饰器：兜底 verify/validate 未预期异常 → error 结果，保证不抛出。

    异常消息只暴露异常类型名，避免把 URL（部分服务密钥在 query 中）
    或响应正文带进错误提示。
    """

    def wrapper(*args, **kwargs):
        # 只在真的要兜异常时才导入 httpx（纯本地命令 / 不出网的插件用不到）。
        import httpx

        try:
            return fn(*args, **kwargs)
        except httpx.TimeoutException as exc:
            return VerifyResult(status="error", message=f"请求超时（{int(timeout())} 秒）",
                                diagnostics=get_connect_diagnostic(exc))
        except httpx.HTTPError as exc:
            log(f"verify 网络异常: {type(exc).__name__}")
            return VerifyResult(status="error", message=f"网络请求失败（{type(exc).__name__}）",
                                diagnostics=get_connect_diagnostic(exc))
        except Exception as exc:  # noqa: BLE001 - 插件边界，必须兜底
            log(f"verify 未预期异常: {type(exc).__name__}")
            return VerifyResult(status="error", message=f"插件执行异常（{type(exc).__name__}）",
                                diagnostics=get_connect_diagnostic(exc))

    wrapper.__name__ = getattr(fn, "__name__", "wrapper")
    wrapper.__doc__ = getattr(fn, "__doc__", None)
    return wrapper


# ── 写操作 / 列表类操作的通用辅助 ────────────────────────

def download_to_file(response: httpx.Response, path: str) -> tuple[bool, str]:
    """把**已打开的流式响应**写进 ``path``，返回 ``(ok, message)``。

    配合「另存为」的用法（路径由前端选好、经 ``params`` 传进来）::

        with make_client() as client:
            with client.stream("GET", url, headers=headers) as resp:
                ok, message = download_to_file(resp, params.get("path"))

    两个刻意的设计：

    - **原子落盘**：先写同目录的 ``.part`` 再 ``os.replace``。中途断流只会留下一个 ``.part``，
      不会出现「名字正常、内容截断」的半成品被误当成下载成功。
    - **非 200 直接失败、不碰磁盘**：调用方拿到 False 就能如实报错。
    """
    if response.status_code != 200:
        return False, f"下载失败（HTTP {response.status_code}）"
    target = str(path or "").strip()
    if not target:
        return False, "未指定保存路径"
    tmp = target + ".part"
    try:
        with open(tmp, "wb") as handle:
            for chunk in response.iter_bytes(65536):
                handle.write(chunk)
        os.replace(tmp, target)      # 同目录内的替换是原子的
    except Exception as exc:  # noqa: BLE001 - 插件边界兜底
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, f"写入失败：{type(exc).__name__}"
    return True, target


def first_list(payload, *keys) -> list:
    """从各种上游 JSON 信封里捞出**第一个列表**。

    云厂商与中转站对「列表」的字段名与嵌套层次都极不统一
    （``{"items": [...]}`` / ``{"data": {"list": [...]}}`` / ``{"Response": {"ZoneList": [...]}}`` …），
    逐个试字段名容易漏。用法::

        rows = first_list(payload, "items", "list")            # 先按已知字段名找
        rows = first_list(payload)                             # 不行就让它自己找

    查找顺序：**先递归按** ``keys`` **找**（限 3 层，所以 ``{"data": {"items": []}}`` 也能命中），
    都没有时再退一步找「第一个 list 值」。**拿不准时请显式传 keys**，否则可能捞到
    ``{"errors": [...]}`` 这类无关列表。
    """
    def _by_keys(node, depth):
        if depth > 3 or not isinstance(node, dict):
            return None
        for key in keys:
            value = node.get(key)
            if isinstance(value, list):
                return value
        for value in node.values():
            if isinstance(value, dict):
                found = _by_keys(value, depth + 1)
                if found:
                    return found
        return None

    def _any_list(node, depth):
        if depth > 3:
            return None
        if isinstance(node, list):
            return node
        if isinstance(node, dict):
            for value in node.values():
                found = _any_list(value, depth + 1)
                if found:
                    return found
        return None

    if isinstance(payload, list):
        return payload
    return _by_keys(payload, 0) or _any_list(payload, 0) or []
