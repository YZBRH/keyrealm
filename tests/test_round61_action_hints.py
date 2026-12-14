"""Round 61：打包下载前缀表单 / 企业微信 Webhook 业务码提示回归（离线，不联网）。

覆盖：
- S3 / 匿名桶的 ``download_prefix`` 使用必填的「前缀（文件夹）」字段，不再复用
  ``list_objects`` 的「留空为桶根」提示；空前缀的 ``run_action`` 拒绝文案与表单一致。
- ``list_objects`` 的前缀字段仍可留空。
- AWS / 阿里云 / 腾讯云 / 华为云的 ``download_prefix`` 同样要求必填前缀（与 S3 / 匿名桶一致），
  空前缀的 ``run_action`` 仍会在触网前拒绝。
- 企业微信 Webhook 把「非 JSON」「合法 JSON 但缺 errcode」「errcode 类型不可接受」
  三者区分开，后两者给出对应文案并附脱敏截断的原始值，状态判定不变。

运行：.venv/bin/python tests/test_round61_action_hints.py
"""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "storage"))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S3 = _load("r61_s3", "plugins/storage/s3/plugin.py")
ANON = _load("r61_anon", "plugins/storage/anon/plugin.py")
WECOM = _load("r61_wecom", "plugins/im/wecom/plugin.py")

AWS = _load("r61_aws", "plugins/cloud/aws/plugin.py")
ALIYUN = _load("r61_aliyun", "plugins/cloud/aliyun/plugin.py")
TENCENT = _load("r61_tencent", "plugins/cloud/tencentcloud/plugin.py")
HUAWEI = _load("r61_huawei", "plugins/cloud/huaweicloud/plugin.py")

_S3_DATA = {"endpoint": "https://s3.example.com", "access_key": "ak", "secret_key": "sk"}
_ANON_DATA = {"url": "https://bucket.example.com"}
_STORAGE = ((S3, _S3_DATA), (ANON, _ANON_DATA))

_AWS_DATA = {"access_key_id": "ak", "secret_access_key": "sk"}
_ALIYUN_DATA = {"access_key_id": "ak", "access_key_secret": "sk"}
_TENCENT_DATA = {"secret_id": "sid", "secret_key": "skey"}
_HUAWEI_DATA = {"access_key_id": "ak", "secret_access_key": "sk"}
_CLOUD = ((AWS, _AWS_DATA), (ALIYUN, _ALIYUN_DATA), (TENCENT, _TENCENT_DATA),
          (HUAWEI, _HUAWEI_DATA))


def _actions(module, data):
    return {action["id"]: action for action in module.actions(data)}


def _prefix_field(action):
    return next(field for field in action["fields"] if field["key"] == "prefix")


# ── 1. download_prefix：前缀必填，提示不再说「留空为桶根」────────────────

def test_download_prefix_requires_folder_prefix():
    for module, data in _STORAGE:
        field = _prefix_field(_actions(module, data)["download_prefix"])
        assert field.get("required") is True, (module.__name__, field)
        assert field.get("label") == "前缀（文件夹）", (module.__name__, field)
        text = " ".join(str(field.get(key) or "") for key in ("placeholder", "hint"))
        assert "留空为桶根" not in text and "桶根" not in text, (module.__name__, field)
        assert "dir/" in text and "整个桶" in text, (module.__name__, field)


def test_list_objects_prefix_still_optional():
    for module, data in _STORAGE:
        field = _prefix_field(_actions(module, data)["list_objects"])
        assert not field.get("required"), (module.__name__, field)
        assert "留空为桶根" in str(field.get("placeholder") or ""), (module.__name__, field)


def test_download_prefix_empty_prefix_rejected_with_matching_hint():
    with tempfile.TemporaryDirectory(prefix="kr-r61-prefix-") as tmp:
        target = str(Path(tmp) / "out.zip")
        result = S3.run_action(
            "download_prefix", {"bucket": "b", "path": target, "prefix": ""}, _S3_DATA)
        assert result["ok"] is False, result
        assert "不支持打包整个桶" in result["error"], result
        assert "dir/" in result["error"], result

        result = ANON.run_action(
            "download_prefix", {"path": target, "prefix": ""}, _ANON_DATA)
        assert result["ok"] is False, result
        assert "不支持打包整个桶" in result["error"], result
        assert "dir/" in result["error"], result


