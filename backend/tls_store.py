"""TLS 策略：版本 + 证书校验，逐级解析 + 按调用注入。

与 ``proxy_store`` 同一套继承，但没有注册表——TLS 只是一个枚举串：

1. 凭据 ``data["_tls_version"]``（保留键，空 = 跟随上层）
2. 插件级默认 / 3. 类别级默认（``preset_store``）
4. 全局 ``settings.tls_version``（默认 ``auto``），由 ``apply_global()`` 写进 ``VAULT_TLS``

``auto``：先按标准协商，仅当连接阶段握手失败才回退 TLS 1.2 重试一次（见 ``plugin_sdk``）。
固定 ``1.0/1.1/1.2/1.3``：锁死协商范围。

**证书校验**（``_tls_verify``）走同一套逐级继承，但默认值相反——默认**不校验**：
Keyrealm 的目标常是自签证书的自建站（LLM 中转、内网服务），校验一律 `ConnectError
(CERTIFICATE_VERIFY_FAILED)` 反而让验证没法用。``off``/``""``（缺省）= 不校验，
``on`` = 开启标准证书校验；全局默认存 ``settings.tls_verify``（默认 ``off``），
由 ``apply_global()`` 写进 ``VAULT_TLS_VERIFY``。TLS **版本**策略与证书校验互相独立：
不校验证书时固定版本（``1.0``/``1.1`` 等）仍然生效。
"""
from __future__ import annotations

import contextlib
import os
from typing import Optional, Union

from . import database as db
from . import vault_tls_ctx as ctx

# 凭据 data 里的保留键（与 proxy_store 的 _proxy_mode / _proxy_id 并列）
KEY = "_tls_version"

SETTING_GLOBAL = "tls_version"
ENV_KEY = "VAULT_TLS"

DEFAULT = "auto"
AUTO = "auto"
VERSIONS = ("auto", "1.0", "1.1", "1.2", "1.3")

# 证书校验保留键：``""``/``off`` = 不校验（默认），``on`` = 开启标准证书校验。
VERIFY_KEY = "_tls_verify"
VERIFY_SETTING_GLOBAL = "tls_verify"
ENV_VERIFY_KEY = "VAULT_TLS_VERIFY"
VERIFY_DEFAULT = ""            # 空 = 不校验（默认）
VERIFY_VALUES = ("", "off", "on")

# 供调用方判定「本层没指定、继续回退全局」（与 vault_tls_ctx.UNSET 是同一个哨兵）
UNSET = ctx.UNSET

# 本进程由应用写入 VAULT_TLS / VAULT_TLS_VERIFY 的那两个值（用于回收，避免压掉外部显式设置）
_applied: Optional[str] = None
_applied_verify: Optional[str] = None


def normalize(value) -> str:
    """收敛成合法版本串；不认识的回落 ``auto``。"""
    text = str(value or "").strip().lower()
    return text if text in VERSIONS else DEFAULT


def _known(value) -> str:
    """合法才返回，否则空串（用于「本层未指定」判定）。"""
    text = str(value or "").strip().lower()
    return text if text in VERSIONS else ""


# ── 证书校验（_tls_verify） ───────────────────────────────

def normalize_verify(value) -> str:
    """收敛成合法取值；不认识的回落「不校验」（``""``）。"""
    text = str(value or "").strip().lower()
    return text if text in ("off", "on") else VERIFY_DEFAULT


def _known_verify(value) -> str:
    """合法才返回，否则空串（用于「本层未指定」判定）。"""
    text = str(value or "").strip().lower()
    return text if text in ("off", "on") else ""


def verify_global_value() -> str:
    return normalize_verify(db.get_setting(VERIFY_SETTING_GLOBAL, VERIFY_DEFAULT))


def set_verify_global(value) -> dict:
    """设置全局默认证书校验（``on`` = 校验 / 其余 = 不校验）并立即生效。"""
    verify = normalize_verify(value)
    db.set_setting(VERIFY_SETTING_GLOBAL, verify)
    apply_global()
    return {"ok": True, "tls_verify": verify}


def verify_inherited(credential_type: str) -> str:
    """插件级 / 类别级默认继承到的校验设置（preset_store 已按「插件级覆盖类别级」合并）；无则空串。"""
    if not credential_type:
        return ""
    # 延迟导入：preset_store 依赖本模块的保留键常量，模块级导入会成环
    from . import preset_store

    values = preset_store.defaults_for(credential_type) or {}
    return _known_verify(values.get(VERIFY_KEY))


