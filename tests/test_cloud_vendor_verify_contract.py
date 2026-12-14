"""云厂商验证判定契约（Round 31 回归，离线、不联网）。

覆盖：
- 200 HTML / {} / 无身份资源的响应不得判 valid；
- 5xx 即使带「凭据无效」业务码也必须是 error；
- 裸 403（无业务码）必须是 error，不得判 invalid/restricted；
- cloudflare 的 success:true 必须同时是 2xx；
- ucloud 的 RetCode 为 bool / float 时不得当成功码。

运行：.venv/bin/python -m pytest tests/test_cloud_vendor_verify_contract.py -q
"""
import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CLOUD = ROOT / "plugins" / "cloud"


class FakeResponse:
    """插件 verify 用到的全部响应面：status/text/json/headers。"""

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


class FakeClient:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def request(self, *args, **kwargs):
        return self.response

    def get(self, *args, **kwargs):
        return self.response

    def post(self, *args, **kwargs):
        return self.response


@contextmanager
def _patched(plugin, response):
    old = plugin.make_client
    plugin.make_client = lambda **kwargs: FakeClient(response)
    try:
        yield
    finally:
        plugin.make_client = old


def _load(relpath, name):
    spec = importlib.util.spec_from_file_location(name, CLOUD / relpath)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TENCENT = _load("tencentcloud/plugin.py", "test_tencentcloud_plugin")
ALIYUN = _load("aliyun/plugin.py", "test_aliyun_plugin")
HUAWEI = _load("huaweicloud/plugin.py", "test_huaweicloud_plugin")
BAIDU = _load("baiducloud/plugin.py", "test_baiducloud_plugin")
JD = _load("jdcloud/plugin.py", "test_jdcloud_plugin")
VOLC = _load("volcengine/plugin.py", "test_volcengine_plugin")
AWS = _load("aws/plugin.py", "test_aws_plugin")
CLOUDFLARE = _load("cloudflare/plugin.py", "test_cloudflare_plugin")
UCLOUD = _load("ucloud/plugin.py", "test_ucloud_plugin")
CTYUN = _load("ctyun/plugin.py", "test_ctyun_plugin")

TENCENT_DATA = {"secret_id": "AKIDx", "secret_key": "sk"}
ALIYUN_DATA = {"access_key_id": "LTAIx", "access_key_secret": "sk"}
HUAWEI_DATA = {"access_key_id": "AKx", "secret_access_key": "sk", "region": "cn-north-4"}
BAIDU_DATA = {"access_key_id": "AKx", "secret_access_key": "sk"}
JD_DATA = {"access_key_id": "AKx", "secret_access_key": "sk"}
VOLC_DATA = {"access_key_id": "AKx", "secret_access_key": "sk"}
AWS_DATA = {"access_key_id": "AKIAx", "secret_access_key": "sk"}
CF_DATA = {"auth_mode": "token", "api_token": "token"}
UCLOUD_DATA = {"public_key": "pk", "private_key": "sk"}
CTYUN_DATA = {"access_key": "AKx", "secret_key": "sk"}


def _verify(plugin, data, response):
    with _patched(plugin, response):
        return plugin.verify(data)


# ── 基线：结构化成功响应仍判 valid ────────────────────────

