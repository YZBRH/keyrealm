"""京东云只读操作的 HTTP 状态闸门回归（FakeClient，不联网）。

审计确认的问题：``_run_whoami`` 过去不看 HTTP 状态码，403 / 500 + 伪造的
``result.userAccessKeys`` 仍会被当作账号事实，输出「当前凭据在列表内」等结论。
现在身份接口非 2xx（或带 error 对象）直接 ``ok: false``；列表操作复用同一道闸门。

运行：.venv/bin/python tests/test_jdcloud_actions.py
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

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def request(self, *args, **kwargs):
        return self.response


def _load():
    spec = importlib.util.spec_from_file_location(
        "test_jdcloud_plugin_actions",
        ROOT / "plugins" / "cloud" / "jdcloud" / "plugin.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


jd = _load()
DATA = {"access_key_id": "AKtest", "secret_access_key": "sk-test"}

#: 伪成功体：403/500 时仍带一份「当前凭据在列表内」的 result
FORGED = {
    "requestId": "forged",
    "result": {"userAccessKeys": [
        {"accessKey": "AKtest", "state": "1", "yn": "1", "createTime": "2024-01-01"},
    ]},
}


def _run(action_id, response, params=None):
    old = jd.make_client
    jd.make_client = lambda **kwargs: FakeClient(response)
    try:
        return jd.run_action(action_id, params or {}, DATA)
    finally:
        jd.make_client = old


def _verify(response):
    old = jd.make_client
    jd.make_client = lambda **kwargs: FakeClient(response)
    try:
        return jd.verify(DATA)
    finally:
        jd.make_client = old


def test_whoami_403_500_forged_result_ok_false():
    for status in (403, 500):
        result = _run("whoami", FakeResponse(status, FORGED))
        assert result["ok"] is False, (status, result)
        blob = json.dumps(result, ensure_ascii=False)
        # 不得输出伪造的账号结论
        assert "当前凭据在列表内" not in blob, (status, result)
        assert "主账号 AccessKey" not in blob, (status, result)


def test_whoami_bare_403_500_ok_false():
    for status in (403, 500):
        result = _run("whoami", FakeResponse(status, None))
        assert result["ok"] is False, (status, result)


def test_list_operations_403_500_forged_result_ok_false():
    for status in (403, 500):
        for action_id in ("list_access_keys", "list_regions",
                          "list_instances", "list_disks"):
            result = _run(action_id, FakeResponse(status, FORGED))
            assert result["ok"] is False, (status, action_id, result)


def test_whoami_200_result_preserved():
    result = _run("whoami", FakeResponse(200, FORGED))
    assert result["ok"] is True
    items = {row["item"]: row["value"] for row in result["rows"]}
    assert items["主账号 AccessKey"].startswith("1 个")
    assert items["当前凭据在列表内"] == "是"


def test_list_access_keys_200_preserved():
    result = _run("list_access_keys", FakeResponse(200, FORGED))
    assert result["ok"] is True
    assert result["rows"][0]["accessKey"] == "AKtest"
    assert result["rows"][0]["state"] == "启用"
    assert result["rows"][0]["current"] == "是"


def test_verify_5xx_and_bare_403_still_error():
    # verify 复用 _request + signer.interpret，5xx / 裸 403 仍必须是 error。
    assert _verify(FakeResponse(500, {"error": {
        "status": "500", "code": "AccessDenied", "message": "edge"}})).status == "error"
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
