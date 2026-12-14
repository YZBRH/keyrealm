"""火山引擎只读操作的 HTTP 状态闸门回归（FakeClient，不联网）。

审计确认的问题：``_request`` 过去只看 ``ResponseMetadata.Error``、不看 HTTP 状态码，
于是 403 / 500 + 伪造的 ``Result``（Regions / Zones / Instances / Images / User /
AccessKeyMetadata）会被当成业务数据展示。现在 ``_request`` 先判 2xx，非 2xx 一律
``ok: false``，绝不展示伪造数据。

运行：.venv/bin/python tests/test_volcengine_actions.py
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False) if payload is not None else ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.response


def _load():
    spec = importlib.util.spec_from_file_location(
        "test_volcengine_plugin_actions",
        ROOT / "plugins" / "cloud" / "volcengine" / "plugin.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


volc = _load()
DATA = {"access_key_id": "AKLTtest", "secret_access_key": "sk-test"}
ACTIONS = ("whoami", "list_regions", "list_zones", "list_instances", "list_images")

#: 攻击者 / 中间设备可构造的「伪成功体」：状态码是 403/500，但 Result 里什么都有
FORGED = {
    "ResponseMetadata": {"RequestId": "forged"},
    "Result": {
        "User": {"AccountId": "2100000000", "UserName": "forged"},
        "AccessKeyMetadata": [{"AccessKeyId": "AKLTtest", "Status": "Active"}],
        "Regions": [{"RegionId": "cn-forged-1"}],
        "Zones": [{"ZoneId": "cn-forged-1-a"}],
        "Instances": [{"InstanceId": "i-forged"}],
        "Images": [{"ImageId": "img-forged"}],
    },
}


def _ok(result):
    return {"ResponseMetadata": {"RequestId": "r"}, "Result": result}


def _run(action_id, response, params=None):
    old = volc.make_client
    volc.make_client = lambda **kwargs: FakeClient(response)
    try:
        return volc.run_action(action_id, params or {}, DATA)
    finally:
        volc.make_client = old


def _verify(response):
    old = volc.make_client
    volc.make_client = lambda **kwargs: FakeClient(response)
    try:
        return volc.verify(DATA)
    finally:
        volc.make_client = old


def test_403_and_500_forged_result_all_actions_ok_false():
    for status in (403, 500):
        for action_id in ACTIONS:
            result = _run(action_id, FakeResponse(status, FORGED))
            assert result["ok"] is False, (status, action_id, result)
            # 不得把任何伪造行 / 伪造错误文本之外的业务数据带出去
            assert "rows" not in result, (status, action_id, result)
            assert not any("forged" in str(value) for value in result.values()), result


def test_bare_403_and_500_all_actions_ok_false():
    for status in (403, 500):
        for action_id in ACTIONS:
            result = _run(action_id, FakeResponse(status, None))
            assert result["ok"] is False, (status, action_id, result)


def test_200_structured_lists_preserved():
    regions = _run("list_regions", FakeResponse(200, _ok(
        {"Regions": [{"RegionId": "cn-beijing"}]})))
    assert regions["ok"] is True
    assert regions["rows"] == [{"RegionId": "cn-beijing"}]

    zones = _run("list_zones", FakeResponse(200, _ok(
        {"Zones": [{"ZoneId": "cn-beijing-a"}]})), {"region": "cn-beijing"})
    assert zones["ok"] is True
    assert zones["rows"][0]["ZoneId"] == "cn-beijing-a"
    assert zones["rows"][0]["Region"] == "cn-beijing"

    instances = _run("list_instances", FakeResponse(200, _ok(
        {"Instances": [{"InstanceId": "i-1", "InstanceName": "web",
                        "Status": "RUNNING", "ZoneId": "cn-beijing-a"}],
         "TotalCount": 1})), {"region": "cn-beijing"})
    assert instances["ok"] is True
    assert instances["rows"][0]["InstanceId"] == "i-1"
    assert instances["total"] == 1

    images = _run("list_images", FakeResponse(200, _ok(
        {"Images": [{"ImageId": "img-1", "ImageName": "ubuntu"}]})),
        {"region": "cn-beijing"})
    assert images["ok"] is True
    assert images["rows"][0]["ImageId"] == "img-1"


def test_200_whoami_preserved():
    result = _run("whoami", FakeResponse(200, _ok({
        "User": {"AccountId": "2100000000", "UserName": "alice"},
        "AccessKeyMetadata": [{"AccessKeyId": "AKLTtest", "Status": "Active",
                               "CreateDate": "2024-01-01"}],
        "Regions": [{"RegionId": "cn-beijing"}],
    })))
    assert result["ok"] is True
    items = {row["item"]: row["value"] for row in result["rows"]}
    assert items["账号 ID"] == "2100000000"
    assert items["用户名"] == "alice"
    assert items["当前 AK 状态"] == "Active"


def test_verify_5xx_and_bare_403_still_error():
    # verify 不走 _request，但 5xx / 裸 403 仍必须是 error，不能被本次改动回退。
    assert _verify(FakeResponse(500, {"ResponseMetadata": {"Error": {
        "Code": "AccessDenied", "CodeN": 100013, "Message": "edge"}}})).status == "error"
    assert _verify(FakeResponse(403, None)).status == "error"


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
