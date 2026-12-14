"""Round 36 回归：写操作误报加固（离线、不联网）。

覆盖：
- GoDaddy ``add_record`` / ``edit_record``：2xx + HTML/门户页不得成功；
  2xx + 业务错误 JSON（如 ``{"code": "UNAUTHORIZED"}``）不得成功；
  2xx + 正常记录数组才成功。
- 匿名桶 ``write_probe``：PUT 2xx + HTML（无 ETag / 非 S3 XML）不得判可写，
  且不触发 DELETE；PUT 2xx + ETag 才判可写并清理；PUT 403 判不可写。
- Round 44：真实 S3/MinIO 的 PUT 常为 200/204 + ETag + 空正文（可能无
  Content-Type），不得误判「无法确认」；HTML + ETag 仍不可写；无 ETag 时仅
  S3 写结果 XML 可写。

运行：.venv/bin/python tests/test_round36_write_probe_hardening.py
（亦兼容 .venv/bin/python -m pytest tests/test_round36_write_probe_hardening.py -q）
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# 类别目录会被插件加载器临时插进 sys.path，测试里手工补上，才能 import storage_*。
sys.path.insert(0, str(ROOT / "plugins" / "storage"))

GD_PATH = ROOT / "plugins" / "dns" / "godaddy" / "plugin.py"
ANON_PATH = ROOT / "plugins" / "storage" / "anon" / "plugin.py"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GD = _load("round36_godaddy", GD_PATH)
ANON = _load("round36_anon", ANON_PATH)

GD_DATA = {"api_key": "key", "api_secret": "secret"}
ANON_DATA = {"url": "https://bucket.example.com"}

_ADD_PARAMS = {"domain": "example.com", "record_type": "A", "name": "www",
               "data": "1.2.3.4", "ttl": "600"}
_RECORD = {"type": "A", "name": "www", "data": "1.2.3.4", "ttl": 600}


class FakeResponse:
    def __init__(self, payload=None, status=200, text=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload, ensure_ascii=False)
        else:
            self.text = ""

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class QueueClient:
    """按调用顺序返回预设响应，并记录每次调用；绝不发真实请求。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.responses.pop(0)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)


def _run(module, responses, action_id, params, data, **kwargs):
    client = QueueClient(responses)
    original = module.make_client
    module.make_client = lambda *a, **kw: client
    try:
        result = module.run_action(action_id, params, data, **kwargs)
    finally:
        module.make_client = original
    return result, client


# ── GoDaddy：2xx 必须回记录 JSON ────────────────────────

def test_godaddy_add_200_html_is_not_ok():
    result, client = _run(
        GD,
        [FakeResponse(status=200, text="<html>portal</html>")],
        "add_record", _ADD_PARAMS, GD_DATA,
    )
    assert result["ok"] is False, result
    assert "响应不是预期的 JSON" in result["error"], result
    assert client.calls[0]["method"] == "PATCH"


def test_godaddy_add_200_business_error_json_is_not_ok():
    result, _ = _run(
        GD,
        [FakeResponse({"code": "UNAUTHORIZED", "message": "Unauthorized"})],
        "add_record", _ADD_PARAMS, GD_DATA,
    )
    assert result["ok"] is False, result
    assert "响应不是预期的 JSON" in result["error"], result


def test_godaddy_add_200_empty_object_is_not_ok():
    result, _ = _run(
        GD,
        [FakeResponse({})],
        "add_record", _ADD_PARAMS, GD_DATA,
    )
    assert result["ok"] is False, result


def test_godaddy_add_2xx_record_list_is_ok():
    for status in (200, 201):
        result, _ = _run(
            GD,
            [FakeResponse([_RECORD], status=status)],
            "add_record", _ADD_PARAMS, GD_DATA,
        )
        assert result["ok"] is True, (status, result)


def test_godaddy_add_200_single_record_object_is_ok():
    result, _ = _run(
        GD,
        [FakeResponse(dict(_RECORD))],
        "add_record", _ADD_PARAMS, GD_DATA,
    )
    assert result["ok"] is True, result


def test_godaddy_edit_200_html_is_not_ok():
    result, client = _run(
        GD,
        [FakeResponse(status=200, text="<html>waf</html>")],
        "edit_record", _ADD_PARAMS, GD_DATA,
    )
    assert result["ok"] is False, result
    assert "响应不是预期的 JSON" in result["error"], result
    assert client.calls[0]["method"] == "PUT"


def test_godaddy_edit_200_business_error_json_is_not_ok():
    result, _ = _run(
        GD,
        [FakeResponse({"code": "UNAUTHORIZED", "message": "Unauthorized"})],
        "edit_record", _ADD_PARAMS, GD_DATA,
    )
    assert result["ok"] is False, result


def test_godaddy_edit_200_record_list_is_ok():
    result, _ = _run(
        GD,
        [FakeResponse([_RECORD])],
        "edit_record", _ADD_PARAMS, GD_DATA,
    )
    assert result["ok"] is True, result


# ── 匿名桶：PUT 2xx 必须有 S3 特征 ──────────────────────

