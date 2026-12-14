"""性能相关行为测试（不联网）：DB 调优 / 列表省列 / 图标下采样 / 插件懒加载。

运行：.venv/bin/python tests/test_perf_paths.py
"""
import base64
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _testutil import repo_default as _repo_default  # noqa: E402

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-perf-"))

from backend import paths as _paths  # noqa: E402

# 导入前的仓库级路径快照；teardown 先复原、再删沙箱，避免同进程聚合测试
# 残留指向已删除目录的全局状态。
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
    """把 db 全局路径指回本模块沙箱并重建连接。

    pytest 会先导入同批所有测试模块、再逐个执行；上一个模块可能已经打开了指向
    其它数据库（甚至真实 data/）的连接。这里必须先关掉旧连接再 init_db()，
    否则 get_conn() 会继续复用旧库。setup_module 里会再次调用，防止前一个模块
    的 teardown 已经把全局路径复原成仓库默认值。

    reset=True 用于 setup：同批里未隔离的模块可能在本模块导入后、setup 前就用
    本模块的沙箱库跑过（因为 db 全局路径是共享的），先删库再建可避免读到它们
    写入的主密码等状态。
    """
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

from backend import api, logger, plugin_manager, tasks  # noqa: E402
from backend.crypto import encrypt_dict  # noqa: E402

_ORIGINAL_PATHS["loaded_modules"] = dict(plugin_manager._loaded_modules)
# 仓库级状态文件与导入期固化的日志/任务路径：先快照，teardown 复原。
_ORIGINAL_PATHS["state_file"] = plugin_manager.STATE_FILE
_ORIGINAL_PATHS["state_cache"] = (
    set(plugin_manager._state_cache) if isinstance(plugin_manager._state_cache, set)
    else plugin_manager._state_cache)
_ORIGINAL_PATHS["state_mtime"] = plugin_manager._state_mtime
_ORIGINAL_PATHS["log_dir"] = logger.LOG_DIR
_ORIGINAL_PATHS["log_file"] = logger.LOG_FILE
_ORIGINAL_PATHS["task_store"] = tasks._STORE

# 本文件在 setup_module 里再次确认沙箱路径；插件状态等也提前重定向，
# 避免读到仓库启停状态、也避免写回仓库。
plugin_manager.STATE_FILE = SANDBOX / ".state.json"
plugin_manager._state_cache = None
plugin_manager._state_mtime = None
# 日志 / 任务落盘同样重定向，避免写真实 data/ 或上一个模块残留的 /tmp 沙箱。
logger.LOG_DIR = SANDBOX / "logs"
logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"
tasks._STORE = SANDBOX / "tasks.json"


def setup_module():
    # 同批测试的其它模块可能已把全局路径改成自己的沙箱或复原成仓库默认值；
    # 执行前重新指回本模块沙箱并重建连接；先清掉可能被其它模块用过的库。
    _activate_sandbox(reset=True)
    plugin_manager.STATE_FILE = SANDBOX / ".state.json"
    plugin_manager._state_cache = None
    plugin_manager._state_mtime = None
    logger.LOG_DIR = SANDBOX / "logs"
    logger.LOG_FILE = logger.LOG_DIR / "keyrealm.log"
    tasks._STORE = SANDBOX / "tasks.json"


def teardown_module():
    # 先复原全局路径/插件缓存，再删沙箱。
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
    logger.LOG_DIR = _repo_default(_ORIGINAL_PATHS["log_dir"], default_dir / "logs")
    logger.LOG_FILE = _repo_default(
        _ORIGINAL_PATHS["log_file"], logger.LOG_DIR / "keyrealm.log")
    tasks._STORE = _repo_default(
        _ORIGINAL_PATHS["task_store"], default_dir / "tasks.json")
    plugin_manager._loaded_modules.clear()
    plugin_manager._loaded_modules.update(_ORIGINAL_PATHS["loaded_modules"])
    # 复原后必须指回仓库默认值，而不是已删除的 /tmp 沙箱。
    assert _paths._data_dir_override is None, _paths._data_dir_override
    assert db.DATA_DIR == default_dir, db.DATA_DIR
    assert db.DB_PATH == default_dir / "credentials.db", db.DB_PATH
    assert plugin_manager.STATE_FILE == plugin_manager.PLUGINS_DIR / ".state.json", (
        plugin_manager.STATE_FILE)
    assert logger.LOG_DIR == default_dir / "logs", logger.LOG_DIR
    assert tasks._STORE == default_dir / "tasks.json", tasks._STORE
    shutil.rmtree(SANDBOX, ignore_errors=True)


