"""Round 38：云厂商只读操作的响应形状闸门（FakeClient，不联网）。

覆盖各云插件 whoami / list_* 的同一类假成功：
- 200 HTML / ``{}`` / 缺容器 → ``ok: false``（不回「成功空表」、不虚构权限）；
- 结构正确的 200（含合法空列表）→ ``ok: true``。

运行：.venv/bin/python -m pytest tests/test_round38_cloud_read_shapes.py -q
"""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CLOUD = ROOT / "plugins" / "cloud"


class FakeResponse:
    """插件用到的响应面：status_code / text / json() / headers。"""

    def __init__(self, status=200, payload=None, text=None, headers=None):
        self.status_code = status
        self._payload = payload
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload, ensure_ascii=False)
        else:
            self.text = ""
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class RoutedClient:
    """按 ``handler(method, url, **kwargs)`` 返回响应的假 httpx.Client。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.handler(method, url, **kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


def _load(relpath, name):
    spec = importlib.util.spec_from_file_location(name, CLOUD / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ALIYUN = _load("aliyun/plugin.py", "r38_aliyun")
TENCENT = _load("tencentcloud/plugin.py", "r38_tencent")
HUAWEI = _load("huaweicloud/plugin.py", "r38_huawei")
AWS = _load("aws/plugin.py", "r38_aws")
BAIDU = _load("baiducloud/plugin.py", "r38_baidu")
JD = _load("jdcloud/plugin.py", "r38_jd")

ALIYUN_DATA = {"access_key_id": "LTAIx", "access_key_secret": "sk"}
TENCENT_DATA = {"secret_id": "AKIDx", "secret_key": "sk"}
HUAWEI_DATA = {"access_key_id": "AKx", "secret_access_key": "sk",
               "region": "cn-north-4", "project_id": "p1"}
AWS_DATA = {"access_key_id": "AKIAx", "secret_access_key": "sk"}
BAIDU_DATA = {"access_key_id": "AKx", "secret_access_key": "sk"}
JD_DATA = {"access_key_id": "AKtest", "secret_access_key": "sk-test"}

HTML = FakeResponse(200, text="<html>proxy</html>")
EMPTY_JSON = FakeResponse(200, payload={})


def _patch(plugin, handler):
    client = RoutedClient(handler)
    old = plugin.make_client
    plugin.make_client = lambda **kwargs: client
    return old, client


def _run(plugin, action_id, data, handler, params=None):
    old, _client = _patch(plugin, handler)
    try:
        return plugin.run_action(action_id, params or {}, data)
    finally:
        plugin.make_client = old


# ── Aliyun ──────────────────────────────────────────────

def _aliyun_handler(sts, ecs, oss):
    def handler(method, url, **kwargs):
        if "oss-" in url or "oss." in url:
            return oss
        if "ecs." in url:
            action = (kwargs.get("params") or {}).get("Action")
            return ecs.get(action, ecs.get("*", oss))
        if "sts." in url:
            return sts
        return oss

    return handler


def test_aliyun_actions_reject_200_html():
    handler = _aliyun_handler(HTML, {"*": HTML}, HTML)
    for action_id in ("whoami", "list_regions", "list_instances", "list_buckets"):
        params = {"region": "cn-hangzhou"} if action_id == "list_instances" else {}
        result = _run(ALIYUN, action_id, ALIYUN_DATA, handler, params)
        assert result["ok"] is False, (action_id, result)

    whoami = _run(ALIYUN, "whoami", ALIYUN_DATA, handler)
    assert "云主机管理" not in json.dumps(whoami, ensure_ascii=False)


def test_aliyun_actions_reject_empty_object():
    handler = _aliyun_handler(EMPTY_JSON, {"*": EMPTY_JSON}, FakeResponse(200, text="{}"))
    for action_id in ("whoami", "list_regions", "list_instances", "list_buckets"):
        params = {"region": "cn-hangzhou"} if action_id == "list_instances" else {}
        result = _run(ALIYUN, action_id, ALIYUN_DATA, handler, params)
        assert result["ok"] is False, (action_id, result)


ALIYUN_IDENTITY = FakeResponse(200, payload={
    "AccountId": "1000", "Arn": "acs:ram::1000:root", "UserId": "1000",
})
ALIYUN_REGIONS = FakeResponse(200, payload={
    "Regions": {"Region": [
        {"RegionId": "cn-hangzhou", "LocalName": "杭州",
         "RegionEndpoint": "ecs.cn-hangzhou.aliyuncs.com"},
    ]},
})
ALIYUN_INSTANCES = FakeResponse(200, payload={
    "Instances": {"Instance": [{"InstanceId": "i-1", "InstanceName": "demo"}]},
    "TotalCount": 1,
})
ALIYUN_BUCKETS = FakeResponse(200, text=(
    "<ListAllMyBucketsResult><Buckets><Bucket>"
    "<Name>bucket-a</Name><Location>oss-cn-hangzhou</Location>"
    "<CreationDate>2024-01-01T00:00:00Z</CreationDate>"
    "</Bucket></Buckets></ListAllMyBucketsResult>"
))
ALIYUN_EMPTY_BUCKETS = FakeResponse(
    200, text="<ListAllMyBucketsResult><Buckets></Buckets></ListAllMyBucketsResult>"
)


def test_aliyun_actions_accept_structured_responses():
    handler = _aliyun_handler(ALIYUN_IDENTITY, {
        "DescribeRegions": ALIYUN_REGIONS,
        "DescribeInstances": ALIYUN_INSTANCES,
    }, ALIYUN_BUCKETS)
    assert _run(ALIYUN, "whoami", ALIYUN_DATA, handler)["ok"] is True

    handler = _aliyun_handler(ALIYUN_IDENTITY, {
        "DescribeRegions": ALIYUN_REGIONS,
    }, ALIYUN_BUCKETS)
    regions = _run(ALIYUN, "list_regions", ALIYUN_DATA, handler)
    assert regions["ok"] is True and regions["total"] == 1

    handler = _aliyun_handler(ALIYUN_IDENTITY, {
        "DescribeRegions": ALIYUN_REGIONS,
        "DescribeInstances": ALIYUN_INSTANCES,
    }, ALIYUN_BUCKETS)
    instances = _run(ALIYUN, "list_instances", ALIYUN_DATA, handler, {"region": "cn-hangzhou"})
    assert instances["ok"] is True and instances["rows"][0]["InstanceId"] == "i-1"

    handler = _aliyun_handler(ALIYUN_IDENTITY, {"*": ALIYUN_REGIONS}, ALIYUN_BUCKETS)
    buckets = _run(ALIYUN, "list_buckets", ALIYUN_DATA, handler)
    assert buckets["ok"] is True and buckets["rows"][0]["name"] == "bucket-a"


def test_aliyun_legal_empty_lists_still_ok():
    empty_regions = FakeResponse(200, payload={"Regions": {"Region": []}})
    empty_instances = FakeResponse(200, payload={"Instances": {"Instance": []}, "TotalCount": 0})
    handler = _aliyun_handler(ALIYUN_IDENTITY, {
        "DescribeRegions": empty_regions,
        "DescribeInstances": empty_instances,
    }, ALIYUN_EMPTY_BUCKETS)
    assert _run(ALIYUN, "list_regions", ALIYUN_DATA, handler)["ok"] is True
    assert _run(ALIYUN, "list_instances", ALIYUN_DATA, handler,
                {"region": "cn-hangzhou"})["ok"] is True
    assert _run(ALIYUN, "list_buckets", ALIYUN_DATA, handler)["ok"] is True


# ── TencentCloud ────────────────────────────────────────

def _tencent_handler(post_response, cos_response):
    def handler(method, url, **kwargs):
        if method == "POST":
            return post_response
        return cos_response

    return handler


def test_tencent_actions_reject_200_html_and_empty():
    for bad in (HTML, EMPTY_JSON, FakeResponse(200, text="{}")):
        handler = _tencent_handler(bad, bad)
        for action_id, params in (
            ("whoami", {}),
            ("list_regions", {}),
            ("list_instances", {"region": "ap-guangzhou"}),
            ("list_buckets", {}),
        ):
            result = _run(TENCENT, action_id, TENCENT_DATA, handler, params)
            assert result["ok"] is False, (action_id, result)

        whoami = _run(TENCENT, "whoami", TENCENT_DATA, handler)
        assert "云主机管理" not in json.dumps(whoami, ensure_ascii=False)


TENCENT_IDENTITY = FakeResponse(200, payload={"Response": {
    "AccountId": "1000", "Arn": "qcs::cam::uin/1000", "PrincipalId": "1000",
}})
TENCENT_REGIONS = FakeResponse(200, payload={"Response": {
    "RegionSet": [{"Region": "ap-guangzhou", "RegionName": "广州",
                   "RegionState": "AVAILABLE"}],
}})
TENCENT_INSTANCES = FakeResponse(200, payload={"Response": {
    "InstanceSet": [{"InstanceId": "ins-1", "InstanceName": "demo"}],
    "TotalCount": 1,
}})
TENCENT_BUCKETS = FakeResponse(200, text=(
    "<ListAllMyBucketsResult><Buckets><Bucket>"
    "<Name>bucket-a</Name><Location>cos.ap-guangzhou</Location>"
    "<CreationDate>2024-01-01T00:00:00Z</CreationDate>"
    "</Bucket></Buckets></ListAllMyBucketsResult>"
))
TENCENT_EMPTY_BUCKETS = FakeResponse(
    200, text="<ListAllMyBucketsResult><Buckets></Buckets></ListAllMyBucketsResult>"
)


def _tencent_action_handler(action_id):
    response = {
        "whoami": TENCENT_IDENTITY,
        "list_regions": TENCENT_REGIONS,
        "list_instances": TENCENT_INSTANCES,
    }.get(action_id, TENCENT_BUCKETS)
    return _tencent_handler(response, TENCENT_BUCKETS)


def test_tencent_actions_accept_structured_responses():
    for action_id, params in (
        ("whoami", {}),
        ("list_regions", {}),
        ("list_instances", {"region": "ap-guangzhou"}),
        ("list_buckets", {}),
    ):
        result = _run(TENCENT, action_id, TENCENT_DATA,
                      _tencent_action_handler(action_id), params)
        assert result["ok"] is True, (action_id, result)

    handler = _tencent_handler(TENCENT_IDENTITY, TENCENT_EMPTY_BUCKETS)
    assert _run(TENCENT, "list_buckets", TENCENT_DATA, handler)["ok"] is True


# ── HuaweiCloud ─────────────────────────────────────────

HUAWEI_IDENTITY = FakeResponse(200, payload={
    "account_id": "1000", "principal_urn": "iam::1000:user/demo", "principal_id": "1000",
})
HUAWEI_PROJECTS = FakeResponse(200, payload={
    "projects": [{"name": "cn-north-4", "id": "p1"}],
})
HUAWEI_SERVERS = FakeResponse(200, payload={
    "servers": [{"id": "srv-1", "name": "demo", "status": "ACTIVE"}],
    "count": 1,
})
HUAWEI_BUCKETS = FakeResponse(200, text=(
    "<ListAllMyBucketsResult><Owner><ID>1000</ID><DisplayName>demo</DisplayName></Owner>"
    "<Buckets><Bucket><Name>bucket-a</Name>"
    "<CreationDate>2024-01-01T00:00:00Z</CreationDate></Bucket></Buckets>"
    "</ListAllMyBucketsResult>"
))
HUAWEI_EMPTY_BUCKETS = FakeResponse(
    200, text="<ListAllMyBucketsResult><Buckets></Buckets></ListAllMyBucketsResult>"
)


def _huawei_handler(response):
    return lambda method, url, **kwargs: response


def _huawei_structured_handler():
    def handler(method, url, **kwargs):
        if "sts." in url:
            return HUAWEI_IDENTITY
        if "/v3/auth/projects" in url:
            return HUAWEI_PROJECTS
        if "ecs." in url:
            return HUAWEI_SERVERS
        return HUAWEI_BUCKETS

    return handler


def test_huawei_actions_reject_200_html_and_empty():
    for bad in (HTML, EMPTY_JSON, FakeResponse(200, text="{}")):
        handler = _huawei_handler(bad)
        for action_id, params in (
            ("whoami", {}),
            ("list_regions", {}),
            ("list_instances", {"region": "cn-north-4"}),
            ("list_buckets", {}),
        ):
            result = _run(HUAWEI, action_id, HUAWEI_DATA, handler, params)
            assert result["ok"] is False, (action_id, result)


def test_huawei_actions_accept_structured_responses():
    handler = _huawei_structured_handler()
    assert _run(HUAWEI, "whoami", HUAWEI_DATA, handler)["ok"] is True
    assert _run(HUAWEI, "list_regions", HUAWEI_DATA, handler)["ok"] is True
    instances = _run(HUAWEI, "list_instances", HUAWEI_DATA, handler,
                     {"region": "cn-north-4"})
    assert instances["ok"] is True and instances["rows"][0]["InstanceId"] == "srv-1"
    assert _run(HUAWEI, "list_buckets", HUAWEI_DATA, handler)["ok"] is True

    empty = _huawei_handler(HUAWEI_EMPTY_BUCKETS)
    assert _run(HUAWEI, "list_buckets", HUAWEI_DATA, empty)["ok"] is True


# ── AWS ─────────────────────────────────────────────────

AWS_IDENTITY = FakeResponse(200, text=(
    "<GetCallerIdentityResponse><GetCallerIdentityResult>"
    "<Arn>arn:aws:iam::123:user/u</Arn><Account>123</Account>"
    "</GetCallerIdentityResult></GetCallerIdentityResponse>"
))
AWS_REGIONS = FakeResponse(200, text=(
    "<DescribeRegionsResponse><regionInfo><item>"
    "<regionName>us-east-1</regionName>"
    "<regionEndpoint>ec2.us-east-1.amazonaws.com</regionEndpoint>"
    "<optInStatus>opt-in-not-required</optInStatus>"
    "</item></regionInfo></DescribeRegionsResponse>"
))
AWS_INSTANCES = FakeResponse(200, text=(
    "<DescribeInstancesResponse><reservationSet><item><instancesSet><item>"
    "<instanceId>i-1</instanceId><instanceType>t3.micro</instanceType>"
    "</item></instancesSet></item></reservationSet></DescribeInstancesResponse>"
))
AWS_BUCKETS = FakeResponse(200, text=(
    "<ListAllMyBucketsResult><Buckets><Bucket>"
    "<Name>bucket-a</Name><CreationDate>2024-01-01T00:00:00Z</CreationDate>"
    "</Bucket></Buckets></ListAllMyBucketsResult>"
))
AWS_EMPTY_BUCKETS = FakeResponse(
    200, text="<ListAllMyBucketsResult><Buckets></Buckets></ListAllMyBucketsResult>"
)


def _aws_action_handler(action_id):
    def handler(method, url, **kwargs):
        if "sts.amazonaws.com" in url:
            return AWS_IDENTITY
        if "s3.amazonaws.com" in url:
            return AWS_BUCKETS
        if "ec2." in url:
            body = kwargs.get("content") or b""
            text = body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)
            if "Action=DescribeRegions" in text:
                return AWS_REGIONS
            return AWS_INSTANCES
        return HTML

    return handler


def test_aws_actions_reject_200_html_and_empty():
    for bad in (HTML, EMPTY_JSON, FakeResponse(200, text="{}")):
        handler = lambda method, url, **kwargs: bad
        for action_id, params in (
            ("whoami", {}),
            ("list_regions", {}),
            ("list_instances", {"region": "us-east-1"}),
            ("list_buckets", {}),
        ):
            result = _run(AWS, action_id, AWS_DATA, handler, params)
            assert result["ok"] is False, (action_id, result)


def test_aws_actions_accept_structured_responses():
    assert _run(AWS, "whoami", AWS_DATA,
                _aws_action_handler("whoami"))["ok"] is True
    regions = _run(AWS, "list_regions", AWS_DATA, _aws_action_handler("list_regions"))
    assert regions["ok"] is True and regions["rows"][0]["RegionName"] == "us-east-1"
    instances = _run(AWS, "list_instances", AWS_DATA,
                     _aws_action_handler("list_instances"), {"region": "us-east-1"})
    assert instances["ok"] is True and instances["rows"][0]["InstanceId"] == "i-1"
    buckets = _run(AWS, "list_buckets", AWS_DATA, _aws_action_handler("list_buckets"))
    assert buckets["ok"] is True and buckets["rows"][0]["name"] == "bucket-a"

    empty = lambda method, url, **kwargs: (
        AWS_EMPTY_BUCKETS if "s3.amazonaws.com" in url else badly_empty
    )
    badly_empty = FakeResponse(200, text="{}")
    assert _run(AWS, "list_buckets", AWS_DATA, empty)["ok"] is True


# ── BaiduCloud ──────────────────────────────────────────

def _baidu_handler(response):
    return lambda method, url, **kwargs: response


BAIDU_IAM = {
    "list_users": {"users": []},
    "list_groups": {"groups": []},
    "list_roles": {"roles": []},
    "list_policies": {"policies": []},
}
BAIDU_BUCKETS = FakeResponse(200, payload={"buckets": []})


def test_baidu_lists_reject_200_html_and_empty():
    for bad in (HTML, EMPTY_JSON, FakeResponse(200, text="{}")):
        handler = _baidu_handler(bad)
        for action_id in ("list_users", "list_groups", "list_roles",
                          "list_policies", "list_buckets"):
            result = _run(BAIDU, action_id, BAIDU_DATA, handler)
            assert result["ok"] is False, (action_id, result)


def test_baidu_lists_accept_structured_responses():
    for action_id, payload in BAIDU_IAM.items():
        handler = _baidu_handler(FakeResponse(200, payload=payload))
        result = _run(BAIDU, action_id, BAIDU_DATA, handler)
        assert result["ok"] is True, (action_id, result)

    handler = _baidu_handler(BAIDU_BUCKETS)
    assert _run(BAIDU, "list_buckets", BAIDU_DATA, handler)["ok"] is True


# ── JDCloud ─────────────────────────────────────────────

JD_RESULTS = {
    "whoami": {"requestId": "r", "result": {"userAccessKeys": []}},
    "list_access_keys": {"requestId": "r", "result": {"userAccessKeys": []}},
    "list_regions": {"requestId": "r", "result": {"regions": []}},
    "list_instances": {"requestId": "r", "result": {"instances": []}},
    "list_disks": {"requestId": "r", "result": {"disks": []}},
}


def _jd_handler(response):
    return lambda method, url, **kwargs: response


def test_jd_actions_reject_200_html_empty_and_missing_result():
    for action_id in JD_RESULTS:
        for bad in (HTML, EMPTY_JSON, FakeResponse(200, payload={"requestId": "r"}),
                    FakeResponse(200, payload={"requestId": "r", "result": {}})):
            result = _run(JD, action_id, JD_DATA, _jd_handler(bad))
            assert result["ok"] is False, (action_id, result)


def test_jd_actions_accept_structured_results():
    for action_id, payload in JD_RESULTS.items():
        result = _run(JD, action_id, JD_DATA,
                      _jd_handler(FakeResponse(200, payload=payload)))
        assert result["ok"] is True, (action_id, result)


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
