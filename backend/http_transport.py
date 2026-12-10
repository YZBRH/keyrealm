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

from typing import Optional

import httpx

from .plugin_sdk import (
    _PINNED_VERSIONS,
    _chain_text,
    _is_tls_failure,
    _ssl_context,
    log,
)


class TlsPolicyTransport(httpx.HTTPTransport):
    """``auto`` 下握手在连接阶段失败时，用 TLS 1.2 重发一次（证书校验照旧）。"""

    def __init__(self, *, tls_mode: str = "auto", verify=True, **kwargs):
        self._mode = tls_mode
        self._verify = verify
        self._kwargs = kwargs
        self._fallback: Optional[httpx.HTTPTransport] = None
        pinned = tls_mode if tls_mode in _PINNED_VERSIONS else None
        # 一律自建 context（不传 verify=True）：`_ssl_context` 除了版本与校验，还挂着
        # 兼容中间设备的开关，交给 httpx 默认上下文会漏掉它。
        super().__init__(verify=_ssl_context(pinned, verify), **kwargs)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return super().handle_request(request)
        except httpx.ConnectError as exc:
            if self._mode != "auto" or not _is_tls_failure(exc):
                raise
            if self._fallback is None:
                log("TLS 握手在连接阶段失败（疑似目标只接受特定 TLS 版本）→ 回退 TLS 1.2 重试一次")
                log(f"  首次失败原因：{_chain_text(exc)}")
                self._fallback = httpx.HTTPTransport(
                    verify=_ssl_context("1.2", self._verify), **self._kwargs)
            try:
                return self._fallback.handle_request(request)
            except httpx.ConnectError as retry_exc:
                log(f"  TLS 1.2 回退仍失败：{_chain_text(retry_exc)}")
                raise