def _ensure_unlocked_key():
    """独立测试可能先于 setup 测试运行：按需初始化主密码并返回内存密钥。"""
    key = api._get_key()
    if key is None:
        result = api.setup_master_password("perf-pass")
        assert result.get("ok"), result
        key = api._get_key()
    assert key
    return key


def test_wal_normal_synchronous_and_busy_timeout():
    conn = db.get_conn()
    # synchronous: 0=OFF 1=NORMAL 2=FULL；WAL 下用 NORMAL 换取 100x 的写入吞吐
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_list_credentials_can_skip_encrypted_blob():
    api.setup_master_password("perf-pass")
    with patch.object(plugin_manager, "validate_credential", lambda *a, **k: []):
        db.create_credential(
            name="perf-1", credential_type="llm_deepseek",
            data_encrypted=encrypt_dict(api._get_key(), {"api_key": "sk-x"}),
            data_plain={"notes": "n"},
        )
    full = db.list_credentials()
    assert full and full[0]["data_encrypted"]
    light = db.list_credentials(include_data=False)
    assert light and "data_encrypted" not in light[0]
    assert "data_plain" not in light[0]
    # 聚合需要的字段仍在
    assert light[0]["status"] == full[0]["status"]
    assert light[0]["name"] == "perf-1"


def test_list_credentials_plain_only_skips_encrypted_column():
    """MCP 列表只要公开字段：保留 data_plain、不读密文列。"""
    light = db.list_credentials(include_encrypted=False)
    assert light
    assert "data_encrypted" not in light[0]
    assert light[0]["data_plain"] == {"notes": "n"}
    assert light[0]["name"] == "perf-1"


def test_icon_downscaled_and_disk_cached():
    from PIL import Image

    src = SANDBOX / "big-logo.png"
    image = Image.new("RGBA", (400, 400), (30, 120, 220, 255))
    image.save(src)
    original_size = src.stat().st_size
    plugin_manager._icon_image_cache.clear()
    plugin_manager._icon_lift_cache.clear()
    record = {"credential_type": "perf_icon", "icon": "logo.png", "plugin_path": "."}
    with patch.object(plugin_manager, "_icon_path", lambda _record: src):
        data_url = plugin_manager.get_icon_image(record)
        assert data_url.startswith("data:image/webp;base64,")
        size = len(base64.b64decode(data_url.split(",", 1)[1]))
        assert size < original_size / 2, (size, original_size)
        # 第二次走内存缓存，返回同一结果
        assert plugin_manager.get_icon_image(record) == data_url
    # 位图缓存统一落在带版本号的目录里，扩展名反映编码格式（WebP）
    assert list((SANDBOX / ".icon_cache" / "v2").glob("*.webp"))


def test_sync_plugins_can_skip_module_imports():
    plugin_manager._loaded_modules.clear()
    plugin_manager.sync_plugins(load_modules=False)
    assert plugin_manager._loaded_modules == {}
    assert len(db.list_plugins()) >= 1
    # 真正用到时才懒加载单个插件
    module = plugin_manager.get_module("llm_deepseek")
    assert module is not None
    assert set(plugin_manager._loaded_modules) == {"llm_deepseek"}
    plugin_manager._loaded_modules.clear()


def test_has_actions_static_without_import():
    """插件页查询 has_actions 不应导入插件模块（76 个模块约 80ms / 数 MB）。

    只能拿**当前启用**的插件做静态断言：插件被 plugins/.state.json 禁用时
    has_actions 会直接返回 False，会让「无 actions」断言失去意义。
    """
    plugin_manager.sync_plugins(load_modules=False)
    plugin_manager._loaded_modules.clear()
    plugin_manager._plugin_source_cache.clear()
    enabled = [
        record["credential_type"]
        for record in db.list_plugins()
        if plugin_manager.is_plugin_enabled(record["credential_type"])
    ]
    with_actions = [
        t for t in enabled if "actions" in plugin_manager._plugin_source_names(t)
    ]
    without_actions = [
        t for t in enabled if "actions" not in plugin_manager._plugin_source_names(t)
    ]
    assert with_actions and without_actions, (with_actions, without_actions)
    assert plugin_manager.has_actions(with_actions[0]) is True
    assert plugin_manager.has_actions(without_actions[0]) is False
    assert plugin_manager._loaded_modules == {}