def test_valid_baselines():
    assert _verify(TENCENT, TENCENT_DATA, FakeResponse(
        200, {"Response": {"AccountId": "1000", "Arn": "qcs::cam::uin/1000"}}
    )).status == "valid"

    assert _verify(ALIYUN, ALIYUN_DATA, FakeResponse(
        200, {"AccountId": "1000", "Arn": "acs:ram::1000:root"}
    )).status == "valid"

    obs = ("<ListAllMyBucketsResult><Owner><ID>1000</ID></Owner>"
           "<Buckets></Buckets></ListAllMyBucketsResult>")
    assert _verify(HUAWEI, HUAWEI_DATA, FakeResponse(
        200, text=obs, headers={"content-type": "application/xml"}
    )).status == "valid"

    assert _verify(BAIDU, BAIDU_DATA, FakeResponse(200, {"users": []})).status == "valid"
    assert _verify(JD, JD_DATA, FakeResponse(
        200, {"requestId": "r", "result": {"userAccessKeys": []}}
    )).status == "valid"
    assert _verify(VOLC, VOLC_DATA, FakeResponse(
        200, {"ResponseMetadata": {"RequestId": "r"}, "Result": {"Regions": []}}
    )).status == "valid"

    sts = ("<GetCallerIdentityResponse><GetCallerIdentityResult>"
           "<Arn>arn:aws:iam::123:user/u</Arn><Account>123</Account>"
           "</GetCallerIdentityResult></GetCallerIdentityResponse>")
    assert _verify(AWS, AWS_DATA, FakeResponse(200, text=sts)).status == "valid"

    assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(
        200, {"success": True, "result": {"id": "tok"}}
    )).status == "valid"
    assert _verify(UCLOUD, UCLOUD_DATA, FakeResponse(
        200, {"RetCode": 0, "Regions": []}
    )).status == "valid"
    assert _verify(CTYUN, CTYUN_DATA, FakeResponse(
        200, {"statusCode": 800, "returnObj": {"regionList": []}}
    )).status == "valid"


# ── 200 无形状校验 ────────────────────────────────────────

def test_200_html_is_not_valid():
    for plugin, data in (
        (TENCENT, TENCENT_DATA),
        (ALIYUN, ALIYUN_DATA),
        (HUAWEI, HUAWEI_DATA),
        (BAIDU, BAIDU_DATA),
        (JD, JD_DATA),
        (VOLC, VOLC_DATA),
        (AWS, AWS_DATA),
        (CLOUDFLARE, CF_DATA),
        (CTYUN, CTYUN_DATA),
    ):
        result = _verify(plugin, data, FakeResponse(200, text="<html>proxy</html>"))
        assert result.status == "error", (plugin.__name__, result)


def test_200_empty_object_is_not_valid():
    for plugin, data in (
        (TENCENT, TENCENT_DATA),
        (ALIYUN, ALIYUN_DATA),
        (HUAWEI, HUAWEI_DATA),
        (BAIDU, BAIDU_DATA),
        (JD, JD_DATA),
        (VOLC, VOLC_DATA),
        (AWS, AWS_DATA),
        (CLOUDFLARE, CF_DATA),
        (UCLOUD, UCLOUD_DATA),
        (CTYUN, CTYUN_DATA),
    ):
        result = _verify(plugin, data, FakeResponse(200, {}))
        assert result.status == "error", (plugin.__name__, result)


# ── 5xx 优先：业务码不得改变结论 ──────────────────────────

def test_5xx_with_invalid_code_is_error():
    tencent = FakeResponse(500, {"Response": {"Error": {
        "Code": "AuthFailure.SignatureFailure", "Message": "bad sig"}}})
    assert _verify(TENCENT, TENCENT_DATA, tencent).status == "error"

    aliyun = FakeResponse(500, {"Code": "InvalidAccessKeyId.NotFound", "Message": "x"})
    assert _verify(ALIYUN, ALIYUN_DATA, aliyun).status == "error"

    huawei = FakeResponse(500, text="<Error><Code>InvalidAccessKeyId</Code></Error>")
    assert _verify(HUAWEI, HUAWEI_DATA, huawei).status == "error"

    baidu = FakeResponse(500, {"code": "InvalidAccessKeyId", "message": "x"})
    assert _verify(BAIDU, BAIDU_DATA, baidu).status == "error"

    jd = FakeResponse(500, {"error": {"status": "500", "code": "AccessDenied",
                                      "message": "edge"}})
    assert _verify(JD, JD_DATA, jd).status == "error"

    volc = FakeResponse(500, {"ResponseMetadata": {"Error": {
        "Code": "AccessDenied", "CodeN": 100013, "Message": "edge"}}})
    assert _verify(VOLC, VOLC_DATA, volc).status == "error"

    aws = FakeResponse(500, text="<Error><Code>InvalidClientTokenId</Code></Error>")
    assert _verify(AWS, AWS_DATA, aws).status == "error"

    # 5xx 即使错误体里带 10002/10003 也不得判 invalid
    ctyun = FakeResponse(500, {"eopErrCode": "10002", "statusCode": "CTAPI_10002",
                               "message": "Invalid APP ID in request"})
    assert _verify(CTYUN, CTYUN_DATA, ctyun).status == "error"


