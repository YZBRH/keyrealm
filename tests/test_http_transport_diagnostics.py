"""连接失败诊断与 TLS 回退资源管理（隔离假传输，不发起真实网络请求）。"""
from __future__ import annotations

import ssl
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import http_transport  # noqa: E402
from backend.http_transport import TlsPolicyTransport  # noqa: E402
from backend.plugin_sdk import (  # noqa: E402
    VerifyResult, _chain_text, get_connect_diagnostic, guarded,
)

PROXY = "socks5h://proxyuser:proxypass@127.0.0.1:1080"


def _request():
    return httpx.Request(
        "GET",
        "https://target.example/v1/models?api_key=QUERYSECRET",
        headers={"Authorization": "Bearer HEADERSECRET"},
    )


def _transport(**kwargs):
    verify = kwargs.pop("verify", False)
    return TlsPolicyTransport(tls_mode="auto", verify=verify, **kwargs)


def _run(transport, side_effect):
    calls = []

    def handle(self, request):
        calls.append(1)
        result = side_effect(len(calls))
        if isinstance(result, BaseException):
            raise result
        return result

    logs = []
    with patch.object(httpx.HTTPTransport, "handle_request", handle), \
            patch.object(http_transport, "log", logs.append):
        try:
            response = transport.handle_request(_request())
            failure = None
        except BaseException as exc:  # noqa: BLE001
            response = None
            failure = exc
    return response, failure, calls, logs


def _connect_error(message="connect failed", cause=None):
    error = httpx.ConnectError(message, request=_request())
    if cause is not None:
        error.__cause__ = cause
    return error


def test_auto_primary_context_matches_plain_httpx_default():
    transport = _transport(proxy=PROXY)
    try:
        context = transport._pool._ssl_context
        assert not (context.options & ssl.OP_LEGACY_SERVER_CONNECT)
        assert context.minimum_version == ssl.create_default_context().minimum_version
        assert context.verify_mode == ssl.CERT_NONE
    finally:
        transport.close()


def test_reset_fallback_uses_plain_context_and_legacy_is_opt_in():
    response = httpx.Response(200, request=_request())
    reset = _connect_error("reset", ConnectionResetError(104, "Connection reset by peer"))
    transport = _transport(proxy=PROXY)
    value, failure, calls, logs = _run(transport, lambda n: reset if n == 1 else response)
    assert failure is None and value is response and len(calls) == 2
    fallback = transport._fallback
    assert fallback is not None
    assert not (fallback._pool._ssl_context.options & ssl.OP_LEGACY_SERVER_CONNECT)
    assert transport._legacy_fallback is None
    transport.close()


def test_legacy_renegotiation_failure_uses_legacy_fallback():
    response = httpx.Response(200, request=_request())
    legacy = _connect_error(
        "legacy error",
        ssl.SSLError(1, "UNSAFE_LEGACY_RENEGOTIATION_DISABLED"),
    )
    transport = _transport(proxy=PROXY)
    value, failure, calls, logs = _run(transport, lambda n: legacy if n == 1 else response)
    assert failure is None and value is response and len(calls) == 2
    fallback = transport._legacy_fallback
    assert fallback is not None
    assert fallback._pool._ssl_context.options & ssl.OP_LEGACY_SERVER_CONNECT
    assert transport._fallback is None
    transport.close()


def test_tls_handshake_logs_stage_and_falls_back_to_tls12():
    response = httpx.Response(200, request=_request())
    transport = _transport(proxy=PROXY)
    tls_error = _connect_error("wrong version number", ssl.SSLError(1, "wrong version number"))
    value, failure, calls, logs = _run(transport, lambda n: tls_error if n == 1 else response)
    assert failure is None and value is response and len(calls) == 2
    joined = "\n".join(logs)
    assert "阶段=tls_handshake" in joined
    assert "proxy=socks5h" in joined and "verify=off" in joined


def test_tls_certificate_error_is_not_retried():
    cert = ssl.SSLCertVerificationError(1, "certificate verify failed")
    transport = _transport(proxy=PROXY, verify=True)
    value, failure, calls, logs = _run(transport, lambda n: _connect_error("cert", cert))
    assert value is None and failure is not None and len(calls) == 1
    assert any("阶段=tls_certificate" in line for line in logs)


def test_proxy_negotiation_error_is_classified_without_fallback():
    error = httpx.ProxyError("Proxy Server could not connect: HOST_UNREACHABLE.")
    transport = _transport(proxy=PROXY)
    value, failure, calls, logs = _run(transport, lambda n: error)
    assert value is None and failure is error and len(calls) == 1
    assert any("阶段=proxy_negotiation_or_target_connect" in line for line in logs)


def test_proxy_transport_error_is_classified_separately():
    error = _connect_error("connection refused", OSError(111, "Connection refused"))
    transport = _transport(proxy=PROXY)
    value, failure, calls, logs = _run(transport, lambda n: error)
    assert value is None and failure is error and len(calls) == 1
    assert any("阶段=proxy_connect" in line for line in logs)


