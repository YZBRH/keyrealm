"""性能相关行为测试（不联网）：DB 调优 / 列表省列 / 图标下采样 / 插件懒加载。

运行：.venv/bin/python tests/test_perf_paths.py
"""
import base64
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SANDBOX = Path(tempfile.mkdtemp(prefix="keyrealm-perf-"))

from backend import database as db  # noqa: E402

db.DATA_DIR = SANDBOX
db.DB_PATH = SANDBOX / "credentials.db"
db.init_db()

from backend import api, plugin_manager  # noqa: E402
from backend.crypto import encrypt_dict  # noqa: E402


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
    """插件页查询 has_actions 不应导入插件模块（72 个模块约 80ms / 数 MB）。"""
    plugin_manager.sync_plugins(load_modules=False)
    plugin_manager._loaded_modules.clear()
    plugin_manager._plugin_source_cache.clear()
    assert plugin_manager.has_actions("llm_glm") is True
    assert plugin_manager.has_actions("api_fofa") is False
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
        shutil.rmtree(SANDBOX, ignore_errors=True)
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
