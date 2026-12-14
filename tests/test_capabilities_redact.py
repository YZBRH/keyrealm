"""capabilities note 净化测试（独立沙箱，不联网）。

覆盖 Round 46 确认的问题：``api.credential_capabilities`` 曾直接把
``plugin_manager.plugin_capabilities`` 的 ``note`` 返回给前端，而 note 来自插件上游
响应。上游把错误正文回显为凭据明文时（GitHub 401 / Metaso HTTP 200 业务错误），
明文会原样穿到界面。

运行：.venv/bin/python tests/test_capabilities_redact.py
"""
import contextlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-caps-redact-"))

from backend import paths as _paths  # noqa: E402

_ORIGINAL_PATHS = {
    "override": _paths._data_dir_override,
    "data_dir": None,
    "db_path": None,
}

# 日志等模块在导入时固化目录；先重定向数据目录，避免写真实 data/。
_paths._data_dir_override = SANDBOX

from backend import database as db  # noqa: E402

_ORIGINAL_PATHS["data_dir"] = db.DATA_DIR
_ORIGINAL_PATHS["db_path"] = db.DB_PATH


def _activate_sandbox(reset=False):
    """把 db 全局路径指回本模块沙箱并重建连接（同 test_credential_update）。"""
    _paths._data_dir_override = SANDBOX
    db.DATA_DIR = SANDBOX
    db.DB_PATH = SANDBOX / "credentials.db"
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
    db._conn = None
    if reset:
        for suffix in ("", "-wal", "-shm"):
            (SANDBOX / f"credentials.db{suffix}").unlink(missing_ok=True)
    db.init_db()


_activate_sandbox()

from backend import anonymous, api, crypto, logger, plugin_manager  # noqa: E402

_ORIGINAL_PATHS["state_file"] = plugin_manager.STATE_FILE
_ORIGINAL_PATHS["state_cache"] = plugin_manager._state_cache
_ORIGINAL_PATHS["state_mtime"] = plugin_manager._state_mtime
_ORIGINAL_PATHS["loaded_modules"] = dict(plugin_manager._loaded_modules)
_ORIGINAL_PATHS["log_dir"] = logger.LOG_DIR
_ORIGINAL_PATHS["log_file"] = logger.LOG_FILE

logger.LOG_DIR = SANDBOX / "logs"
logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"


def _repo_default(value, fallback):
    """导入前值若落在测试临时目录，退化为仓库默认。"""
    if value is None:
        return fallback
    try:
        resolved = Path(value).resolve()
    except (OSError, TypeError):
        return fallback
    for root in (Path(tempfile.gettempdir()), ROOT / "tmp"):
        try:
            resolved.relative_to(root.resolve())
        except (OSError, ValueError):
            continue
        return fallback
    return value


def setup_module():
    _activate_sandbox(reset=True)
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None
    plugin_manager._redact_record_cache.clear()
    # 只同步注册表，需要哪个插件再由 get_module 懒加载。
    plugin_manager.sync_plugins(load_modules=False)
    anonymous.set_enabled(False)
    salt = crypto.generate_salt()
    api._set_key(crypto.derive_key("test-password", salt))


def teardown_module():
    api._set_key(None)
    if getattr(db, "_conn", None) is not None:
        db._conn.close()
        db._conn = None
    default_dir = _paths.default_data_dir()
    _paths._data_dir_override = _repo_default(_ORIGINAL_PATHS["override"], None)
    db.DATA_DIR = _repo_default(_ORIGINAL_PATHS["data_dir"], default_dir)
    db.DB_PATH = _repo_default(
        _ORIGINAL_PATHS["db_path"], default_dir / "credentials.db")
    plugin_manager.STATE_FILE = _repo_default(
        _ORIGINAL_PATHS["state_file"], plugin_manager.PLUGINS_DIR / ".state.json")
    plugin_manager._state_cache = _ORIGINAL_PATHS["state_cache"]
    plugin_manager._state_mtime = _ORIGINAL_PATHS["state_mtime"]
    plugin_manager._redact_record_cache.clear()
    logger.LOG_DIR = _repo_default(_ORIGINAL_PATHS["log_dir"], default_dir / "logs")
    logger.LOG_FILE = _repo_default(
        _ORIGINAL_PATHS["log_file"], logger.LOG_DIR / "keyrealm.log")
    plugin_manager._loaded_modules.clear()
    plugin_manager._loaded_modules.update(_ORIGINAL_PATHS["loaded_modules"])
    shutil.rmtree(SANDBOX, ignore_errors=True)


