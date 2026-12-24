# 数据库设计

## 存储位置

数据库存放在**当前数据目录**（`paths.data_dir()`），默认是程序入口目录下的 `data/`：

```
<程序入口>/
├── keyrealm.conf.json     # 可选：{"data_dir": "…"}
└── data/                  # 默认数据目录
    ├── credentials.db        # 主数据库
    ├── credentials.db-wal    # WAL 日志（运行时）
    └── credentials.db-shm    # 共享内存（运行时）
```

查找顺序：CLI `--data-dir`（一次性）→ 入口目录 `keyrealm.conf.json` → 默认 `<入口>/data`。
配置里的相对路径按配置文件目录解析；命令行相对路径按 CWD 解析。

> `data/` 与 `keyrealm.conf.json` 均已加入 `.gitignore`。应用启动时自动创建当前数据目录；
> `plugins/` 与单实例锁**不随**数据目录移动。

SQLite 开启 WAL 模式，支持读写并发。连接参数固定为 `journal_mode=WAL`、
`synchronous=NORMAL`、`busy_timeout=5000`：WAL 下 NORMAL 仍保证库一致（进程崩溃不丢已
提交事务），只有整机断电可能回滚最后若干事务，换来的是单次 commit 从 ~4ms 降到 ~30µs
（批量导入 2000 条凭据由秒级降到亚秒级）。

---

## 表结构

### settings — 全局配置

```sql
CREATE TABLE settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

| key | 说明 | 示例值 |
|-----|------|--------|
| `schema_version` | 数据库结构版本（1.0 之前为整数 0–6，1.0 起为语义化版本） | `"1.0.0"` |
| `salt` | PBKDF2 盐值（base64） | `"a3f2..."` |
| `verify_token` | 主密码验证密文（base64） | `"x9k1..."` |
| `mcp_host` | MCP Server 监听地址（仅 IP / localhost，默认 `127.0.0.1`） | `"127.0.0.1"` |
| `mcp_port` | MCP Server 监听端口（1–65535，默认 `8765`；被占用时报错不自动换） | `"8765"` |
| `mcp_enabled` | 上次 MCP 开关（`"1"` = 桌面/Web 启动时自动恢复；CLI `mcp start` 成功写 1，停止写 0） | `"1"` |
| `tls_version` | 全局默认 TLS 版本（`auto` / `1.0` / `1.1` / `1.2` / `1.3`） | `"auto"` |
| `tls_verify` | 全局默认证书校验（`on` = 校验；空 / `off` = 不校验，默认） | `""` |
| `auto_verify` | 保存时自动验证 | `"true"` |
| `log_level` | 日志级别 | `"INFO"` |
| `verify_proxy` | **全局代理地址的快照**（由 `global_proxy_id` 解析后写入，供 `VAULT_PROXY` 环境变量那条老通道用） | `"socks5://127.0.0.1:10808"` |
| `global_proxy_id` | 全局默认代理在 `proxies` 表里的 id（**UUID 字符串**，空 = 直连） | `"a1eb5c2ac79c42af96011e770b7d78ca"` |
| `proxy_chains` | 代理链定义（JSON 数组：`[{"id":"chain_…","name":"…","members":["代理UUID", …]}]`；成员按顺序串联） | `[]` |
| `batch_concurrency` | 批量验证并发线程数（1–32，空 = 默认 8） | `"8"` |
| `verify_timeout` | 验证请求超时秒数（5–300，空 = 默认 20） | `"20"` |
| `close_action` | 关闭主窗口行为（ask / quit / background） | `"ask"` |
| `auto_lock_minutes` | 空闲自动锁定的分钟数（0 = 关闭；仅允许 0/1/5/10/15/30/60，其余按 0 处理） | `"0"` |
| `never_lock` | 不锁定（`"1"` = 空闲不锁且重启自动恢复；手动锁定仍会清除持久化密钥） | `"0"` |
| `light_mode` | 轻量模式（"1" = 最小化到托盘时释放界面文档；其余值一律按关闭处理） | `"0"` |
| `tree_order` | 凭据目录树的顺序清单（JSON：`{"categories": [...], "plugins": [...]}`）。只存**用户排过序的**那部分，未列到的（如新装插件）由前端按自然顺序追加到末尾 | `{"categories":["llm"],"plugins":["llm_deepseek"]}` |

> **刻意不入库的设置**：开机自启动。它的唯一事实来源是操作系统自启条目
> （Windows 注册表 Run / macOS LaunchAgent / Linux XDG autostart），`api.get_autostart()`
> 每次都去问系统；库里再存一份副本只会两边不一致。

---

### groups — 凭据分组

```sql
CREATE TABLE groups (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    description TEXT DEFAULT '',
    color       TEXT DEFAULT '#409EFF',   -- 前端标签颜色
    sort_order  INTEGER DEFAULT 0,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP   -- 分组自身记录最后编辑时间（新建时 = created_at）
);
```

> `updated_at` 只在**分组自身被编辑**时刷新（`create_group` 写入当前时间，`update_group`
> 的任意字段更新都会刷新，含仅调整 `sort_order`）；凭据增删 / 改所属分组不改分组的
> `updated_at`。排序由前端「分组管理」页按展示偏好完成，后端 `list_groups()` 仍按
> `sort_order, name` 返回。

---

### credentials — 凭据主表

```sql
CREATE TABLE credentials (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL,             -- 用户自定义名称（明文）
    credential_type  TEXT NOT NULL,             -- 插件类型标识，如 "llm_openai"、"api_firecrawl"
    group_id         INTEGER,                   -- 所属分组（NULL = 未分组）
    data_encrypted   TEXT NOT NULL,             -- AES-GCM 加密的 JSON（敏感字段）
    data_plain       TEXT DEFAULT '{}',         -- 明文 JSON（非敏感字段，如备注）
    status           TEXT DEFAULT 'unknown',    -- valid / restricted / invalid / error / unknown
    status_detail    TEXT DEFAULT '',           -- 验证返回的账号信息（JSON，如余额）；手动设置状态时为 {manual,message,manual_at}
    last_verified_at TIMESTAMP,                 -- 最后一次验证时间（无论结果）
    last_valid_at    TIMESTAMP,                 -- 最后一次验证通过时间（v2 新增）
    created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,  -- 添加时间
    updated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (group_id) REFERENCES groups(id) ON DELETE SET NULL
);