def test_anon_put_200_html_is_not_writable_and_not_deleted():
    result, client = _run(
        ANON,
        [
            FakeResponse(status=200, text="<html>portal</html>",
                         headers={"content-type": "text/html"}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is False, result
    assert "无法确认" in result["error"], result
    assert [call["method"] for call in client.calls] == ["PUT"], client.calls


def test_anon_put_200_etag_is_writable_and_deleted():
    """ETag 必须配合 S3 形状（这里用 XML 内容类型）才可写。"""
    result, client = _run(
        ANON,
        [
            FakeResponse(status=200, text="",
                         headers={"ETag": '"abc123"',
                                  "content-type": "application/xml"}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is True, result
    assert "允许匿名写入" in result["output"], result
    assert [call["method"] for call in client.calls] == ["PUT", "DELETE"], client.calls


def test_anon_put_200_html_with_etag_is_not_writable_and_not_deleted():
    """Round 38：200 + ETag 但正文/Content-Type 是 HTML，不得判可写。"""
    result, client = _run(
        ANON,
        [
            FakeResponse(status=200, text="<html>portal</html>",
                         headers={"ETag": '"portal-etag"',
                                  "content-type": "text/html"}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is False, result
    assert "无法确认" in result["error"], result
    assert [call["method"] for call in client.calls] == ["PUT"], client.calls


def test_anon_put_200_html_body_with_xml_content_type_is_not_writable():
    """正文是 HTML 时，即使 Content-Type 伪造成 XML 且带 ETag 也不可写。"""
    result, client = _run(
        ANON,
        [
            FakeResponse(status=200, text="<html><body>portal",
                         headers={"ETag": '"x"', "content-type": "application/xml"}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is False, result
    assert [call["method"] for call in client.calls] == ["PUT"], client.calls


def test_anon_put_403_is_not_writable_and_not_deleted():
    result, client = _run(
        ANON,
        [
            FakeResponse(status=403,
                         text="<Error><Code>AccessDenied</Code></Error>",
                         headers={"content-type": "application/xml"}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": "probes/"}, ANON_DATA,
    )
    assert result["ok"] is False, result
    assert "不支持匿名写入" in result["error"], result
    assert [call["method"] for call in client.calls] == ["PUT"], client.calls


def test_anon_put_200_s3_xml_result_is_writable():
    result, client = _run(
        ANON,
        [
            FakeResponse(status=200,
                         text="<PutObjectResult><ETag>x</ETag></PutObjectResult>",
                         headers={"content-type": "application/xml",
                                  "ETag": '"x"'}),
            FakeResponse(status=200, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is True, result
    assert [call["method"] for call in client.calls] == ["PUT", "DELETE"], client.calls


def test_anon_put_200_empty_body_with_etag_no_content_type_is_writable():
    """Round 44：空正文 + ETag + 无 Content-Type（真实 S3/MinIO 常见）→ 可写。"""
    result, client = _run(
        ANON,
        [
            FakeResponse(status=200, text="", headers={"ETag": '"abc123"'}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is True, result
    assert "允许匿名写入" in result["output"], result
    assert [call["method"] for call in client.calls] == ["PUT", "DELETE"], client.calls


def test_anon_put_204_empty_body_with_etag_is_writable():
    """2xx（含 204）+ ETag + 空正文同样可写。"""
    result, client = _run(
        ANON,
        [
            FakeResponse(status=204, text="",
                         headers={"ETag": '"abc123"',
                                  "content-type": "application/octet-stream"}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is True, result
    assert [call["method"] for call in client.calls] == ["PUT", "DELETE"], client.calls


def test_anon_put_200_s3_xml_without_etag_is_writable():
    """无 ETag，但正文是明确的 S3 写结果 XML → 可写。"""
    result, client = _run(
        ANON,
        [
            FakeResponse(status=200,
                         text="<PutObjectResult><ETag>x</ETag></PutObjectResult>",
                         headers={"content-type": "application/xml"}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is True, result
    assert [call["method"] for call in client.calls] == ["PUT", "DELETE"], client.calls


def test_anon_put_200_no_etag_no_s3_xml_is_not_writable():
    """无 ETag 且无 S3 写结果 XML → 不可写，也不 DELETE。"""
    for headers in ({"content-type": "application/octet-stream"}, {}):
        result, client = _run(
            ANON,
            [
                FakeResponse(status=200, text="", headers=headers),
                FakeResponse(status=204, text=""),
            ],
            "write_probe", {"prefix": ""}, ANON_DATA,
        )
        assert result["ok"] is False, (headers, result)
        assert "无法确认" in result["error"], (headers, result)
        assert [call["method"] for call in client.calls] == ["PUT"], client.calls


def test_anon_put_200_non_s3_xml_without_etag_is_not_writable():
    """无 ETag 的普通 XML（非 S3 写结果）不得判可写。"""
    result, client = _run(
        ANON,
        [
            FakeResponse(status=200,
                         text="<ListBucketResult></ListBucketResult>",
                         headers={"content-type": "application/xml"}),
            FakeResponse(status=204, text=""),
        ],
        "write_probe", {"prefix": ""}, ANON_DATA,
    )
    assert result["ok"] is False, result
    assert [call["method"] for call in client.calls] == ["PUT"], client.calls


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