def test_signers_5xx_first():
    bce = BAIDU.signer
    assert bce.interpret(500, '{"code":"InvalidAccessKeyId"}')["verdict"] == "error"
    assert bce.interpret(200, "")["verdict"] == "error"

    jd_signer = JD.signer
    assert jd_signer.interpret(500, json.dumps(
        {"error": {"code": "AccessDenied", "message": "x"}}))["verdict"] == "error"
    assert jd_signer.interpret(200, "")["verdict"] == "error"

    volc_signer = VOLC.signer
    assert volc_signer.interpret(500, json.dumps(
        {"ResponseMetadata": {"Error": {"Code": "AccessDenied"}}}))["verdict"] == "error"
    assert volc_signer.interpret(200, "")["verdict"] == "error"


# ── 裸 4xx ───────────────────────────────────────────────

def test_bare_403_is_error():
    for plugin, data in (
        (TENCENT, TENCENT_DATA),
        (ALIYUN, ALIYUN_DATA),
        (AWS, AWS_DATA),
    ):
        result = _verify(plugin, data, FakeResponse(403, text=""))
        assert result.status == "error", (plugin.__name__, result)


# ── cloudflare ────────────────────────────────────────────

def test_cloudflare_success_requires_2xx():
    # success:true + 5xx 不得 valid
    assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(
        503, {"success": True, "result": {"id": "tok"}})).status == "error"
    # success:false + 5xx 不得 invalid
    assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(
        500, {"success": False, "errors": [{"message": "edge"}]})).status == "error"
    # 401 + 可解析 JSON success:false 仍可按明确认证失败判 invalid
    assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(
        401, {"success": False, "errors": [{"message": "Invalid token"}]})).status == "invalid"


def test_cloudflare_401_403_requires_parseable_json():
    """裸 / HTML 的 401/403 是 WAF / 代理，不能据此判 invalid；只有可解析 JSON
    的 success:false 或明确的无效凭据错误码才 invalid。"""
    html = "<html><title>403 Forbidden</title></html>"
    for status in (401, 403):
        # 空体 / HTML → error
        assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(status, text="")).status == "error"
        assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(status, text=html)).status == "error"
        # 可解析 JSON，但 success 非 false 且无明确无效凭据码 → error
        assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(
            status, {"success": True, "errors": [{"code": 9999, "message": "waf"}]}
        )).status == "error"
        # JSON success:false → invalid
        assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(
            status, {"success": False, "errors": [{"code": 9999, "message": "denied"}]}
        )).status == "invalid"
        # 明确无效凭据错误码（success 缺失也要识别）
        assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(
            status, {"errors": [{"code": 6003, "message": "Invalid request headers"}]}
        )).status == "invalid"
        assert _verify(CLOUDFLARE, CF_DATA, FakeResponse(
            status, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]}
        )).status == "invalid"


def test_jdcloud_signer_bare_403_is_error():
    """裸 403（无可解析 JD Cloud 错误码）可能来自 WAF/代理 → error；
    只有可解析 JSON 的明确权限错误码才 restricted。"""
    signer = JD.signer
    assert signer.interpret(403, "")["verdict"] == "error"
    assert signer.interpret(403, "<html><title>403 Forbidden</title></html>")["verdict"] == "error"
    assert signer.interpret(401, "<html>waf</html>")["verdict"] == "error"
    assert signer.interpret(403, json.dumps(
        {"requestId": "r", "error": {"status": "403", "code": "Throttling",
                                     "message": "too many requests"}}
    ))["verdict"] == "error"
    assert signer.interpret(403, json.dumps(
        {"requestId": "r", "error": {"status": "403", "code": "AccessDenied",
                                     "message": "无权限"}}
    ))["verdict"] == "restricted"
    # 插件层同样走 signer 判定
    assert _verify(JD, JD_DATA, FakeResponse(403, text="")).status == "error"