CREATE INDEX idx_credentials_type   ON credentials(credential_type);
CREATE INDEX idx_credentials_group  ON credentials(group_id);
CREATE INDEX idx_credentials_status ON credentials(status);

-- 时间排序索引：服务端分页按 created_at / updated_at / last_verified_at / last_valid_at
-- 排序时命中。普通升序索引可被反向扫描满足 ORDER BY … DESC, id DESC（id 即 rowid，
-- 索引项内部兜底），因此无需声明 DESC 索引。
CREATE INDEX idx_credentials_created_at    ON credentials(created_at);
CREATE INDEX idx_credentials_updated_at    ON credentials(updated_at);
CREATE INDEX idx_credentials_last_verified ON credentials(last_verified_at);
CREATE INDEX idx_credentials_last_valid    ON credentials(last_valid_at);
-- 状态筛选 + 按更新时间排序（list_credentials / 对话框候选清单的 updated_at 排序）走
-- 复合索引，避免先取状态全集再排序。
CREATE INDEX idx_credentials_status_updated ON credentials(status, updated_at);
```

**排序索引的用途**：凭据列表服务端分页（`api.list_credentials_page`，可用排序键见
`_PAGE_SORT_SQL`）与仪表盘的时间排序命中上述四个时间索引，避免全表扫描后再建临时
B 树；`(status, updated_at)` 服务 `list_credentials` / 候选清单按状态筛选后按更新时间
排序的查询（凭据页默认排序是 `created_at`）。2 万行实测深翻页约 70ms → 1ms，索引约占
每 2 万行 +3MB。

**既有库补建与 ANALYZE 评估**：4 个索引都是 `CREATE INDEX IF NOT EXISTS`，既有库下次
启动时自动补建（约 0.1s/2 万行），不需要迁移脚本。对这些查询做过 `EXPLAIN QUERY PLAN`
与 ANALYZE 对照：统计信息（`sqlite_stat1`）没有带来可观测收益，索引已足以让排序 / 筛选
直接命中，因此**不在启动时维护 ANALYZE**，省去每次启动对统计表的额外写入。

**data_encrypted 示例**（解密后）：
```json
{
  "api_key": "sk-xxxxxxxxxxxxxxxx",
  "base_url": "https://api.openai.com/v1"
}
```

**data_plain 示例**：
```json
{
  "notes": "生产环境主账号"
}
```

> **LLM 类**凭据还会在 `data_plain` 里带两个**可选**字段（非敏感，逐条凭据独立配置）：
> `probe_chat`（布尔，余额未知时是否发一次最小对话探测欠费，默认 false）与
> `probe_model`（字符串，探测模型，空 = 自动选）。见 `docs/PLUGIN_GUIDE.md` 第 2.4 节。
>
> **所有类别**的凭据还可能带两个代理保留键（同样非敏感）：`_proxy_mode`
> （`global` / `proxy` / `direct`）与 `_proxy_id`（`mode=proxy` 时有效）。
> 放进 `data` 而不另建表，是为了让四条验证路径（单条 / 批量 / MCP / 流式）都不必改签名
> ——`data` 本来就会原样交到插件手里。见 `docs/ARCHITECTURE.md` 的「按调用生效的代理」。

> 设计原则：`data_encrypted` 存放密钥类敏感字段；`data_plain` 存放展示类非敏感字段，避免每次列表查询都需要解密。
> 不再维护独立的验证历史表：只保留 `created_at`（添加时间）、`last_verified_at`、`last_valid_at` 三个时间戳。

---

### plugins — 插件注册表

```sql
CREATE TABLE plugins (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    version         TEXT NOT NULL,
    author          TEXT DEFAULT '',       -- 留档：来自 manifest 的 author；当前无读取方（故意保留，别再当死列）
    description     TEXT DEFAULT '',
    credential_type TEXT NOT NULL UNIQUE,  -- 插件唯一标识，如 "llm_openai"
    icon            TEXT DEFAULT '🔑',     -- emoji 或插件目录内图片文件名（如 logo.png）
    fields_schema   TEXT NOT NULL,         -- JSON：字段定义（来自 manifest.json）
    plugin_path     TEXT NOT NULL,         -- **相对 plugins/ 的路径**（如 llm/openai）；绝对路径会被程序目录钉死
    category        TEXT DEFAULT '',       -- 类别目录名（llm / api / dns / …，空 = 根级平铺插件）
    category_name   TEXT DEFAULT '',       -- 类别显示名（来自 category.json）
    enabled         INTEGER DEFAULT 1,    -- plugins/.state.json 的只读镜像（不是功能闸门，见「迁移策略」）
    batch_verify    INTEGER DEFAULT 1,    -- 1=参与批量验证；0=禁用（仅手动，v3 新增）
    installed_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP  -- 留档：安装时间；当前无读取方（故意保留）
);
```

> 插件不再区分「内置 / 外置」，全部来自 `plugins/` 目录。
> **`plugins.enabled` 只是 `plugins/.state.json` 的只读镜像**：插件启用/禁用由该状态文件决定，
> `sync_plugins()` 每次扫描把它镜像进这一列；`get_plugin_by_type()` 查询**不按 `enabled` 过滤**，
> 真正的功能闸门是 `plugin_manager.get_module()`（禁用即返回 `None`）。

**fields_schema 示例**（llm_openai 子插件）：
```json
[
  {
    "key": "base_url",
    "label": "Base URL",
    "type": "url",
    "required": false,
    "default": "https://api.openai.com/v1",
    "sensitive": false
  },
  {
    "key": "api_key",
    "label": "API Key",
    "type": "password",
    "required": true,
    "sensitive": true
  },
  {
    "key": "notes",
    "label": "备注",
    "type": "textarea",
    "required": false,
    "sensitive": false
  }
]
```

---

### proxies — 代理注册表

```sql
CREATE TABLE IF NOT EXISTS proxies (
    id          TEXT PRIMARY KEY,       -- UUID（见下）；**不是**自增整数
    name        TEXT NOT NULL,          -- 用户取的名字，仅用于展示
    url         TEXT NOT NULL,          -- http:// / https:// / socks4:// / socks5:// / socks5h://
    sort_order  INTEGER DEFAULT 0,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

> **其它模块一律按 `id` 引用代理**，不传名字、也不传地址：全局默认存
> `settings.global_proxy_id`，每条凭据存自己 `data` 里的 `_proxy_mode` / `_proxy_id`。
> 删除某个代理后，引用它的凭据会在解析时回退到全局（不报错）。
>
> **id 为什么用 UUID 而不是自增整数**：自增只在单个库里唯一。备份导入时代理是**原样沿用
> 源库 id** 重建的，一旦 id 变了，凭据/预设里的 `_proxy_id` 就会静默悬空 → 回落直连
> ——界面上代理名还好好显示着，症状是「配了代理却完全不生效」。UUID 跨库稳定，这类问题从根上消失。
> 老库（整型主键）在 `init_db` 的 v5 迁移里**重建该表**（旧行丢弃，`global_proxy_id` 一并清空；
> 1.0 前不做数据迁移，重加一次代理即可）。

---

### preset_defaults — 类别 / 插件默认设置

```sql
CREATE TABLE IF NOT EXISTS preset_defaults (
    scope       TEXT NOT NULL,          -- 'category' | 'plugin'
    scope_key   TEXT NOT NULL,          -- 类别目录名（llm / dns / …）或 credential_type
    values      TEXT NOT NULL DEFAULT '{}',   -- JSON：{"base_url": "...", "_proxy_mode": "direct", ...}
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (scope, scope_key)
);
```

> 新建凭据时的预填值，按「**插件级 > 类别级 > manifest 的 field.default**」继承。
> `values` 是**明文列**，因此敏感字段永远不写入（写入 / 读取 / 注入三处各剔一次，
> 见 `backend/preset_store.py`）。键里可以带代理保留键 `_proxy_mode` / `_proxy_id`。
> 继承在**读取时**按目标插件的可预设字段再过滤一次：类别级设了某键、但该子插件没有这个
> 字段时会自动丢掉，不会把未知键塞进凭据数据。

---

### mcp_permissions — MCP 工具全局权限

```sql
CREATE TABLE mcp_permissions (
    tool_name   TEXT PRIMARY KEY,
    enabled     INTEGER DEFAULT 0,   -- 默认关闭，需用户手动开启
    description TEXT DEFAULT '',
    updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

**初始工具列表**（共 20 个）：

| tool_name | 默认 | 说明 |
|-----------|------|------|
| `vault_list_credentials` | ✅ 开 | 列出凭据（不含敏感字段明文） |
| `vault_get_credential` | ❌ 关 | 获取单条凭据详情 |
| `vault_create_credential` | ❌ 关 | 创建凭据 |
| `vault_update_credential` | ❌ 关 | 修改凭据 |
| `vault_delete_credential` | ❌ 关 | 删除凭据 |
| `vault_verify_credential` | ✅ 开 | 触发验证 |
| `vault_batch_verify` | ❌ 关 | 批量验证（可按 `credential_ids` 点名） |
| `vault_list_groups` | ✅ 开 | 列出分组 |
| `vault_create_group` | ❌ 关 | 创建分组 |
| `vault_delete_group` | ❌ 关 | 删除分组（组内凭据保留，仅解除归属） |
| `vault_list_plugins` | ✅ 开 | 列出插件 |
| `vault_get_secret` | ❌ 关 | 获取解密后的敏感字段（高危） |
| `vault_export_backup` | ❌ 关 | 导出备份（高危；`encrypted=false` 会把密钥明文写出） |
| `vault_import_credentials` | ❌ 关 | 导入凭据（高危：从备份文档合并入库、可能覆盖偏好设置） |
| `vault_list_proxies` | ✅ 开 | 列出验证代理与当前全局默认 |
| `vault_create_proxy` | ❌ 关 | 新增验证代理 |
| `vault_update_proxy` | ❌ 关 | 修改验证代理 |
| `vault_delete_proxy` | ❌ 关 | 删除验证代理 |
| `vault_set_global_proxy` | ❌ 关 | 设置全局默认代理（改为直连也会影响所有跟随全局的凭据） |
| `vault_test_proxy` | ❌ 关 | 实测代理连通性（会真实发出一次外网请求） |

> **启动时的同步规则**（`database._seed_mcp_permissions`）：每次启动按上表校准本表 ——
> 新工具插入、已下线的工具删除；**已存在工具的 `description` 会同步为源码默认值**
> （改了文案的老库下次启动即自动追上），但 **`enabled` 不动**，始终以用户在 MCP 设置页的开关为准。

---

### MCP Token —— 存在 `settings` 里（不再单开表）

全局**只有一个** Token，也不需要生命周期（撤销 / 过期 / 最后使用时间），所以不单独建表，
只往 `settings` 写两条键：

| key | 值 | 说明 |
|---|---|---|
| `mcp_token_hash` | `SHA-256(token)` | 鉴权比对用，**不存明文** |
| `mcp_token_prefix` | Token 前 8 位 | 界面展示（如 `kr_a3f2`） |

**Token 格式**：`kr_` + 32 位随机十六进制，共 35 字符。

```
kr_a3f2b1c9d8e7f6a5b4c3d2e1f0a9b8c7
   └────────────── 32 hex ──────────────┘
```

**鉴权流程**：
```
Agent 请求 Header: Authorization: Bearer kr_a3f2...
    │
    ▼ SHA-256("kr_a3f2...") → token_hash
    │
    ▼ 与 settings.mcp_token_hash 常量时间比对（hmac.compare_digest）
    │
    ├── 不匹配 → 401 invalid_token
    └── 匹配 → 再看全局 mcp_permissions 是否开启该工具 → 允许 / 拒绝
```

> 工具权限**只有**全局 `mcp_permissions` 一层。早先的「Token 级范围（`tools_allowed`）」没有配置
> 入口、恒为空，已随这张表一起删掉（见迁移 `m_1.1.0__to_1.2.0.py`）。
> 当前界面与 API 均未提供设置该字段的入口，实际恒为 `[]`（= 继承全局）；鉴权层保留该能力。

---

### mcp_operation_logs — MCP 操作审计

```sql
CREATE TABLE mcp_operation_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    client_ip   TEXT NOT NULL DEFAULT '',   -- 调用来源 IP（带 XFF 时附注）
    tool        TEXT NOT NULL,              -- MCP 工具名，如 vault_create_credential
    operation   TEXT NOT NULL DEFAULT '',   -- 中文操作描述
    params      TEXT NOT NULL DEFAULT '{}', -- 已脱敏的调用参数 JSON
    result      TEXT NOT NULL DEFAULT '',   -- 已脱敏的返回结果 JSON
    status      TEXT NOT NULL DEFAULT 'ok',
    message     TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0
);
```

每条 MCP 工具调用由 `backend/mcp_audit.py` 的包装层写入；来源 IP 由 SSE 鉴权中间件注入，
敏感键名与插件声明的敏感字段值（以及 `vault_get_secret` 返回的密文）在落库前替换为 `***`，
只保留最近 5000 条。日志页的「MCP 操作日志」板块读取此表：列表接口只取 `substr(params,1,200)`
与 `substr(result,1,200)` 预览，展开行时按 id 读取完整内容；保留清理按 rowid 区间删除。

---

### schedules — 定时验证计划

```sql
CREATE TABLE schedules (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    trigger_type   TEXT NOT NULL,     -- interval / cron
    trigger_args   TEXT NOT NULL,     -- JSON：{"hours": 24} 或 {"cron": "0 2 * * *"}
    target_scope   TEXT DEFAULT 'all', -- all / group / type / credentials
    target_id      INTEGER,           -- group_id 或 credential_type（scope=credentials 时为 NULL）
    credential_ids TEXT DEFAULT '[]', -- scope='credentials' 时勾选的具体凭据 id，JSON 数组；其它 scope 为空数组
    enabled        INTEGER DEFAULT 1,
    last_run_at    TIMESTAMP,
    next_run_at    TIMESTAMP,
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

> `target_id` 是**多态字段**：`scope='group'` 存分组 id（int），`scope='type'` 存凭据类型名（str）。
> `credential_ids` 只在 `scope='credentials'` 时有值，由前端「目录树勾选」得到（与「备份 → 仅选中的凭据」
> 用同一个组件 `CredentialTreePicker.vue`）。DAO 层读写都经 `_parse_id_list()` 归一为 **int 列表**
> （存储层是 JSON 文本，与 `trigger_args` 同一套约定）；坏值丢弃而非抛错。

---

## ER 图

```
settings (key-value)

groups
  └── credentials (group_id FK)

plugins (credential_type ←→ credentials.credential_type)

mcp_permissions (tool_name)          ← 全局工具开关（MCP 的唯一权限层）

mcp_operation_logs (id)              ← MCP 工具调用审计（参数脱敏）

schedules (target_id → groups.id 或 NULL；credential_ids → 勾选的凭据 id 列表)
```

---

## 迁移策略

`settings.schema_version` 记录当前版本（当前为 **1.2.7**）。1.0 之前该值是整数（0–6），1.0 起
改为语义化版本字符串（读到非整数即说明是 1.0+）。

> 1.0 起的结构/数据变化由 `scripts/migrations/` 逐级处理（应用不再自动迁移）。最近三跳：
> `1.2.4 → 1.2.5` 是百度人脸插件类型改名：同步更新 `credentials.credential_type`、
> 定时计划、插件级默认设置与 `.state.json`；`1.2.5 → 1.2.6` 把插件目录从
> `api/baidu_face` 迁到 `api/baidu_ai`，确认新目录就位后删除旧目录并更新 `plugin_path`；
> `1.2.6 → 1.2.7` 给 `groups` 新增 `updated_at`，存量行用 `created_at` 回填。
> 旧备份导入由 `backend/data_upgrades.py` 的类型别名归一。

下列几段只服务 1.0 之前的旧库，已冻结，
应用内不再新增自动迁移：

- **v1 → v2**：`credentials` 新增 `last_valid_at`；`plugins` 新增 `category` / `category_name`；
  凭据类型从整包命名（`llm_api_key` / `api_service`）迁移为子插件命名
  （`llm_<vendor>` / `api_<service>`）；回填 `last_valid_at`；删除 `verification_history` 表；
  移除 `vault_install_plugin` 权限记录。
- **v2 → v3**：`plugins` 新增 `batch_verify`（默认 1）；`settings` 新增 `verify_proxy`（验证代理）。
- **v3 → v4**：插件不再区分内置/外置，移除 `plugins.is_builtin`。
- **v4 → v5**：代理 id 由自增整数改为 UUID。
- **v5 → v6**：`schedules` 新增 `credential_ids`（默认 `'[]'`）—— 定时计划可只验证**勾选的具体凭据**
  （`target_scope='credentials'`）。老库按 `PRAGMA table_info` 判存在后补列，已有计划读作空数组。

> **`plugins.enabled` 的语义变更**：它已由「功能闸门」**降级为只读镜像**——插件的启用/禁用改由
> `plugins/.state.json` 决定，`sync_plugins()` 在每次扫描时把该状态文件镜像进这一列；
> `get_plugin_by_type()` **不按 `enabled` 过滤**。因此**禁用插件不影响其凭据的读写与备份导入**。