def test_server_side_paging_and_count():
    key = api._get_key()
    for i in range(25):
        db.create_credential(
            name=f"page-{i:02d}", credential_type="llm_moonshot",
            data_encrypted=encrypt_dict(key, {"api_key": f"sk-page-{i}"}),
            data_plain={"notes": ""},
        )
    first = api.list_credentials_page(
        credential_type="llm_moonshot", offset=0, limit=10,
        sort_field="created_at", sort_dir="asc")
    assert first["total"] == 25 and len(first["items"]) == 10
    assert [c["name"] for c in first["items"]] == [f"page-{i:02d}" for i in range(10)]
    assert all("data_encrypted" not in c for c in first["items"])

    last = api.list_credentials_page(
        credential_type="llm_moonshot", offset=20, limit=10,
        sort_field="created_at", sort_dir="asc")
    assert len(last["items"]) == 5

    desc = api.list_credentials_page(
        credential_type="llm_moonshot", offset=0, limit=3,
        sort_field="created_at", sort_dir="desc")
    assert [c["name"] for c in desc["items"]] == ["page-24", "page-23", "page-22"]

    assert api.count_credentials(credential_type="llm_moonshot")["total"] == 25
    assert api.count_credentials(credential_type="llm_moonshot", ungrouped=True)["total"] == 25
    assert api.count_credentials(credential_type="llm_moonshot", search="page-1")["total"] == 10


def test_credentials_sort_indexes_present():
    """分页 / 仪表盘排序所需的索引存在，且排序不再走临时 B 树。"""
    conn = db.get_conn()
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(credentials)")}
    required = {
        "idx_credentials_created_at",
        "idx_credentials_updated_at",
        "idx_credentials_last_verified",
        "idx_credentials_last_valid",
        "idx_credentials_status_updated",
    }
    assert required <= indexes, sorted(required - indexes)
    # 倒序 + id 兜底应能用索引反向扫描，不再 USE TEMP B-TREE FOR ORDER BY
    plans = {
        "created": "ORDER BY created_at DESC, id DESC LIMIT 50 OFFSET 0",
        "created_deep": "ORDER BY created_at DESC, id DESC LIMIT 50 OFFSET 10000",
        "updated": "ORDER BY updated_at DESC LIMIT 50",
        "last_verified": "ORDER BY last_verified_at DESC LIMIT 20",
        "last_valid": "ORDER BY last_valid_at DESC, id DESC LIMIT 50",
        "status_updated": "WHERE status='valid' ORDER BY updated_at DESC LIMIT 50",
    }
    for name, clause in plans.items():
        rows = conn.execute(
            f"EXPLAIN QUERY PLAN SELECT id FROM credentials {clause}").fetchall()
        detail = " ".join(str(r[3]) for r in rows).upper()
        assert "TEMP B-TREE" not in detail, (name, detail)


def test_lightweight_sort_keys_are_minimal():
    """名称/分组/状态排序只取轻量排序键：无凭据值、密文与掩码。"""
    key = _ensure_unlocked_key()
    group = db.create_group("perf-sort-group")
    cred = db.create_credential(
        name="sort-key-1", credential_type="llm_deepseek",
        data_encrypted=encrypt_dict(key, {"api_key": "sk-secret-value"}),
        data_plain={"notes": "visible", "base_url": "https://example.com"},
        group_id=group["id"],
    )
    db.update_credential(cred["id"], status="invalid",
                         status_detail={"manual": True, "message": "手动标记"})
    res = api.list_credential_sort_keys(search="sort-key-1")
    assert res["total"] == 1
    row = res["items"][0]
    assert row["id"] == cred["id"]
    assert row["name"] == "sort-key-1"
    assert row["credential_type"] == "llm_deepseek"
    assert row["group_id"] == group["id"]
    assert row["group_name"] == "perf-sort-group"
    assert row["status"] == "invalid"
    assert row["status_manual"] is True
    for forbidden in ("data_plain", "data_encrypted", "data_masked"):
        assert forbidden not in row


def test_page_by_ids_preserves_order_and_skips_missing():
    """第二段按 id 取当前页：顺序与请求一致、缺失 id 跳过、仍是已装饰行。"""
    plugin_manager.sync_plugins(load_modules=False)
    key = _ensure_unlocked_key()
    created = []
    for i in range(3):
        created.append(db.create_credential(
            name=f"by-id-{i}", credential_type="llm_deepseek",
            data_encrypted=encrypt_dict(key, {"api_key": f"sk-by-id-{i}"}),
            data_plain={"notes": ""},
        )["id"])
    wanted = [created[2], 999999, created[0]]
    rows = api.list_credentials_by_ids(wanted)
    assert [row["id"] for row in rows] == [created[2], created[0]]
    assert all("data_encrypted" not in row for row in rows)
    assert all("data_masked" in row for row in rows)
    # 空 / 非列表参数安全返回空列表
    assert api.list_credentials_by_ids([]) == []
    assert api.list_credentials_by_ids(None) == []