# ── 模拟上游 ──────────────────────────────────────────────

class FakeResponse:
    def __init__(self, status=200, payload=None, text=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload, ensure_ascii=False)
        else:
            self.text = ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class FakeClient:
    def __init__(self, handler):
        self.handler = handler

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        return self.handler("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self.handler("POST", url, kwargs)


@contextlib.contextmanager
def _client(module, fake):
    original = module.make_client
    module.make_client = lambda *a, **k: fake
    try:
        yield
    finally:
        module.make_client = original


def _create(credential_type: str, data: dict) -> dict:
    cred = api.create_credential(
        name=f"redact-{credential_type}", credential_type=credential_type,
        data=data, auto_verify=False,
    )
    assert cred.get("id"), cred
    return cred


def _caps_json(caps: dict) -> str:
    return json.dumps(caps, ensure_ascii=False)


# ── GitHub：401 错误正文回显 token ────────────────────────

def test_github_capabilities_note_redacts_token_echoed_in_401():
    token = "LEAKMARKER-gh-token-0123456789"
    cred = _create("dev_github", {"token": token, "notes": ""})
    module = plugin_manager.get_module("dev_github")
    assert module is not None

    body = json.dumps({"message": f"Bad credentials for {token}"})
    with _client(module, FakeClient(lambda *a, **k: FakeResponse(401, text=body))):
        caps = api.credential_capabilities(cred["id"])

    assert token not in _caps_json(caps), caps
    assert "***" in caps["note"], caps


def test_github_capabilities_normal_note_is_unchanged():
    token = "LEAKMARKER-gh-token-0123456789"
    cred = _create("dev_github", {"token": token, "notes": ""})
    module = plugin_manager.get_module("dev_github")
    assert module is not None

    body = json.dumps({"message": "Bad credentials"})
    with _client(module, FakeClient(lambda *a, **k: FakeResponse(401, text=body))):
        caps = api.credential_capabilities(cred["id"])

    assert "Bad credentials" in caps["note"], caps
    assert "***" not in caps["note"], caps


# ── Metaso：HTTP 200 业务错误正文回显 api_key ─────────────

def test_metaso_capabilities_note_redacts_api_key_echoed_in_200_body():
    api_key = "LEAKMARKER-metaso-key-9876543210"
    cred = _create("api_metaso", {
        "base_url": "https://metaso.cn/api/v1",
        "api_key": api_key,
        "notes": "",
    })
    module = plugin_manager.get_module("api_metaso")
    assert module is not None

    payload = {"errCode": 2005, "errMsg": f"API密钥无效：{api_key}"}
    with _client(module, FakeClient(lambda *a, **k: FakeResponse(200, payload=payload))):
        caps = api.credential_capabilities(cred["id"])

    assert api_key not in _caps_json(caps), caps
    assert "***" in caps["note"], caps


def test_metaso_capabilities_normal_note_is_unchanged():
    api_key = "LEAKMARKER-metaso-key-9876543210"
    cred = _create("api_metaso", {
        "base_url": "https://metaso.cn/api/v1",
        "api_key": api_key,
        "notes": "",
    })
    module = plugin_manager.get_module("api_metaso")
    assert module is not None

    payload = {"errCode": 2005, "errMsg": "API密钥无效"}
    with _client(module, FakeClient(lambda *a, **k: FakeResponse(200, payload=payload))):
        caps = api.credential_capabilities(cred["id"])

    assert "API密钥无效" in caps["note"], caps
    assert "***" not in caps["note"], caps


# ── 无插件记录时的兜底 ────────────────────────────────────

def test_redact_capabilities_result_falls_back_without_plugin_record():
    secret = "LEAKMARKER-fallback-123456"
    result = plugin_manager.redact_capabilities_result(
        "no_such_plugin_type",
        {"api_key": secret, "base_url": "https://example.test"},
        {"available": ["token"], "note": f"upstream echoed {secret}", "error": False},
    )
    assert secret not in result["note"], result
    assert "***" in result["note"], result
    # available 是操作 id 列表，原样保留。
    assert result["available"] == ["token"]
    assert result["error"] is False


if __name__ == "__main__":
    setup_module()
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            passed += 1
            print(f"PASS {t.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {t.__name__}: {exc}")
    teardown_module()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
