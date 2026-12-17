"""按调用生效的 TLS 策略上下文（版本 + 证书校验）——框架与插件之间的通道。

与 ``vault_proxy_ctx`` 同构：``main.py`` 以固定别名注册进 ``sys.modules``，插件侧
``plugin_sdk.tls_version()`` / ``plugin_sdk.tls_verify()`` 懒查；值放 ``threading.local()``，
并发调用互不干扰。
"""
from __future__ import annotations

import threading
from typing import Union

# 未指定 → 回退 VAULT_TLS（最终默认 auto）
UNSET = object()

_tls = threading.local()

# UNSET | "auto" | "1.0" | "1.1" | "1.2" | "1.3"
Value = Union[object, str]


def current() -> Value:
    """本线程当前的覆盖值。"""
    return getattr(_tls, "value", UNSET)


def begin(value: Value) -> Value:
    """设置本线程覆盖值并返回旧值（``end()`` 用它还原，支持嵌套）。"""
    previous = current()
    _tls.value = value
    return previous


def end(token: Value) -> None:
    """还原成 ``begin()`` 返回的旧值。"""
    _tls.value = token

# ── 证书校验开关（_tls_verify） ────────────────────────────
# 与版本同一通道、独立槽位：``off``/``""`` = 不校验（默认），``on`` = 校验。

_verify = threading.local()


def current_verify() -> Value:
    """本线程当前的校验覆盖值。"""
    return getattr(_verify, "value", UNSET)


def begin_verify(value: Value) -> Value:
    """设置本线程校验覆盖值并返回旧值（``end_verify()`` 用它还原）。"""
    previous = current_verify()
    _verify.value = value
    return previous


def end_verify(token: Value) -> None:
    """还原成 ``begin_verify()`` 返回的旧值。"""
    _verify.value = token