def test_direct_target_error_is_classified_as_target_connect():
    error = _connect_error("connection refused", OSError(111, "Connection refused"))
    transport = _transport()
    value, failure, calls, logs = _run(transport, lambda n: error)
    assert value is None and failure is error and len(calls) == 1
    assert any("阶段=target_connect" in line for line in logs)
    assert any("proxy=none" in line for line in logs)


def test_connection_reset_through_proxy_is_retried_and_classified():
    response = httpx.Response(200, request=_request())
    reset = _connect_error("reset", ConnectionResetError(104, "Connection reset by peer"))
    transport = _transport(proxy=PROXY)
    value, failure, calls, logs = _run(transport, lambda n: reset if n == 1 else response)
    assert failure is None and value is response and len(calls) == 2
    assert any("阶段=connection_reset" in line for line in logs)


def test_pinned_tls_mode_does_not_fallback():
    error = _connect_error("tls error", ssl.SSLError(1, "handshake failure"))
    transport = TlsPolicyTransport(tls_mode="1.2", verify=False, proxy=PROXY)
    value, failure, calls, logs = _run(transport, lambda n: error)
    assert value is None and failure is error and len(calls) == 1
    assert any("阶段=tls_handshake" in line for line in logs)


def test_diagnostic_log_redacts_urls_headers_and_query_secrets():
    message = (
        "proxy socks5h://alice:pa55word@127.0.0.1 failed; "
        "https://user:urlpass@target.example/v1?api_key=QUERYSECRET "
        "Authorization: Bearer HEADERSECRET"
    )
    text = _chain_text(_connect_error(message, OSError(message)))
    for secret in ("alice", "pa55word", "urlpass", "QUERYSECRET", "HEADERSECRET"):
        assert secret not in text
    assert "socks5h://***@" in text and "api_key=***" in text


def test_transport_attaches_redacted_diagnostic_to_connection_error():
    transport = _transport(proxy=PROXY)
    error = _connect_error(
        "proxy socks5h://alice:pa55word@127.0.0.1 failed",
        OSError(111, "Connection refused"),
    )
    value, failure, calls, logs = _run(transport, lambda n: error)
    assert value is None and failure is error and len(calls) == 1
    diagnostic = get_connect_diagnostic(failure)
    assert diagnostic["stage"] == "proxy_connect"
    assert diagnostic["tls"] == "auto"
    assert diagnostic["verify"] == "off"
    assert diagnostic["proxy"] == "socks5h"
    assert "ConnectError" in diagnostic["chain"]
    assert "openssl=" in diagnostic["runtime"] and "httpx=" in diagnostic["runtime"]
    assert "pa55word" not in repr(diagnostic)


def test_guarded_verify_result_exposes_diagnostic_for_status_detail():
    transport = _transport(proxy=PROXY)
    error = _connect_error("connect failed", OSError(111, "Connection refused"))
    _run(transport, lambda n: error)

    @guarded
    def _broken(_data):
        raise error

    result = _broken({})
    detail = result.to_dict()
    assert result.status == "error"
    assert detail["message"] == "网络请求失败（ConnectError）"
    diag = detail["diagnostics"]
    assert {k: diag[k] for k in ("stage", "tls", "verify", "proxy")} == {
        "stage": "proxy_connect",
        "tls": "auto",
        "verify": "off",
        "proxy": "socks5h",
    }
    assert "ConnectError" in diag["chain"]


def test_verify_result_omits_diagnostics_without_connection_failure():
    result = VerifyResult(status="valid", message="凭证有效")
    assert "diagnostics" not in result.to_dict()


def test_failed_fallback_keeps_initial_stage_and_chain_for_root_cause():
    first = _connect_error("tls eof", ssl.SSLError(8, "EOF occurred in violation of protocol"))
    final = _connect_error("reset", ConnectionResetError(104, "Connection reset by peer"))
    transport = _transport(proxy=PROXY)
    value, failure, calls, logs = _run(transport, lambda n: first if n == 1 else final)
    assert value is None and failure is final and len(calls) == 2
    diag = get_connect_diagnostic(failure)
    assert diag["stage"] == "connection_reset"
    assert diag["tls"] == "1.2-fallback"
    assert diag["initial_stage"] == "tls_handshake"
    assert diag["initial_tls"] == "auto"
    assert "ConnectionResetError" in diag["chain"]
    assert "proxypass" not in repr(diag)


def test_close_releases_fallback_transport():
    transport = _transport(proxy=PROXY)
    fallback_closed = []

    class _Fallback:
        def close(self):
            fallback_closed.append(True)

    transport._fallback = _Fallback()
    transport._legacy_fallback = _Fallback()
    with patch.object(httpx.HTTPTransport, "close", lambda self: None):
        transport.close()
    assert transport._fallback is None and transport._legacy_fallback is None
    assert fallback_closed == [True, True]


def main_run():
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    passed = failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
            passed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  FAIL  {test.__name__}: {exc}")
            failed += 1
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main_run())