# ── 天翼云（Round 46 收紧）────────────────────────────────

def test_ctyun_bare_401_403_is_error():
    """裸 401/403（空体 / HTML / 无可解析天翼云错误体）可能是 WAF / 代理拦截 →
    不能判 restricted，也不能判 invalid，只能 error。"""
    html = "<html><title>403 Forbidden</title></html>"
    for status in (401, 403):
        assert _verify(CTYUN, CTYUN_DATA, FakeResponse(status, text="")).status == "error"
        assert _verify(CTYUN, CTYUN_DATA, FakeResponse(status, text=html)).status == "error"
        # 纯文本（不可解析）同样不能当成厂商错误体
        assert _verify(CTYUN, CTYUN_DATA, FakeResponse(
            status, text="AccessDenied"
        )).status == "error"


def test_ctyun_structured_permission_is_restricted():
    """只有可解析 JSON/XML 且明确指向权限错误才 restricted。"""
    for status in (401, 403):
        assert _verify(CTYUN, CTYUN_DATA, FakeResponse(status, {
            "errorCode": "AccessDenied", "message": "no permission",
        })).status == "restricted"
        assert _verify(CTYUN, CTYUN_DATA, FakeResponse(status, text=(
            "<Error><Code>AccessDenied</Code><Message>forbidden</Message></Error>"
        ))).status == "restricted"
    # 可解析 JSON 但没有权限 / 凭据证据 → 仍 error
    assert _verify(CTYUN, CTYUN_DATA, FakeResponse(403, {
        "errorCode": "SomeBusinessError", "message": "quota exceeded",
    })).status == "error"


def test_ctyun_explicit_invalid_credentials_is_invalid():
    """只有明确 AK/SK 无效证据（10002/10003、签名错误原话）才 invalid。"""
    for status in (401, 403):
        assert _verify(CTYUN, CTYUN_DATA, FakeResponse(status, {
            "eopErrCode": "10002", "statusCode": "CTAPI_10002",
            "message": "ctyun-EOP: Invalid APP ID in request",
        })).status == "invalid"
        assert _verify(CTYUN, CTYUN_DATA, FakeResponse(status, {
            "eopErrCode": "10003", "statusCode": "CTAPI_10003",
            "message": "signature verify failed",
        })).status == "invalid"
    assert _verify(CTYUN, CTYUN_DATA, FakeResponse(403, text=(
        "<Error><Code>InvalidAccessKeyId</Code><Message>bad AK</Message></Error>"
    ))).status == "invalid"


def test_ctyun_5xx_is_error_regardless_of_body():
    assert _verify(CTYUN, CTYUN_DATA, FakeResponse(
        502, text="<html>bad gateway</html>"
    )).status == "error"
    assert _verify(CTYUN, CTYUN_DATA, FakeResponse(500, {
        "eopErrCode": "10002", "message": "Invalid APP ID",
    })).status == "error"


# ── ucloud RetCode 类型 ───────────────────────────────────

def test_ucloud_bool_and_float_retcode_not_valid():
    signer = UCLOUD.signer
    assert signer.interpret(200, json.dumps({"RetCode": False}))["verdict"] == "error"
    assert signer.interpret(200, json.dumps({"RetCode": 0.0}))["verdict"] == "error"
    assert signer.interpret(200, json.dumps({"RetCode": True}))["verdict"] == "error"
    # 字符串形态的整数仍应正常工作
    assert signer.interpret(200, json.dumps({"RetCode": "0"}))["verdict"] == "valid"
    # 5xx 即使 RetCode=171 也不得判 invalid
    assert signer.interpret(500, json.dumps({"RetCode": 171}))["verdict"] == "error"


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