def resolve_verify(data: dict, credential_type: str = "") -> Union[object, str]:
    """逐层解析：凭据 → 插件/类别预设 → ``ctx.UNSET``（回退 ``VAULT_TLS_VERIFY``）。"""
    own = _known_verify((data or {}).get(VERIFY_KEY))
    if own:
        return own
    inherited_value = verify_inherited(credential_type)
    if inherited_value:
        return inherited_value
    return ctx.UNSET


def describe_verify_inherited(credential_type: str) -> str:
    """该凭据「跟随上层」时最终会用哪个校验设置（给下拉括注）。"""
    return verify_inherited(credential_type) or verify_global_value()


# ── 全局默认 ─────────────────────────────────────────────

def global_value() -> str:
    return normalize(db.get_setting(SETTING_GLOBAL, DEFAULT))


def set_global(value) -> dict:
    """设置全局默认版本并立即生效。"""
    version = normalize(value)
    db.set_setting(SETTING_GLOBAL, version)
    apply_global()
    return {"ok": True, "tls_version": version}


def apply_global() -> str:
    """把全局默认写进 ``VAULT_TLS`` / ``VAULT_TLS_VERIFY``；外部已显式设置时不覆盖。"""
    global _applied, _applied_verify
    # 1) 回收上一次由应用写入的值
    if _applied is not None and os.environ.get(ENV_KEY) == _applied:
        os.environ.pop(ENV_KEY, None)
    if _applied_verify is not None and os.environ.get(ENV_VERIFY_KEY) == _applied_verify:
        os.environ.pop(ENV_VERIFY_KEY, None)
    _applied = None
    _applied_verify = None
    # 2) 各写各的：哪个变量被外部显式设置过，哪个就不覆盖（保持原语义）
    value = global_value()
    if not os.environ.get(ENV_KEY):
        os.environ[ENV_KEY] = value
        _applied = value
    # 校验侧：把「空 = 不校验」写实成 ``off``，环境变量里不留歧义值
    verify_value = verify_global_value() or "off"
    if not os.environ.get(ENV_VERIFY_KEY):
        os.environ[ENV_VERIFY_KEY] = verify_value
        _applied_verify = verify_value
    return normalize(os.environ.get(ENV_KEY) or value)


# ── 逐级解析 ─────────────────────────────────────────────

def inherited(credential_type: str) -> str:
    """插件级 / 类别级默认继承到的版本（preset_store 已按「插件级覆盖类别级」合并）；无则空串。"""
    if not credential_type:
        return ""
    # 延迟导入：preset_store 依赖本模块的保留键常量，模块级导入会成环
    from . import preset_store

    values = preset_store.defaults_for(credential_type) or {}
    return _known(values.get(KEY))


def resolve(data: dict, credential_type: str = "") -> Union[object, str]:
    """逐层解析：凭据 → 插件/类别预设 → ``ctx.UNSET``（回退 ``VAULT_TLS``）。"""
    own = _known((data or {}).get(KEY))
    if own:
        return own
    inherited_value = inherited(credential_type)
    if inherited_value:
        return inherited_value
    return ctx.UNSET


def describe_inherited(credential_type: str) -> str:
    """该凭据「跟随上层」时最终会用的版本（给下拉括注）。"""
    return inherited(credential_type) or global_value()


@contextlib.contextmanager
def credential_tls_scope(data: dict, credential_type: str = ""):
    """本次调用期间生效「该凭据的 TLS 版本与证书校验」，退出时还原。"""
    resolved = resolve(data, credential_type)
    verify_resolved = resolve_verify(data, credential_type)
    token = ctx.begin(resolved)
    verify_token = ctx.begin_verify(verify_resolved)
    try:
        yield resolved
    finally:
        ctx.end_verify(verify_token)
        ctx.end(token)


# ── 供界面 ───────────────────────────────────────────────

def options() -> dict:
    """全局默认 + 全部可选值，供「系统设置」渲染。"""
    return {
        "tls_version": global_value(),
        "tls_versions": list(VERSIONS),
        "tls_verify": verify_global_value(),
        "tls_verify_values": list(VERIFY_VALUES),
    }
