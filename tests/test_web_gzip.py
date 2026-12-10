"""Web 模式：/api/call 的大响应按 Accept-Encoding 启用 gzip（SSE 不受影响）。

运行：.venv/bin/python tests/test_web_gzip.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from starlette.testclient import TestClient  # noqa: E402

from backend.web_server import create_app  # noqa: E402


class _Stub:
    def big(self):
        return [{"pad": "x" * 500} for _ in range(40)]

    def small(self):
        return {"ok": True}


def _client():
    return TestClient(create_app(_Stub(), "tok", ROOT / "frontend" / "dist"))


def _post(client, method, accept):
    return client.post(
        "/api/call",
        json={"method": method, "args": []},
        headers={"Authorization": "Bearer tok", "Accept-Encoding": accept},
    )


def test_large_response_is_gzipped():
    r = _post(_client(), "big", "gzip, deflate")
    assert r.status_code == 200
    assert r.headers.get("content-encoding") == "gzip"
    assert r.headers.get("vary") == "Accept-Encoding"
    assert len(r.json()) == 40


def test_large_response_plain_without_accept_gzip():
    r = _post(_client(), "big", "identity")
    assert r.status_code == 200
    assert r.headers.get("content-encoding") is None


def test_small_response_never_gzipped():
    r = _post(_client(), "small", "gzip")
    assert r.status_code == 200
    assert r.headers.get("content-encoding") is None


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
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
    sys.exit(main())
