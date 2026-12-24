"""httpx 传输层（延迟导入 httpx 的内部实现）。

`backend/plugin_sdk.py` 是**叶子模块**，绝大多数命令（status / list / 配置）根本不会发
网络请求；把 httpx（约 35ms）连同这里的传输类拆出来，只有真正建客户端时才加载，
CLI 冷启动因此少一截。

本模块只在 `plugin_sdk.make_client()` 里被延迟导入；它反过来复用 plugin_sdk 的
TLS 策略与日志函数（此时 plugin_sdk 必然已加载，不构成循环）。

`handle_request` 收到的是已缓冲的请求，``auto`` 模式下握手在连接阶段失败时可以用
TLS 1.2 重发一次而不丢 body —— 插件调用处看不到「握手失败」这个中间状态，没有重试机会。
"""
from __future__ import annotations

import importlib
import socket
import ssl
import sys
import threading
from typing import Optional
from urllib.parse import urlsplit

import httpx

from .plugin_sdk import (
    CONNECT_DIAGNOSTIC_ATTR,
    _PINNED_VERSIONS,
    _chain_text,
    _exception_chain,
    _is_tls_failure,
    _is_legacy_renegotiation_failure,
    _ssl_context,
    log,
)


def _proxy_scheme(proxy) -> str:
    if not proxy:
        return ""
    try:
        return urlsplit(str(proxy)).scheme.lower()
    except ValueError:
        return "invalid"


def _failure_stage(exc: BaseException, has_proxy: bool) -> str:
    """按异常链归类连接失败阶段；只返回分类，不返回目标或凭据信息。"""
    chain = _exception_chain(exc)
    if any(isinstance(item, ssl.SSLCertVerificationError) for item in chain) or any(
            isinstance(item, ssl.SSLError)
            and "CERTIFICATE_VERIFY_FAILED" in str(item) for item in chain):
        return "tls_certificate"
    if any(isinstance(item, ssl.SSLError) for item in chain):
        return "tls_handshake"
    if any(isinstance(item, ConnectionResetError) for item in chain):
        return "connection_reset"
    if isinstance(exc, httpx.ProxyError) or any(
            "socks" in type(item).__module__.lower()
            or type(item).__name__.lower().endswith("proxyerror")
            for item in chain):
        return "proxy_negotiation_or_target_connect"
    if any(isinstance(item, socket.gaierror) for item in chain):
        return "proxy_dns" if has_proxy else "target_dns"
    if any(isinstance(item, (socket.timeout, TimeoutError)) for item in chain):
        return "proxy_or_target_timeout" if has_proxy else "target_timeout"
    if isinstance(exc, httpx.ConnectTimeout):
        return "proxy_or_target_timeout" if has_proxy else "target_timeout"
    if has_proxy:
        return "proxy_connect"
    return "target_connect"


def _chain_classes(exc: BaseException) -> str:
    """异常链的类名摘要（不含消息/目标/凭据），用于区分失败层级。"""
    return " <- ".join(type(item).__name__ for item in _exception_chain(exc, 6))


def _runtime_tag() -> str:
    """运行库版本摘要（不含环境变量/凭据），便于对照不同安装状态的 TLS/HTTP 栈。"""
    parts = [
        f"python={sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        f"openssl={ssl.OPENSSL_VERSION}",
    ]
    for name in ("httpx", "httpcore", "socksio"):
        try:
            module = importlib.import_module(name)
            parts.append(f"{name}={getattr(module, '__version__', '?')}")
        except Exception:  # noqa: BLE001 - 可选依赖缺失不影响诊断
            pass
    return " ".join(parts)


def _log_connect_failure(exc: BaseException, *, mode: str, verify: bool,
                         has_proxy: bool, proxy_scheme: str,
                         initial: Optional[dict] = None) -> dict:
    stage = _failure_stage(exc, has_proxy)
    diagnostic = {
        "stage": stage,
        "tls": str(mode),
        "verify": "on" if verify else "off",
        "proxy": proxy_scheme or "none",
        "chain": _chain_classes(exc),
        "runtime": _runtime_tag(),
    }
    if initial:
        diagnostic["initial_stage"] = str(initial.get("stage") or "")
        diagnostic["initial_tls"] = str(initial.get("tls") or "")
    try:
        setattr(exc, CONNECT_DIAGNOSTIC_ATTR, diagnostic)
    except Exception:  # noqa: BLE001 - 诊断属性附加失败不能影响原异常与状态
        pass
    log(
        f"连接失败诊断：阶段={stage} | tls={mode} verify={'on' if verify else 'off'} "
        f"| proxy={proxy_scheme or 'none'} | chain={diagnostic['chain']} | {_chain_text(exc)}"
    )
    return diagnostic


