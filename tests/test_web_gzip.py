"""Web 模式压缩：/api/call 大响应按 Accept-Encoding 启用 gzip；dist 静态文本按需 gzip。

运行：.venv/bin/python tests/test_web_gzip.py
"""
import asyncio
import atexit
import gzip
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from starlette.testclient import TestClient  # noqa: E402

import backend.web_server as web_server  # noqa: E402
from backend.web_server import _gzip_static_bytes, create_app  # noqa: E402


class _Stub:
    def big(self):
        return [{"pad": "x" * 500} for _ in range(40)]

    def huge(self):
        # > 64KB，走线程池压缩分支
        return [
            {
                "id": i,
                "name": f"plugin-{i}",
                "icon_image": "data:image/png;base64," + "A" * 1400,
                "fields": [{"k": f"f{j}", "type": "string"} for j in range(4)],
            }
            for i in range(120)
        ]

    def small(self):
        return {"ok": True}


# 用临时 dist 目录，避免依赖真实构建产物以及 npm run build。
_DIST = Path(tempfile.mkdtemp(prefix="keyrealm-web-gzip-"))
atexit.register(lambda: shutil.rmtree(_DIST, ignore_errors=True))

# 可压缩的 JS（> 1KB），模拟 Vite 产出的 index-*.js。
_JS_BODY = b"/* keyrealm asset */\n" + b"export const payload = '" + b"k" * 4000 + b"';\n"
# 不可视为文本的二进制资源，即使带 gzip 也不应压缩。
_PNG_BODY = bytes(range(256)) * 8
# 小于 1KB 阈值。
_TINY_JS_BODY = b"x = 1;\n"
# web-bridge.js 必须每次 no-store（内容随程序升级而变）。
_BRIDGE_BODY = b"window.__KEYREALM_WEB_BRIDGE__ = 1;\n" * 80
_HTML_BODY = b"<html><body>" + b"guide page " * 200 + b"</body></html>"