# ── 1b. AWS / 阿里云 / 腾讯云：download_prefix 前缀必填，list_objects 仍可留空 ──

def test_cloud_download_prefix_requires_folder_prefix():
    for module, data in _CLOUD:
        field = _prefix_field(_actions(module, data)["download_prefix"])
        assert field.get("required") is True, (module.__name__, field)
        assert field.get("label") == "前缀（文件夹）", (module.__name__, field)
        text = " ".join(str(field.get(key) or "") for key in ("placeholder", "hint"))
        assert "桶根" not in text, (module.__name__, field)
        assert "dir/" in text and "整个桶" in text, (module.__name__, field)


def test_download_prefix_field_shape_consistent_across_six():
    """S3 / 匿名桶 + AWS / 阿里云 / 腾讯云 / 华为云：download_prefix 前缀字段逐项一致。"""
    shapes = {}
    for module, data in (*_STORAGE, *_CLOUD):
        field = _prefix_field(_actions(module, data)["download_prefix"])
        shapes[module.__name__] = {
            key: field.get(key)
            for key in ("key", "label", "required", "placeholder", "hint")
        }
    expected = {
        "key": "prefix",
        "label": "前缀（文件夹）",
        "required": True,
        "placeholder": "如 dir/",
        "hint": "填写要打包的文件夹前缀（如 dir/；不支持留空打包整个桶）。",
    }
    assert len(shapes) == 6, shapes
    for name, shape in shapes.items():
        assert shape == expected, (name, shape)


def test_cloud_list_objects_prefix_still_optional():
    for module, data in _CLOUD:
        field = _prefix_field(_actions(module, data)["list_objects"])
        assert not field.get("required"), (module.__name__, field)
        assert "留空为桶根" in str(field.get("placeholder") or ""), (module.__name__, field)


def test_cloud_download_prefix_empty_prefix_rejected_before_network():
    with tempfile.TemporaryDirectory(prefix="kr-r61-cloud-") as tmp:
        target = str(Path(tmp) / "out.zip")
        for module, data in _CLOUD:
            result = module.run_action(
                "download_prefix",
                {"bucket": "bucket01", "path": target, "prefix": ""}, data)
            assert result["ok"] is False, (module.__name__, result)
            assert "前缀" in result["error"], (module.__name__, result)


# ── 2. 企业微信 Webhook：errcode 类型不可接受时的提示 ─────────────────────

class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = payload if isinstance(payload, str) else json.dumps(
            payload, ensure_ascii=False)

    def json(self):
        if isinstance(self._payload, str):
            raise ValueError("not json")
        return self._payload


class _CM:
    def __init__(self, resp):
        self.resp = resp

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        return self.resp


def _verify(payload, status=200):
    old = WECOM.make_client
    WECOM.make_client = lambda: _CM(_Resp(payload, status))
    try:
        return WECOM._verify_webhook("key")
    finally:
        WECOM.make_client = old


def test_webhook_boolean_errcode_keeps_raw_value():
    result = _verify({"errcode": False, "errmsg": "ok"})
    assert result.status == "error", result
    assert "业务码类型无法确认" in result.message, result.message
    assert "errcode=false" in result.message, result.message
    assert "不是可解析的 JSON" not in result.message, result.message


def test_webhook_string_errcode_zero_still_valid():
    result = _verify({"errcode": "0", "errmsg": "ok"}, 200)
    assert result.status == "valid", result


def test_webhook_null_errcode_reports_type():
    result = _verify({"errcode": None, "errmsg": "ok"})
    assert result.status == "error", result
    assert "业务码类型无法确认" in result.message, result.message
    assert "errcode=null" in result.message, result.message


def test_webhook_missing_errcode_reports_missing_business_code():
    """合法 JSON 但缺 errcode：不再误称「不是可解析的 JSON 业务体」。"""
    result = _verify({"errmsg": "ok"})
    assert result.status == "error", result
    assert "缺少 errcode 业务码" in result.message, result.message
    assert "不是可解析的 JSON" not in result.message, result.message
    assert '{"errmsg": "ok"}' in result.message, result.message


def test_webhook_html_keeps_original_message():
    result = _verify("<html>ok</html>")
    assert result.status == "error", result
    assert "响应不是可解析的 JSON 业务体" in result.message, result.message


def test_webhook_normal_zero_errcode_still_valid():
    result = _verify({"errcode": 0, "errmsg": "ok"})
    assert result.status == "valid", result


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
