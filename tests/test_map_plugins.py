"""地图类插件（百度 / 腾讯 / 高德）验证口径：HTTP 层与业务码形状。"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


baidu = load("baidu_map_test", "plugins/map/baidu/plugin.py")
tencent = load("tencent_map_test", "plugins/map/tencent/plugin.py")
amap = load("amap_test", "plugins/map/amap/plugin.py")


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        if isinstance(payload, str):
            self.text = payload
        else:
            self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        if isinstance(self._payload, str):
            raise ValueError("not json")
        return self._payload


class FakeClient:
    def __init__(self, response):
        self.response = response

    def get(self, url, **kwargs):
        return self.response


class FakeCM:
    def __init__(self, client):
        self.client = client

    def __enter__(self):
        return self.client

    def __exit__(self, *exc):
        return False


def verify_with(module, data, payload, status=200):
    client = FakeClient(FakeResponse(payload, status))
    old = module.make_client
    module.make_client = lambda: FakeCM(client)
    try:
        return module.verify(data)
    finally:
        module.make_client = old


# ── 百度地图 ─────────────────────────────────────────────

def test_baidu_requires_2xx_and_integer_zero_status():
    assert verify_with(baidu, {"ak": "ak"}, {"status": 0}).status == "valid"
    # 200 + 布尔 / 浮点 status：都不是业务成功
    assert verify_with(baidu, {"ak": "ak"}, {"status": False}).status == "error"
    assert verify_with(baidu, {"ak": "ak"}, {"status": 0.0}).status == "error"
    # 400 / 500 + 伪成功 status 0：不得判 valid
    assert verify_with(baidu, {"ak": "ak"}, {"status": 0}, 400).status == "error"
    assert verify_with(baidu, {"ak": "ak"}, {"status": 0}, 500).status == "error"
    # 200 + 明确的 invalid 业务码
    assert verify_with(baidu, {"ak": "ak"}, {"status": 5}).status == "invalid"


def test_baidu_4xx_only_clear_invalid_evidence_is_invalid():
    # 400 + status=5（明确「AK 不存在」）才算 invalid。
    assert verify_with(baidu, {"ak": "ak"}, {"status": 5}, 400).status == "invalid"
    # 裸 403 / 5xx 一律 error。
    assert verify_with(baidu, {"ak": "ak"}, "<html>waf</html>", 403).status == "error"
    assert verify_with(baidu, {"ak": "ak"}, {"status": 5}, 500).status == "error"


def test_baidu_status_int_rejects_bool_and_float():
    assert baidu._status_int({"status": False}) is None
    assert baidu._status_int({"status": True}) is None
    assert baidu._status_int({"status": 0.0}) is None
    assert baidu._status_int({"status": 1.0}) is None
    assert baidu._status_int({"status": 0}) == 0
    assert baidu._status_int({"status": "0"}) == 0


# ── 腾讯地图 ─────────────────────────────────────────────

def test_tencent_requires_2xx_and_integer_zero_status():
    assert verify_with(tencent, {"key": "k"}, {"status": 0}).status == "valid"
    assert verify_with(tencent, {"key": "k"}, {"status": False}).status == "error"
    assert verify_with(tencent, {"key": "k"}, {"status": 0.0}).status == "error"
    assert verify_with(tencent, {"key": "k"}, {"status": 0}, 400).status == "error"
    assert verify_with(tencent, {"key": "k"}, {"status": 0}, 500).status == "error"


def test_tencent_4xx_and_invalid_mapping():
    assert verify_with(tencent, {"key": "k"}, {"status": 190}).status == "invalid"
    assert verify_with(tencent, {"key": "k"}, {"status": 190}, 400).status == "invalid"
    assert verify_with(tencent, {"key": "k"}, "<html>waf</html>", 401).status == "error"
    assert verify_with(tencent, {"key": "k"}, {"status": 190}, 500).status == "error"


def test_tencent_status_int_rejects_bool_and_float():
    assert tencent._status_int({"status": False}) is None
    assert tencent._status_int({"status": 0.0}) is None
    assert tencent._status_int({"status": 0}) == 0
    assert tencent._status_int({"status": "0"}) == 0


# ── 高德地图 ─────────────────────────────────────────────

def test_amap_status_state_matches_contract():
    assert amap._status_state({"status": "1"}) is True
    assert amap._status_state({"status": "0"}) is False
    assert amap._status_state({"status": 0}) is False
    assert amap._status_state({"status": False}) is None
    assert amap._status_state({"status": True}) is None
    assert amap._status_state({"status": 1}) is None      # 契约内成功是字符串 "1"
    assert amap._status_state({"status": 1.0}) is None
    assert amap._status_state({"status": 0.0}) is None


def test_amap_requires_2xx_for_success():
    assert verify_with(amap, {"key": "k"}, {"status": "1", "info": "OK"}).status == "valid"
    # 400 / 500 + status "1"（伪成功）不得判 valid
    assert verify_with(amap, {"key": "k"}, {"status": "1", "info": "OK"}, 400).status == "error"
    assert verify_with(amap, {"key": "k"}, {"status": "1", "info": "OK"}, 500).status == "error"


def test_amap_bool_or_float_status_is_not_success():
    for status in (False, True, 1, 1.0, 0.0, 0):
        result = verify_with(amap, {"key": "k"}, {"status": status, "info": "OK"})
        assert result.status == "error", (status, result)


def test_amap_invalid_info_still_classified_on_2xx():
    result = verify_with(amap, {"key": "k"},
                         {"status": "0", "info": "INVALID_USER_KEY", "infocode": "10001"})
    assert result.status == "invalid", result
    # 平台不符：Web 服务类型下仍按 invalid；非 Web 服务类型下按「Key 存在」判 valid。
    mismatch = {"status": "0", "info": "USERKEY_PLAT_NOMATCH", "infocode": "10009"}
    assert verify_with(amap, {"key": "k"}, mismatch).status == "invalid"
    assert verify_with(amap, {"key": "k", "key_type": "jsapi"}, mismatch).status == "valid"


def test_amap_bare_4xx_is_error():
    assert verify_with(amap, {"key": "k"}, "<html>waf</html>", 403).status == "error"
    assert verify_with(amap, {"key": "k"}, "<html>waf</html>", 401).status == "error"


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