def _build_dist() -> None:
    (_DIST / "assets").mkdir(parents=True, exist_ok=True)
    (_DIST / "guide").mkdir(exist_ok=True)
    (_DIST / "assets" / "index-abc123.js").write_bytes(_JS_BODY)
    (_DIST / "assets" / "tiny.js").write_bytes(_TINY_JS_BODY)
    (_DIST / "assets" / "logo-abc.png").write_bytes(_PNG_BODY)
    (_DIST / "web-bridge.js").write_bytes(_BRIDGE_BODY)
    (_DIST / "guide" / "page.html").write_bytes(_HTML_BODY)
    (_DIST / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")


_build_dist()


def _client(dist: Path = _DIST) -> TestClient:
    return TestClient(create_app(_Stub(), "tok", dist))


def _post(client, method, accept):
    return client.post(
        "/api/call",
        json={"method": method, "args": []},
        headers={"Authorization": "Bearer tok", "Accept-Encoding": accept},
    )


def _get(path: str, accept: str, **extra):
    headers = {"Accept-Encoding": accept}
    headers.update(extra)
    with _client() as client:
        return client.get(path, headers=headers)


# ---- /api/call（原有行为，防止回归） ----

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
    # 没有压缩就不该声明 Vary，保持原行为
    assert r.headers.get("vary") is None


def test_small_response_never_gzipped():
    r = _post(_client(), "small", "gzip")
    assert r.status_code == 200
    assert r.headers.get("content-encoding") is None
    assert r.headers.get("vary") is None


def test_large_response_gzip_roundtrip_matches_plain():
    client = _client()
    plain = _post(client, "huge", "identity")
    packed = _post(client, "huge", "gzip")
    assert plain.headers.get("content-encoding") is None
    assert len(plain.content) > 64 * 1024
    assert packed.headers.get("content-encoding") == "gzip"
    assert packed.headers.get("vary") == "Accept-Encoding"
    # TestClient（httpx）会自动解压；解压后必须与不压缩的原文逐字节一致
    assert packed.content == plain.content
    # 线缆上的字节确实是 gzip 流
    with client.stream(
        "POST", "/api/call", json={"method": "huge", "args": []},
        headers={"Authorization": "Bearer tok", "Accept-Encoding": "gzip"},
    ) as streamed:
        wire = b"".join(streamed.iter_raw())
    assert gzip.decompress(wire) == plain.content
    assert len(wire) < len(plain.content)


def _spy_threadpool():
    calls = []
    orig = web_server.run_in_threadpool

    async def spy(fn, *args, **kwargs):
        calls.append(fn)
        return await orig(fn, *args, **kwargs)

    return calls, orig, spy


def test_large_gzip_offloaded_to_threadpool():
    calls, orig, spy = _spy_threadpool()
    web_server.run_in_threadpool = spy
    try:
        r = _post(_client(), "huge", "gzip")
    finally:
        web_server.run_in_threadpool = orig
    assert r.headers.get("content-encoding") == "gzip"
    assert gzip.compress in calls


def test_medium_gzip_compressed_inline():
    # 1KB..64KB 之间：压缩仍同步执行，不占线程池
    calls, orig, spy = _spy_threadpool()
    web_server.run_in_threadpool = spy
    try:
        r = _post(_client(), "big", "gzip")
    finally:
        web_server.run_in_threadpool = orig
    assert r.headers.get("content-encoding") == "gzip"
    assert gzip.compress not in calls


def test_chunked_dump_matches_json_dumps():
    payload = [
        {"n": i, "text": "中文🔑 " + "x" * 400, "nested": {"a": [1, 2.5, None, True]}}
        for i in range(200)
    ]
    expected = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    assert asyncio.run(web_server._dump_json_async(payload)) == expected

    # dict 分支：非字符串键由编码器转换，输出仍需逐字节一致
    mapping = {1: "int", False: "bool", None: "none", 2.5: "float", "s": ["y"] * 5000}
    by_dumps = json.dumps(mapping, ensure_ascii=False, default=str).encode("utf-8")
    assert asyncio.run(web_server._dump_json_async(mapping)) == by_dumps

    # 小 payload 不分块也应与 dumps 一致
    assert asyncio.run(web_server._dump_json_async({"ok": True})) == b'{"ok": true}'


# ---- 静态资源 ----

def test_static_js_gzip_roundtrip():
    r = _get("/assets/index-abc123.js", "gzip, deflate")
    assert r.status_code == 200
    assert r.headers.get("content-encoding") == "gzip"
    assert r.headers.get("vary") == "Accept-Encoding"
    # httpx 会按 Content-Encoding 自动解压，r.content 即解压后的原文。
    assert r.content == _JS_BODY
    # 同时也验证线缆上的字节确实是 gzip 压缩流。
    with _client() as client:
        with client.stream(
            "GET", "/assets/index-abc123.js", headers={"Accept-Encoding": "gzip"}
        ) as streamed:
            wire = b"".join(streamed.iter_raw())
    assert gzip.decompress(wire) == _JS_BODY
    assert len(wire) < len(_JS_BODY)


def test_static_js_plain_without_accept_gzip():
    r = _get("/assets/index-abc123.js", "identity")
    assert r.status_code == 200
    assert r.headers.get("content-encoding") is None
    assert r.content == _JS_BODY


def test_static_js_range_not_gzipped():
    r = _get("/assets/index-abc123.js", "gzip", Range="bytes=0-99")
    assert r.status_code == 206
    assert r.headers.get("content-encoding") is None
    assert r.content == _JS_BODY[:100]


def test_static_png_not_gzipped():
    r = _get("/assets/logo-abc.png", "gzip")
    assert r.status_code == 200
    assert r.headers.get("content-encoding") is None
    assert r.content == _PNG_BODY


def test_static_below_threshold_not_gzipped():
    r = _get("/assets/tiny.js", "gzip")
    assert r.status_code == 200
    assert r.headers.get("content-encoding") is None
    assert r.content == _TINY_JS_BODY


def test_no_store_preserved_for_bridge_and_html():
    bridge = _get("/web-bridge.js", "gzip")
    assert bridge.headers.get("content-encoding") == "gzip"
    assert bridge.headers.get("cache-control") == "no-store"
    assert bridge.content == _BRIDGE_BODY

    page = _get("/guide/page.html", "gzip")
    assert page.status_code == 200
    assert page.headers.get("content-encoding") == "gzip"
    assert page.headers.get("cache-control") == "no-store"
    assert page.content == _HTML_BODY


def test_assets_immutable_cache_control_preserved():
    r = _get("/assets/index-abc123.js", "gzip")
    assert "immutable" in r.headers.get("cache-control", "")


def test_gzip_cache_reuses_bytes():
    target = _DIST / "assets" / "index-abc123.js"
    stat = target.stat()
    first = _gzip_static_bytes(target, stat.st_size, stat.st_mtime_ns)
    second = _gzip_static_bytes(target, stat.st_size, stat.st_mtime_ns)
    assert first is second  # 命中进程内缓存，直接复用同一 bytes 对象
    assert gzip.decompress(first) == _JS_BODY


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