def test_light_sort_payload_reduced_against_full_rows():
    """2000 条量级下，轻量排序行 JSON 体积应远小于全量已装饰行（≥70% 降幅）。"""
    key = _ensure_unlocked_key()
    # 复用同一份密文 / 明文，避免逐条加密拖慢测试；体积特征与真实行一致
    blob = encrypt_dict(key, {"api_key": "sk-" + "x" * 64})
    plain = {
        "notes": "生产环境主密钥，用于对接内部网关，请勿删除或外传。" * 3,
        "base_url": "https://api.internal.example.com/v1",
        "model": "deepseek-chat",
    }
    existing = api.count_credentials()["total"]
    target = 1200
    for i in range(max(0, target - existing)):
        db.create_credential(
            name=f"bulk-{i:04d}", credential_type="llm_deepseek",
            data_encrypted=blob, data_plain=plain,
        )
    full = api.list_credentials()
    light = api.list_credential_sort_keys()
    assert light["total"] == len(full) == api.count_credentials()["total"]
    full_bytes = len(json.dumps(full, ensure_ascii=False))
    light_bytes = len(json.dumps(light, ensure_ascii=False))
    ratio = light_bytes / max(1, full_bytes)
    assert ratio <= 0.30, (ratio, full_bytes, light_bytes)
    # 当前页（10 条）只取已装饰行，体积在轻量排序行的一小部分
    page_ids = [row["id"] for row in light["items"][:10]]
    page = api.list_credentials_by_ids(page_ids)
    page_bytes = len(json.dumps(page, ensure_ascii=False))
    assert page_bytes < light_bytes
    assert all("data_encrypted" not in row for row in page)
    # 超过 SQLite 绑定参数上限的分块路径：1200 个 id 仍按请求顺序完整返回
    all_ids = [row["id"] for row in light["items"]]
    bulk = api.list_credentials_by_ids(all_ids)
    assert len(bulk) == len(all_ids)
    assert [row["id"] for row in bulk] == all_ids
    print(f"    payload: full={full_bytes}B light={light_bytes}B "
          f"ratio={ratio:.1%} page10={page_bytes}B")


_CANDIDATE_FIXTURE = None


def _candidate_fixture():
    """造 30 条候选测试数据：两个分组 + 未分组，覆盖四种状态。

    名称统一带随机 token 前缀（可被 search 命中），类型也带 token 以免和其它
    用例的数据互相污染。进程内只建一次，各候选测试共用。
    """
    global _CANDIDATE_FIXTURE
    if _CANDIDATE_FIXTURE is not None:
        return _CANDIDATE_FIXTURE
    key = _ensure_unlocked_key()
    tag = uuid.uuid4().hex[:8]
    group_a = db.create_group(f"cand-group-a-{tag}")
    group_b = db.create_group(f"cand-group-b-{tag}")
    token = f"candcred-{tag}"
    types = (f"cand_type_a_{tag}", f"cand_type_b_{tag}")
    statuses = ("valid", "invalid", "error", "unknown")
    ids_by_status = {status: [] for status in statuses}
    grouped, ungrouped = [], []
    for i in range(30):
        # 每 3 条轮流落 group_a / group_b / 未分组；每 4 条轮流四种状态
        gid = (group_a["id"], group_b["id"], None)[i % 3]
        cred = db.create_credential(
            name=f"{token}-{i:02d}",
            credential_type=types[i % 2],
            data_encrypted=encrypt_dict(key, {"api_key": f"sk-{tag}-{i}"}),
            data_plain={"notes": f"fixture row {i}"},
            group_id=gid,
        )
        status = statuses[i % 4]
        update = {"status": status}
        if i == 1:
            # 候选人清单不应下发 status_detail，这里先写入一个用于验证
            update["status_detail"] = {"manual": True, "message": "手动标记"}
        db.update_credential(cred["id"], **update)
        ids_by_status[status].append(cred["id"])
        if gid is None:
            ungrouped.append(cred["id"])
        else:
            grouped.append((cred["id"], gid))
    _CANDIDATE_FIXTURE = {
        "token": token,
        "types": types,
        "group_a": group_a,
        "group_b": group_b,
        "ids_by_status": ids_by_status,
        "grouped": grouped,
        "ungrouped": ungrouped,
    }
    return _CANDIDATE_FIXTURE