class TlsPolicyTransport(httpx.HTTPTransport):
    """``auto`` 下握手在连接阶段失败时，用 TLS 1.2 重发一次（证书校验照旧）。"""

    def __init__(self, *, tls_mode: str = "auto", verify=True, **kwargs):
        self._mode = tls_mode
        self._verify = verify
        self._kwargs = kwargs
        self._has_proxy = bool(kwargs.get("proxy"))
        self._proxy_scheme = _proxy_scheme(kwargs.get("proxy"))
        self._fallback: Optional[httpx.HTTPTransport] = None
        self._legacy_fallback: Optional[httpx.HTTPTransport] = None
        self._fallback_lock = threading.Lock()
        pinned = tls_mode if tls_mode in _PINNED_VERSIONS else None
        # auto 主路径不挂 OP_LEGACY_SERVER_CONNECT，与普通 httpx 默认上下文保持
        # 一致（部分代理/网关会重置带兼容选项的握手）；显式固定版本保留既有行为。
        super().__init__(verify=_ssl_context(pinned, verify, legacy=bool(pinned)), **kwargs)

    def _get_fallback(self, *, legacy: bool = False) -> httpx.HTTPTransport:
        with self._fallback_lock:
            if legacy:
                if self._legacy_fallback is None:
                    self._legacy_fallback = httpx.HTTPTransport(
                        verify=_ssl_context("1.2", self._verify, legacy=True), **self._kwargs)
                return self._legacy_fallback
            if self._fallback is None:
                self._fallback = httpx.HTTPTransport(
                    verify=_ssl_context("1.2", self._verify, legacy=False), **self._kwargs)
            return self._fallback

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return super().handle_request(request)
        except (httpx.ConnectError, httpx.ProxyError, httpx.ConnectTimeout) as exc:
            initial = _log_connect_failure(
                exc,
                mode=self._mode,
                verify=bool(self._verify),
                has_proxy=self._has_proxy,
                proxy_scheme=self._proxy_scheme,
            )
            if not isinstance(exc, httpx.ConnectError):
                raise
            if self._mode != "auto" or not _is_tls_failure(exc):
                raise
            needs_legacy = _is_legacy_renegotiation_failure(exc)
            log("TLS 握手在连接阶段失败 → 使用兼容连接上下文重试一次")
            fallback = self._get_fallback(legacy=needs_legacy)
            try:
                return fallback.handle_request(request)
            except (httpx.ConnectError, httpx.ProxyError, httpx.ConnectTimeout) as retry_exc:
                _log_connect_failure(
                    retry_exc,
                    mode="1.2-legacy-fallback" if needs_legacy else "1.2-fallback",
                    verify=bool(self._verify),
                    has_proxy=self._has_proxy,
                    proxy_scheme=self._proxy_scheme,
                    initial=initial,
                )
                if not needs_legacy and _is_legacy_renegotiation_failure(retry_exc):
                    legacy_fallback = self._get_fallback(legacy=True)
                    try:
                        return legacy_fallback.handle_request(request)
                    except (httpx.ConnectError, httpx.ProxyError, httpx.ConnectTimeout) as legacy_exc:
                        _log_connect_failure(
                            legacy_exc,
                            mode="1.2-legacy-fallback",
                            verify=bool(self._verify),
                            has_proxy=self._has_proxy,
                            proxy_scheme=self._proxy_scheme,
                            initial=initial,
                        )
                        raise
                raise

    def close(self) -> None:
        with self._fallback_lock:
            fallback, self._fallback = self._fallback, None
            legacy_fallback, self._legacy_fallback = self._legacy_fallback, None
        try:
            super().close()
        finally:
            for transport in (fallback, legacy_fallback):
                if transport is None:
                    continue
                try:
                    transport.close()
                except Exception:  # noqa: BLE001 - 收尾路径，绝不能抛出
                    pass