def test_list_credential_candidates_shape_and_filters():
    """候选行只含最小字段；各筛选下 id 集合 / total 与 list_credentials 一致。"""
    fixture = _candidate_fixture()
    required = {"id", "name", "credential_type", "group_id", "status"}
    allowed = required | {"group_name"}

    res = api.list_credential_candidates()
    assert set(res) == {"items", "total"}
    assert res["total"] == api.count_credentials()["total"] == len(res["items"])
    for row in res["items"]:
        keys = set(row)
        assert required <= keys <= allowed, keys
        for forbidden in ("data_plain", "data_encrypted", "status_detail", "data_masked"):
            assert forbidden not in row, (row["id"], forbidden)
        assert not any(k.endswith("_masked") for k in row), row["id"]

    token = fixture["token"]
    # token 前缀只匹配本 fixture 的 30 条
    scoped = api.list_credential_candidates(search=token)
    assert scoped["total"] == 30 == len(scoped["items"])
    for status, ids in fixture["ids_by_status"].items():
        got = api.list_credential_candidates(status=status, search=token)
        assert {row["id"] for row in got["items"]} == set(ids), status

    # status / group_id / search / credential_type 逐个与 full 列表对比
    cases = [
        {"status": "valid"},
        {"status": "invalid", "search": token},
        {"group_id": fixture["group_a"]["id"]},
        {"group_id": fixture["group_b"]["id"], "status": "error"},
        {"search": token},
        {"credential_type": fixture["types"][0]},
        {"credential_type": fixture["types"][1], "status": "unknown"},
    ]
    for kwargs in cases:
        cand = api.list_credential_candidates(**kwargs)
        full = api.list_credentials(**kwargs)
        total = api.count_credentials(**kwargs)["total"]
        assert cand["total"] == total == len(cand["items"]), kwargs
        assert cand["total"] == len(full), kwargs
        assert {row["id"] for row in cand["items"]} == {row["id"] for row in full}, kwargs


def test_list_credential_candidates_group_name_presence():
    """有分组返回正确 group_name；未分组不下发（或为空）。"""
    fixture = _candidate_fixture()
    res = api.list_credential_candidates(search=fixture["token"])
    by_id = {row["id"]: row for row in res["items"]}
    assert fixture["grouped"] and fixture["ungrouped"]

    group_names = {
        fixture["group_a"]["id"]: fixture["group_a"]["name"],
        fixture["group_b"]["id"]: fixture["group_b"]["name"],
    }
    for cred_id, group_id in fixture["grouped"]:
        row = by_id[cred_id]
        assert row["group_id"] == group_id
        assert row["group_name"] == group_names[group_id]
    for cred_id in fixture["ungrouped"]:
        row = by_id[cred_id]
        assert row["group_id"] is None
        assert row.get("group_name") in (None, ""), row


def test_list_credential_candidates_orders_by_updated_at_then_id():
    """db 层排序 updated_at DESC, id DESC：同 updated_at 时按 id 倒序稳定。"""
    key = _ensure_unlocked_key()
    tag = uuid.uuid4().hex[:8]
    token = f"candorder-{tag}"
    ids = []
    for i in range(4):
        ids.append(db.create_credential(
            name=f"{token}-{i}",
            credential_type=f"cand_order_{tag}",
            data_encrypted=encrypt_dict(key, {"api_key": f"sk-order-{i}"}),
            data_plain={"notes": ""},
        )["id"])
    older = "2026-01-01T00:00:00+00:00"
    newer = "2026-01-02T00:00:00+00:00"
    conn = db.get_conn()
    conn.execute("UPDATE credentials SET updated_at=? WHERE id IN (?,?)",
                 (older, ids[0], ids[1]))
    conn.execute("UPDATE credentials SET updated_at=? WHERE id IN (?,?)",
                 (newer, ids[2], ids[3]))
    conn.commit()

    rows = db.list_credential_candidates(search=token)
    assert [row["id"] for row in rows] == [ids[3], ids[2], ids[1], ids[0]]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    try:
        for test in tests:
            try:
                test()
                print(f"  PASS  {test.__name__}")
                passed += 1
            except Exception as exc:  # noqa: BLE001
                print(f"  FAIL  {test.__name__}: {exc}")
                failed += 1
    finally:
        teardown_module()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
