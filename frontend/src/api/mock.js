/**
 * 仅开发模式使用的内存 Mock 后端。
 *
 * 目的：在没有 pywebview 的普通浏览器里跑 `npm run dev` 时，前端仍然可以完整
 * 走通所有页面与交互，便于开发与联调。生产构建中该模块通过 `import.meta.env.DEV`
 * 守卫被完全摇树移除，不会出现在 dist 里。
 *
 * Mock 主密码：demo1234
 */

import { PLUGIN_ICON_IMAGES } from './pluginIcons'
import { MOCK_PLUGINS } from './mockPlugins'
import { STATUS_KEYS, STATUS_META } from '../utils/format'

const MOCK_PASSWORD = 'demo1234'
const LATENCY = 120

const delay = (ms = LATENCY) => new Promise((resolve) => setTimeout(resolve, ms))
const iso = (date = new Date()) => date.toISOString()
const daysAgo = (n) => iso(new Date(Date.now() - n * 86_400_000))
const minutesAgo = (n) => iso(new Date(Date.now() - n * 60_000))
const minutesDate = (n) => new Date(Date.now() - n * 60_000)

const LOG_LEVELS = ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
const LOG_LEVEL_VALUES = { DEBUG: 10, INFO: 20, WARNING: 30, ERROR: 40, CRITICAL: 50 }
const MOCK_LOG_FILE = '<开发模式>/data/logs/keyrealm.log'
const TLS_VERSIONS = ['auto', '1.0', '1.1', '1.2', '1.3']

/** 生成一行与后端格式一致的日志文本：YYYY-MM-DD HH:MM:SS [LEVEL] name: message */
function logLine(level, name, message, date = new Date()) {
  const pad = (n) => String(n).padStart(2, '0')
  const ts =
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  return `${ts} [${level}] ${name}: ${message}`
}

function emit(name, detail) {
  window.dispatchEvent(new CustomEvent(name, { detail }))
}

function clone(value) {
  return value == null ? value : JSON.parse(JSON.stringify(value))
}

/** 与后端 crypto.mask_secret 保持一致的掩码规则 */
function maskSecret(value) {
  const text = String(value || '')
  if (!text) return ''
  if (text.length <= 10) return `${text.slice(0, 2)}…`
  return `${text.slice(0, 6)}…${text.slice(-4)}`
}

// ── 插件目录 ────────────────────────────────────────────
// 数据不再手写：`mockPlugins.js` / `pluginIcons.js` 由 `scripts/gen_mock_assets.py`
// 从 plugins/ 目录现扫生成（与真实目录逐条一致，加插件后重跑即可）。
// 两份拆开是为了不把图标 data URL 在产物里重复存一遍。
function createState() {
  const groups = [
    { id: 1, name: '工作项目', description: '2026 年 Q4 核心项目', color: '#409EFF', sort_order: 0, created_at: daysAgo(30), updated_at: daysAgo(5), credential_count: 3 },
    { id: 2, name: '个人', description: '个人测试用途', color: '#67C23A', sort_order: 1, created_at: daysAgo(20), updated_at: daysAgo(2), credential_count: 2 },
    { id: 3, name: '基础设施', description: '云资源访问密钥', color: '#E6A23C', sort_order: 2, created_at: daysAgo(12), updated_at: daysAgo(1), credential_count: 1 },
  ]

  // 与后端 `list_plugins()` 同形：图标 data URL 从 PLUGIN_ICON_IMAGES 现拼
  // （emoji 图标的插件在该表里没有条目 → icon_image 为 null，前端回退显示 emoji）。
  const plugins = MOCK_PLUGINS.map((p) => ({
    ...p,
    icon_image: PLUGIN_ICON_IMAGES[p.credential_type] || null,
    installed_at: daysAgo(30),   // 产物里不写时间戳，避免每次生成都产生 diff
  }))

  const credentials = [
    { id: 1, name: 'OpenAI 生产账号', credential_type: 'llm_openai', group_id: 1, data_plain: { base_url: 'https://api.openai.com/v1', notes: '生产环境主账号' }, secret: 'sk-proj-demo-aaaaaaaaaaaaaaaa', status: 'valid', status_detail: { message: '验证通过', account_info: { balance: 2.419652, currency: 'USD', usage_rate: 0.5160696 }, duration_ms: 320 }, last_verified_at: minutesAgo(2), last_valid_at: minutesAgo(2), created_at: daysAgo(30), updated_at: minutesAgo(2) },
    { id: 2, name: 'Claude 主账号', credential_type: 'llm_anthropic', group_id: 1, data_plain: { base_url: 'https://api.anthropic.com', notes: '内部工具调用' }, secret: 'sk-ant-demo-bbbbbbbbbbbb', status: 'invalid', status_detail: { message: '401 Unauthorized', duration_ms: 210 }, last_verified_at: minutesAgo(60), last_valid_at: daysAgo(4), created_at: daysAgo(25), updated_at: minutesAgo(60) },
    { id: 3, name: 'DeepSeek 测试', credential_type: 'llm_deepseek', group_id: null, data_plain: { base_url: 'https://api.deepseek.com/v1', notes: '' }, secret: 'sk-demo-cccccccccccc', status: 'valid', status_detail: { message: '验证通过', account_info: { balance: 12.34, currency: 'CNY' }, duration_ms: 180 }, last_verified_at: minutesAgo(10), last_valid_at: minutesAgo(10), created_at: daysAgo(10), updated_at: minutesAgo(10) },
    { id: 4, name: 'Gemini 个人', credential_type: 'llm_gemini', group_id: 2, data_plain: { notes: '' }, secret: 'AIza-demo-dddddddddddd', status: 'error', status_detail: { message: '连接超时', duration_ms: 20000 }, last_verified_at: minutesAgo(180), last_valid_at: null, created_at: daysAgo(3), updated_at: minutesAgo(180) },
    { id: 5, name: 'Tavily 搜索', credential_type: 'api_tavily', group_id: 3, data_plain: { notes: '搜索 API' }, secret: 'tvly-demo-eeeeeeeeeeee', status: 'unknown', status_detail: {}, last_verified_at: null, last_valid_at: null, created_at: daysAgo(7), updated_at: daysAgo(7) },
    { id: 6, name: '硅基流动', credential_type: 'llm_siliconflow', group_id: 2, data_plain: { notes: '' }, secret: 'sk-demo-ffffffffffffff', status: 'valid', status_detail: { message: '验证通过', account_info: { balance: 8.5, currency: 'CNY' }, duration_ms: 260 }, last_verified_at: minutesAgo(45), last_valid_at: minutesAgo(45), created_at: daysAgo(5), updated_at: minutesAgo(45) },
    { id: 7, name: 'SMTP - QQ 邮箱', credential_type: 'mail_smtp', group_id: null, data_plain: { host: 'smtp.qq.com', port: 465, ssl: true, username: 'demo@qq.com' }, secret: 'authcode-demo', status: 'valid', status_detail: { message: '凭证有效：SMTP 登录成功', account_info: { smtp_account: 'demo@qq.com', smtp_server: 'smtp.qq.com' }, duration_ms: 300 }, last_verified_at: minutesAgo(30), last_valid_at: minutesAgo(30), created_at: daysAgo(2), updated_at: minutesAgo(30) },
    { id: 8, name: 'LiteLLM 企业网关', credential_type: 'llm_litellm', group_id: null, data_plain: { base_url: 'https://gateway.example.com/v1', notes: '' }, secret: 'sk-demo-litellm', status: 'valid', status_detail: { message: '验证通过', account_info: { usage_label: '已消耗 $1109.51', key_name: 'default' }, duration_ms: 260 }, last_verified_at: minutesAgo(5), last_valid_at: minutesAgo(5), created_at: daysAgo(6), updated_at: minutesAgo(5) },
    { id: 9, name: 'LiteLLM 团队', credential_type: 'llm_litellm', group_id: null, data_plain: { base_url: 'https://gateway.example.com/v1', notes: '' }, secret: 'sk-demo-litellm-team', status: 'valid', status_detail: { message: '验证通过', account_info: { usage_label: '已消耗 $12.35 / $100.00', key_name: 'team', budget_duration: '30d' }, duration_ms: 240 }, last_verified_at: minutesAgo(8), last_valid_at: minutesAgo(8), created_at: daysAgo(4), updated_at: minutesAgo(8) },
  ]

  // 与后端 `_seed_mcp_permissions` 同表同序（SQL 按 tool_name 排序），共 20 个工具。
  const mcpPermissions = [
    { tool_name: 'vault_batch_verify', enabled: false, description: '批量验证（可按 credential_ids 点名）' },
    { tool_name: 'vault_create_credential', enabled: false, description: '创建凭据' },
    { tool_name: 'vault_create_group', enabled: false, description: '创建分组' },
    { tool_name: 'vault_create_proxy', enabled: false, description: '新增验证代理' },
    { tool_name: 'vault_delete_credential', enabled: false, description: '删除凭据' },
    { tool_name: 'vault_delete_group', enabled: false, description: '删除分组（组内凭据保留，仅解除归属）' },
    { tool_name: 'vault_delete_proxy', enabled: false, description: '删除验证代理' },
    { tool_name: 'vault_export_backup', enabled: false, description: '导出备份' },
    { tool_name: 'vault_get_credential', enabled: false, description: '获取凭据详情' },
    { tool_name: 'vault_get_secret', enabled: false, description: '获取解密后的敏感字段（高危）' },
    { tool_name: 'vault_import_credentials', enabled: false, description: '导入凭据' },
    { tool_name: 'vault_list_credentials', enabled: true, description: '列出凭据' },
    { tool_name: 'vault_list_groups', enabled: true, description: '列出分组' },
    { tool_name: 'vault_list_plugins', enabled: true, description: '列出插件' },
    { tool_name: 'vault_list_proxies', enabled: true, description: '列出验证代理与当前全局默认' },
    { tool_name: 'vault_set_global_proxy', enabled: false, description: '设置全局默认代理' },
    { tool_name: 'vault_test_proxy', enabled: false, description: '实测代理连通性' },
    { tool_name: 'vault_update_credential', enabled: false, description: '修改凭据' },
    { tool_name: 'vault_update_proxy', enabled: false, description: '修改验证代理' },
    { tool_name: 'vault_verify_credential', enabled: true, description: '触发验证' },
  ]

  return {
    initialized: true,
    unlocked: false,
    mcpRunning: false,
    mcpHost: '127.0.0.1',
    mcpPort: 8765,
    groups,
    plugins,
    credentials,
    mcpPermissions,
    mcpToken: {
      id: 1,
      token_prefix: 'kr_a3f2',
      created_at: daysAgo(2),
      last_used_at: minutesAgo(2),
    },
    // 后台任务快照（字段与 backend/tasks.py 一致）
    tasks: [
      {
        id: 'mocktask0001', kind: 'download', title: '下载对象 reports/2026-Q3.zip',
        credential_id: 5, credential_type: 'api_tavily', action_id: 'download_object',
        status: 'running', current: 3145728, total: 8388608, text: '正在下载 37%',
        output: '', error: '', created_at: minutesAgo(3), finished_at: null,
        cancel_requested: false,
      },
      {
        id: 'mocktask0002', kind: 'download', title: '打包下载 assets/',
        credential_id: 5, credential_type: 'api_tavily', action_id: 'download_prefix',
        status: 'done', current: 5, total: 5, text: '',
        output: '已保存到 /home/demo/assets.zip', error: '',
        created_at: minutesAgo(70), finished_at: minutesAgo(65), cancel_requested: false,
      },
    ],
    // 类别 / 插件默认设置（键：`category:<名>` / `plugin:<credential_type>`）
    presetScopes: {},
    tlsVersion: 'auto',
    tlsVerify: '',
    updateToken: '',
    schedules: [
      { id: 1, name: '每日全量验证', trigger_type: 'cron', trigger_args: { hour: 2, minute: 0 }, target_scope: 'all', target_id: null, credential_ids: [], enabled: true, last_run_at: daysAgo(1), next_run_at: daysAgo(-1), created_at: daysAgo(20) },
      { id: 2, name: '工作分组巡检', trigger_type: 'interval', trigger_args: { hours: 6 }, target_scope: 'group', target_id: 1, credential_ids: [], enabled: false, last_run_at: null, next_run_at: null, created_at: daysAgo(10) },
      { id: 3, name: '重点凭据加密巡检', trigger_type: 'interval', trigger_args: { hours: 12 }, target_scope: 'credentials', target_id: null, credential_ids: [1, 3, 6], enabled: true, last_run_at: null, next_run_at: daysAgo(-0.5), created_at: daysAgo(4) },
    ],
    logLevel: 'INFO',
    closeAction: 'ask',
    autoLockMinutes: 0,
    neverLock: false,
    mockSshSessions: {},
    mockSshFiles: {},
    lightMode: false,
    secretPreview: true,
    anonymousMode: false,
    splashDisabled: false,
    splashAlways: false,
    splashClaimed: false,
    autostartEnabled: true,
    treeOrder: { categories: [], plugins: [] },
    // 代理注册表。id 是 **UUID 字符串**（与后端一致，其它模块一律按 id 引用），不是自增整数。
    proxies: [
      { id: 'a1eb5c2ac79c42af96011e770b7d78ca', name: '本地 v2rayN', url: 'socks5://127.0.0.1:10808', scheme: 'socks5', sort_order: 0, created_at: daysAgo(20) },
      { id: '3f7c1d90b25e4a6c8d0f2b7a91c3e5d4', name: '公司网关', url: 'http://10.0.0.8:7890', scheme: 'http', sort_order: 1, created_at: daysAgo(8) },
    ],
    globalProxyId: 'a1eb5c2ac79c42af96011e770b7d78ca',
    proxyChains: [],
    logs: [
      { level: 'INFO', text: logLine('INFO', 'main', '应用启动（frozen=False，日志级别=INFO，数据目录=…）', minutesDate(32)) },
      { level: 'DEBUG', text: logLine('DEBUG', 'backend.scheduler', '调度器已启动，加载 2 个计划', minutesDate(32)) },
      { level: 'INFO', text: logLine('INFO', 'backend.plugin_manager', `扫描到 ${plugins.length} 个子插件（${new Set(plugins.map((p) => p.category)).size} 个类别）`, minutesDate(30)) },
      { level: 'WARNING', text: logLine('WARNING', 'backend.api', '事件推送失败 vault:mcp_status: window not ready', minutesDate(14)) },
      { level: 'ERROR', text: logLine('ERROR', 'backend.scheduler', '加载计划失败 id=2: 触发器参数无效', minutesDate(6)) },
    ],
    mcpOperationLogs: [
      { id: 2, created_at: minutesAgo(3), client_ip: '127.0.0.1', tool: 'vault_list_credentials', operation: '查询凭据列表', params: '{"status": "invalid"}', result: '[]', status: 'ok', message: '', duration_ms: 18 },
      { id: 1, created_at: minutesAgo(10), client_ip: '127.0.0.1', tool: 'vault_create_credential', operation: '创建凭据', params: '{"credential_type": "llm_openai", "name": "示例", "data": {"api_key": "***"}}', result: '{"ok": true, "credential": {"id": 42, "name": "示例"}}', status: 'ok', message: '', duration_ms: 42 },
    ],
    sequence: 1000,
  }
}

export function createMockApi() {
  const state = createState()

  const nextId = () => ++state.sequence

  // ── 代理辅助 ────────────────────────────────────────────
  // 与 backend/proxy_store.py 同规则：必须带 scheme，且只认这五种；
  // id 用 32 位十六进制串（对齐后端的 `uuid4().hex`，不是自增整数）。
  const PROXY_SCHEMES = ['http', 'https', 'socks4', 'socks5', 'socks5h']
  const proxyScheme = (url) => {
    const m = /^([a-z0-9]+):\/\//i.exec(String(url || '').trim())
    return m ? m[1].toLowerCase() : ''
  }
  const proxyUrlError = (url) => {
    const raw = String(url || '').trim()
    if (!raw) return '代理地址不能为空'
    return PROXY_SCHEMES.includes(proxyScheme(raw)) ? '' : `代理地址不合法：${raw}`
  }
  const randomProxyId = () => {
    let out = ''
    while (out.length < 32) out += Math.floor(Math.random() * 0x10000).toString(16).padStart(4, '0')
    return out.slice(0, 32)
  }
  /** 等价于后端 `api.list_proxies()` 的返回：全量列表 + 当前全局默认。 */
  const proxySnapshot = () => {
    const globalId = state.globalProxyId
    const global = state.proxies.find((p) => p.id === globalId)
    const chainItems = state.proxyChains.map((c) => {
      const names = (c.members || []).map((id) => state.proxies.find((p) => p.id === id)?.name || id)
      return {
        id: c.id,
        name: c.name,
        url: names.join(' → '),
        scheme: 'chain',
        kind: 'chain',
        members: [...(c.members || [])],
        member_names: names,
        valid: true,
        error: '',
      }
    })
    const globalChain = chainItems.find((c) => c.id === globalId)
    return {
      ok: true,
      items: [...state.proxies.map((p) => ({ ...p, kind: 'proxy' })), ...chainItems],
      global_id: globalId ?? null,
      global_url: global ? global.url : (globalChain ? 'socks5://127.0.0.1:0' : ''),
      global_display: global ? global.url : (globalChain ? globalChain.url : ''),
    }
  }

  const groupName = (groupId) => {
    const group = state.groups.find((item) => item.id === groupId)
    return group ? group.name : null
  }

  const pluginOf = (credentialType) =>
    state.plugins.find((p) => p.credential_type === credentialType)

  // 与后端 plugin_manager.target_fields 同口径：同一把密钥指向不同目标不算重复。
  const TARGET_FIELD_KEYS = new Set([
    'host', 'port', 'username', 'base_url', 'url', 'endpoint', 'webhook_url',
    'domain', 'project_id', 'region', 'region_id', 'account_id', 'app_id',
    'appid', 'app_key', 'corpid', 'client_email', 'uid', 'enterprise_id',
    'api_id', 'dp_id', 'vendor',
  ])
  const LOWER_TARGET_KEYS = new Set(['host', 'domain', 'client_email'])
  const URL_TARGET_KEYS = new Set(['base_url', 'url', 'endpoint', 'webhook_url'])
  const targetFieldsOf = (plugin, data = {}) => {
    const fields = (plugin && plugin.fields_schema) || []
    const explicit = fields.filter((f) => f.identity)
    const chosen = explicit.length
      ? explicit
      : fields.filter((f) => !f.sensitive &&
          TARGET_FIELD_KEYS.has(String(f.key || '').toLowerCase()))
    const out = []
    for (const f of chosen) {
      const raw = data[f.key]
      if (raw == null || typeof raw === 'object') continue
      const key = String(f.key).toLowerCase()
      let value = String(raw).trim()
      if (!value) continue
      if (LOWER_TARGET_KEYS.has(key)) value = value.toLowerCase()
      if (URL_TARGET_KEYS.has(key)) value = value.replace(/\/+$/, '')
      out.push({ key: f.key, label: f.label || f.key, value })
    }
    return out
  }
  const targetKeyOf = (plugin, data = {}) =>
    JSON.stringify(targetFieldsOf(plugin, data).map((t) => [t.key, t.value]))

  // ── 默认设置 / TLS / 简易操作 的公共辅助 ─────────────────
  const RESERVED_KEYS = ['_proxy_mode', '_proxy_id', '_tls_version', '_tls_verify']

  /** 可预设字段：非敏感、未标 preset:false、不以 _ 开头（与后端 preset_store 同口径）。 */
  const presetableFields = (plugin) => (plugin?.fields_schema || []).filter(
    (f) => f.key && !String(f.key).startsWith('_') && !f.sensitive && f.preset !== false,
  )

  /** 类别级可预设字段 = 子插件并集，但任一个子插件里敏感 / 禁用的键一律排除（同后端）。 */
  const categoryPresetableFields = (category) => {
    const allowed = new Map()
    const banned = new Set()
    state.plugins
      .filter((p) => p.category === category)
      .forEach((plugin) => {
        (plugin.fields_schema || []).forEach((field) => {
          const key = field.key
          if (!key || String(key).startsWith('_')) return
          if (field.sensitive || field.preset === false) banned.add(key)
          else if (!allowed.has(key)) allowed.set(key, field)
        })
      })
    return [...allowed.values()].filter((field) => !banned.has(field.key))
  }

  const scopeStoreKey = (scope, scopeKey) => `${scope}:${scopeKey}`
  const scopeValuesOf = (scope, scopeKey) => state.presetScopes[scopeStoreKey(scope, scopeKey)] || {}

  /** 新建凭据时的默认值：插件级覆盖类别级，再按该插件可预设键过滤（含保留键）。 */
  const presetDefaultsFor = (credentialType) => {
    const plugin = pluginOf(credentialType)
    if (!plugin) return {}
    const merged = {
      ...scopeValuesOf('category', plugin.category),
      ...scopeValuesOf('plugin', credentialType),
    }
    const allowed = new Set([...presetableFields(plugin).map((f) => f.key), ...RESERVED_KEYS])
    return Object.fromEntries(
      Object.entries(merged).filter(([key]) => allowed.has(key)),
    )
  }

  /** 某凭据可用的简易操作（与 list_credential_actions / credential_capabilities 共用）。 */
  const credentialActionsFor = (cred) => {
    if (!cred) return []
    if (cred.credential_type === 'remote_ssh') {
      return [
        { id: 'console', name: 'SSH 控制台', kind: 'console' },
        { id: 'files', name: '文件管理', kind: 'files' },
      ]
    }
    if (cred.credential_type === 'mail_smtp') {
      return [{
        id: 'inbox', name: '查看收件箱', kind: 'list', submit: '拉取',
        columns: [
          { key: 'date', label: '时间', width: 160 },
          { key: 'from', label: '发件人' },
          { key: 'subject', label: '主题' },
          { key: 'attach', label: '附件', width: 60, type: 'tag' },
        ],
        empty_text: '收件箱是空的',
        fields: [
          { key: 'search', label: '搜索关键词', type: 'text', default: '', placeholder: '匹配主题或正文' },
          { key: 'folder', label: '文件夹', type: 'text', default: 'INBOX' },
          { key: 'imap_host', label: 'IMAP 主机', type: 'text', default: '', placeholder: '留空则按 smtp.* → imap.* 推导' },
          { key: 'imap_port', label: 'IMAP 端口', type: 'text', default: '993' },
        ],
      }]
    }
    const plugin = pluginOf(cred.credential_type)
    return plugin && plugin.has_actions
      ? [{ id: 'chat', name: '简单对话', kind: 'chat', model: 'mock-model' }]
      : []
  }

  /** 界面预览位置的脱敏出口：关闭预览时统一 ******（对齐后端 display_secret）。 */
  const displaySecret = (value) => (state.secretPreview ? maskSecret(value) : '******')

  /** 根据插件 fields_schema 计算敏感字段掩码（模拟后端 data_masked） */
  const maskedOf = (credential) => {
    const plugin = pluginOf(credential.credential_type)
    if (!plugin) return {}
    const masked = {}
    plugin.fields_schema
      .filter((f) => f.sensitive)
      .forEach((f) => {
        if (credential.secret) masked[f.key] = displaySecret(credential.secret)
      })
    return masked
  }

  const decorate = (credential) => ({
    group_name: groupName(credential.group_id),
    data_masked: maskedOf(credential),
    ...credential,
  })

  const recomputeCounts = () => {
    state.groups.forEach((group) => {
      group.credential_count = state.credentials.filter((item) => item.group_id === group.id).length
    })
    state.plugins.forEach((plugin) => {
      plugin.credential_count = state.credentials.filter((item) => item.credential_type === plugin.credential_type).length
    })
  }

  const requireUnlocked = () => {
    if (!state.unlocked) {
      const error = new Error('保险库已锁定')
      throw error
    }
  }

  const mockLog = (name, level, message) => {
    state.logs.push({ level, text: logLine(level, name, message) })
  }

  // 凭据列表的公共实现（list_credentials / 分页 / 计数共用）。
  // 注意不能写成 `this.list_credentials`：桥接层是 `const fn = bridge[method]; fn(...)`，
  // 方法调用时 this 是 undefined。
  const listAllCredentials = async (groupId = null, credentialType = null, status = null,
    search = null, credentialTypes = null) => {
    await delay()
    requireUnlocked()
    const keyword = search ? String(search).toLowerCase() : null
    const typeSet = Array.isArray(credentialTypes) && credentialTypes.length ? new Set(credentialTypes) : null
    const items = state.credentials
      .filter((item) => (groupId == null ? true : item.group_id === groupId))
      .filter((item) => (credentialType == null ? true : item.credential_type === credentialType))
      .filter((item) => (typeSet == null ? true : typeSet.has(item.credential_type)))
      .filter((item) => (status == null ? true : item.status === status))
      .filter((item) => {
        if (!keyword) return true
        const plugin = pluginOf(item.credential_type)
        const haystack = [item.name, item.credential_type, plugin ? plugin.name : '', groupName(item.group_id) || '']
          .join(' ')
          .toLowerCase()
        return haystack.includes(keyword)
      })
      .sort((a, b) => b.updated_at.localeCompare(a.updated_at))
    return clone(items.map(decorate))
  }

  const api = {
    // ── 认证 / 锁 ──────────────────────────────────────────
    async is_initialized() {
      await delay(30)
      return { initialized: state.initialized }
    },

    async is_unlocked() {
      await delay(30)
      return { unlocked: state.unlocked }
    },

    async setup_master_password(password) {
      await delay()
      if (!password || String(password).length < 8) {
        return { ok: false, message: '主密码至少需要 8 个字符' }
      }
      state.initialized = true
      state.unlocked = true
      return { ok: true, message: '保险库创建成功' }
    },

    async unlock(password) {
      await delay()
      if (String(password) !== MOCK_PASSWORD) {
        return { ok: false, message: '主密码错误，请重试' }
      }
      state.unlocked = true
      return { ok: true, message: '解锁成功' }
    },

    async lock_vault() {
      await delay(40)
      state.unlocked = false
      return { ok: true }
    },

    async change_master_password(oldPassword, newPassword) {
      await delay(200)
      if (String(oldPassword) !== MOCK_PASSWORD) {
        return { ok: false, message: '原密码错误' }
      }
      if (!newPassword || String(newPassword).length < 8) {
        return { ok: false, message: '新密码至少需要 8 个字符' }
      }
      return { ok: true, message: '主密码已更新，所有凭据已重新加密' }
    },

    // ── 凭据 ──────────────────────────────────────────────
    async list_credentials(groupId = null, credentialType = null, status = null, search = null, credentialTypes = null) {
      return listAllCredentials(groupId, credentialType, status, search, credentialTypes)
    },

    // 服务端分页（mock：内存里排序 + 切片，语义与真实后端一致）
    async list_credentials_page(groupId = null, credentialType = null, status = null,
      search = null, credentialTypes = null, offset = 0, limit = 50,
      sortField = 'created_at', sortDir = 'desc') {
      const all = await listAllCredentials(groupId, credentialType, status, search, credentialTypes)
      const key = sortField === 'last_verified' ? 'last_verified_at'
        : sortField === 'last_valid' ? 'last_valid_at' : 'created_at'
      const sign = String(sortDir).toLowerCase() === 'asc' ? 1 : -1
      all.sort((a, b) => sign * String(a[key] || '').localeCompare(String(b[key] || '')))
      return {
        items: all.slice(offset, offset + limit),
        total: all.length,
        offset,
        limit,
      }
    },

    // 轻量排序行（与真实后端同语义）：当前筛选下每条的排序键 + 行标识，
    // 不含 data_plain / secret / 掩码。
    async list_credential_sort_keys(groupId = null, credentialType = null, status = null,
      search = null, credentialTypes = null) {
      const all = await listAllCredentials(groupId, credentialType, status, search, credentialTypes)
      const items = all.map((item) => {
        const row = {
          id: item.id,
          name: item.name,
          credential_type: item.credential_type,
          group_id: item.group_id,
          status: item.status,
        }
        // 与真实后端一致：未分组不下发 group_name，仅手动标记才下发 status_manual。
        if (item.group_name != null) row.group_name = item.group_name
        if (item.status_detail && item.status_detail.manual) row.status_manual = true
        return row
      })
      return { items, total: items.length }
    },

    // 对话框候选清单（与真实后端同语义）：当前筛选下只回 id / 名称 / 类型 / 分组 / 状态，
    // 不含凭据值、掩码与 status_detail。批量验证 / 删除 / 去重对话框只用到这些字段。
    async list_credential_candidates(groupId = null, credentialType = null, status = null,
      search = null, credentialTypes = null) {
      const all = await listAllCredentials(groupId, credentialType, status, search, credentialTypes)
      const items = all.map((item) => {
        const row = {
          id: item.id,
          name: item.name,
          credential_type: item.credential_type,
          group_id: item.group_id,
          status: item.status,
        }
        if (item.group_name != null) row.group_name = item.group_name
        return row
      })
      return { items, total: items.length }
    },

    // 按 id 批量取已装饰行（保持请求顺序、缺失 id 跳过）。
    async list_credentials_by_ids(credentialIds = []) {
      await delay()
      requireUnlocked()
      const byId = new Map(state.credentials.map((item) => [Number(item.id), item]))
      const ordered = []
      for (const raw of credentialIds || []) {
        const item = byId.get(Number(raw))
        if (item) ordered.push(decorate(item))
      }
      return clone(ordered)
    },

    async count_credentials(groupId = null, credentialType = null, status = null,
      search = null, credentialTypes = null, ungrouped = false) {
      const all = await listAllCredentials(groupId, credentialType, status, search, credentialTypes)
      const rows = ungrouped
        ? all.filter((item) => item.group_id === null || item.group_id === undefined)
        : all
      return { total: rows.length }
    },

    async get_credential(id) {      await delay(40)
      requireUnlocked()
      const found = state.credentials.find((item) => item.id === Number(id))
      if (!found) throw new Error(`凭据 #${id} 不存在`)
      // 编辑表单需要明文预填：mock 直接把 secret 放回 api_key
      const result = decorate(found)
      result.data = { ...(clone(found.data_plain) || {}), api_key: found.secret }
      return clone(result)
    },

    // 与真实后端签名保持一致：(name, credential_type, data, group_id, auto_verify)
    async create_credential(name, credentialType, data = {}, groupId = null, autoVerify = true) {
      await delay(180)
      requireUnlocked()
      const now = iso()
      const created = {
        id: nextId(),
        name,
        credential_type: credentialType,
        group_id: groupId == null ? null : Number(groupId),
        data_plain: clone(data) || {},
        secret: data.api_key || '',
        status: autoVerify ? 'valid' : 'unknown',
        status_detail: autoVerify ? { message: '验证通过', duration_ms: 200 } : {},
        last_verified_at: autoVerify ? now : null,
        last_valid_at: autoVerify ? now : null,
        created_at: now,
        updated_at: now,
      }
      delete created.data_plain.api_key
      state.credentials.unshift(created)
      recomputeCounts()
      emit('vault:credentials_changed', {})
      return clone(decorate(created))
    },

    async update_credential(id, name = null, groupId = null, data = null) {
      await delay(160)
      requireUnlocked()
      const target = state.credentials.find((item) => item.id === Number(id))
      if (!target) throw new Error(`凭据 #${id} 不存在`)
      if (name != null) target.name = name
      if (groupId != null) target.group_id = Number(groupId)
      if (data != null) {
        if (data.api_key) target.secret = data.api_key
        const plain = clone(data)
        delete plain.api_key
        target.data_plain = plain
      }
      target.updated_at = iso()
      recomputeCounts()
      emit('vault:credentials_changed', {})
      return clone(decorate(target))
    },

    async set_credential_status(id, status, note = '') {
      await delay(80)
      requireUnlocked()
      const labels = Object.fromEntries(STATUS_KEYS.map((key) => [key, STATUS_META[key].label]))
      if (!labels[status]) throw new Error(`不支持的状态：${status}`)
      const target = state.credentials.find((item) => item.id === Number(id))
      if (!target) throw new Error(`凭据 #${id} 不存在`)
      target.status = status
      target.status_detail = {
        manual: true,
        message: String(note || '').trim() || `手动标记为${labels[status]}`,
        manual_at: iso(),
      }
      target.updated_at = iso()
      emit('vault:credential_updated', clone(decorate(target)))
      return { ok: true, credential: clone(decorate(target)) }
    },

    async delete_credential(id) {
      await delay(140)
      requireUnlocked()
      const index = state.credentials.findIndex((item) => item.id === Number(id))
      if (index === -1) throw new Error(`凭据 #${id} 不存在`)
      state.credentials.splice(index, 1)
      recomputeCounts()
      emit('vault:credentials_changed', {})
      return { ok: true }
    },

    // 与真实后端签名保持一致：delete_credentials(ids) → { ok, deleted }
    async delete_credentials(ids) {
      await delay(140)
      requireUnlocked()
      const wanted = new Set((Array.isArray(ids) ? ids : []).map(Number))
      if (!wanted.size) return { ok: true, deleted: 0 }
      const before = state.credentials.length
      state.credentials = state.credentials.filter((item) => !wanted.has(item.id))
      const deleted = before - state.credentials.length
      recomputeCounts()
      emit('vault:credentials_changed', {})
      return { ok: true, deleted }
    },

    async verify_credential(id) {
      await delay(500)
      requireUnlocked()
      const target = state.credentials.find((item) => item.id === Number(id))
      if (!target) throw new Error(`凭据 #${id} 不存在`)
      const roll = Math.random()
      const status = roll > 0.7 ? 'invalid' : roll > 0.55 ? 'error' : 'valid'
      const message = status === 'valid' ? '验证通过' : status === 'invalid' ? '401 Unauthorized' : '连接超时'
      const now = iso()
      target.status = status
      target.status_detail = { message, duration_ms: 200 + Math.round(Math.random() * 300) }
      target.last_verified_at = now
      if (status === 'valid' || status === 'restricted') target.last_valid_at = now
      target.updated_at = now
      emit('vault:credential_updated', clone(decorate(target)))
      return { status, message, account_info: status === 'valid' ? { organization: 'Mock Org' } : null }
    },

    async batch_verify(scope = 'all', groupId = null, credentialType = null, credentialIds = null) {
      requireUnlocked()
      const idSet = Array.isArray(credentialIds) && credentialIds.length
        ? new Set(credentialIds.map(Number))
        : null
      let picked = idSet
        ? state.credentials.filter((item) => idSet.has(item.id))
        : state.credentials
            .filter((item) => (scope === 'group' ? item.group_id === Number(groupId) : true))
            .filter((item) => (scope === 'type' ? item.credential_type === credentialType : true))
      // 与后端一致：跳过禁用批量验证的类型，以及插件本身被禁用的类型
      const noBatch = new Set(state.plugins
        .filter((p) => p.batch_verify === false || p.enabled === false)
        .map((p) => p.credential_type))
      const skipped = picked.filter((item) => noBatch.has(item.credential_type)).length
      const targets = picked.filter((item) => !noBatch.has(item.credential_type))
      let valid = 0
      let invalid = 0
      let error = 0
      for (let index = 0; index < targets.length; index += 1) {
        const target = targets[index]
        await delay(220)
        const roll = Math.random()
        const status = roll > 0.75 ? 'invalid' : roll > 0.6 ? 'error' : 'valid'
        const now = iso()
        target.status = status
        target.status_detail = { message: status === 'valid' ? '验证通过' : status === 'invalid' ? '401 Unauthorized' : '连接超时', duration_ms: 220 }
        target.last_verified_at = now
        if (status === 'valid' || status === 'restricted') target.last_valid_at = now
        if (status === 'valid' || status === 'restricted') valid += 1
        else if (status === 'invalid') invalid += 1
        else error += 1
        emit('vault:batch_verify_progress', {
          current: index + 1,
          total: targets.length,
          credential_name: target.name,
          status,
        })
      }
      emit('vault:batch_verify_done', { total: targets.length, valid, invalid, error, skipped })
      emit('vault:credentials_changed', {})
      return { ok: true, total: targets.length }
    },

    async get_batch_options() {
      await delay(40)
      return {
        ok: true,
        concurrency: 8,
        timeout: 20,
        concurrency_range: [1, 32],
        timeout_range: [5, 300],
        defaults: { concurrency: 8, timeout: 20 },
      }
    },

    async check_duplicate_credential(credentialType, data = {}) {
      await delay(120)
      requireUnlocked()
      const plugin = pluginOf(credentialType)
      const newValues = new Set(
        (plugin ? plugin.fields_schema : [])
          .filter((f) => f.sensitive)
          .map((f) => String(data[f.key] || '').trim())
          .filter(Boolean),
      )
      if (!newValues.size) return []
      const newTarget = targetKeyOf(plugin, data)
      return state.credentials
        .filter((item) => item.credential_type === credentialType &&
          newValues.has(item.secret) &&
          targetKeyOf(plugin, item.data_plain || {}) === newTarget)
        .map((item) => ({ id: item.id, name: item.name, credential_type: item.credential_type }))
    },

    async find_duplicate_credentials(credentialIds = null, groupId = null,
      credentialType = null, credentialTypes = null, search = null) {
      await delay(200)
      requireUnlocked()
      const wanted = Array.isArray(credentialIds) && credentialIds.length
        ? new Set(credentialIds.map(Number)) : null
      const typeSet = Array.isArray(credentialTypes) && credentialTypes.length
        ? new Set(credentialTypes) : null
      const rows = state.credentials.filter((c) => {
        if (wanted && !wanted.has(Number(c.id))) return false
        if (groupId != null && c.group_id !== Number(groupId)) return false
        if (credentialType && c.credential_type !== credentialType) return false
        if (typeSet && !typeSet.has(c.credential_type)) return false
        if (search) {
          const q = String(search).toLowerCase()
          if (!`${c.name} ${c.credential_type}`.toLowerCase().includes(q)) return false
        }
        return Boolean(c.secret)
      })
      const buckets = new Map()
      for (const c of rows) {
        const plugin = pluginOf(c.credential_type)
        const k = `${c.credential_type}\u0000${targetKeyOf(plugin, c.data_plain || {})}\u0000${c.secret}`
        if (!buckets.has(k)) buckets.set(k, [])
        buckets.get(k).push(c)
      }
      const groups = []
      for (const items of buckets.values()) {
        if (items.length < 2) continue
        const ctype = items[0].credential_type
        const plugin = pluginOf(ctype)
        groups.push({
          credential_type: ctype,
          plugin_name: plugin ? plugin.name : ctype,
          match: [{ key: 'api_key', label: 'API Key', masked: displaySecret(items[0].secret) }],
          target: targetFieldsOf(plugin, items[0].data_plain || {}),
          items: items.map((c) => ({
            id: c.id, name: c.name, credential_type: c.credential_type,
            group_id: c.group_id, group_name: groupName(c.group_id),
            notes: (c.data_plain && c.data_plain.notes) || '',
            status: c.status, created_at: c.created_at, updated_at: c.updated_at,
            last_verified_at: c.last_verified_at,
          })),
        })
      }
      groups.sort((a, b) => b.items.length - a.items.length)
      return {
        ok: true, scanned: rows.length, groups,
        group_count: groups.length,
        duplicate_count: groups.reduce((n, g) => n + g.items.length, 0),
      }
    },

    async resolve_duplicate_group(keepId, removeIds = [], mergeNotes = false) {
      await delay(150)
      requireUnlocked()
      const keep = state.credentials.find((c) => c.id === Number(keepId))
      if (!keep) throw new Error('保留项不存在')
      const ids = (removeIds || []).map(Number).filter((id) => id !== Number(keepId))
      if (mergeNotes) {
        const notes = [keep]
          .concat(state.credentials.filter((c) => ids.includes(c.id)))
          .map((c) => ((c.data_plain && c.data_plain.notes) || '').trim())
          .filter(Boolean)
        keep.data_plain = { ...(keep.data_plain || {}), notes: [...new Set(notes)].join('\n') }
      }
      state.credentials = state.credentials.filter((c) => !ids.includes(c.id))
      emit('vault:credentials_changed', {})
      return { ok: true, kept: Number(keepId), deleted: ids.length, merged_notes: Boolean(mergeNotes) }
    },

    // ── 分组 ──────────────────────────────────────────────
    async list_groups() {
      await delay()
      recomputeCounts()
      return clone([...state.groups].sort((a, b) => a.sort_order - b.sort_order))
    },

    async create_group(name, description = '', color = '#409EFF') {
      await delay(140)
      const now = iso()
      const created = { id: nextId(), name, description, color, sort_order: state.groups.length, created_at: now, updated_at: now, credential_count: 0 }
      state.groups.push(created)
      return clone(created)
    },

    async update_group(id, name = null, description = null, color = null) {
      await delay(140)
      const target = state.groups.find((item) => item.id === Number(id))
      if (!target) throw new Error(`分组 #${id} 不存在`)
      if (name != null) target.name = name
      if (description != null) target.description = description
      if (color != null) target.color = color
      target.updated_at = iso()
      recomputeCounts()
      return clone(target)
    },

    async delete_group(id) {
      await delay(140)
      const index = state.groups.findIndex((item) => item.id === Number(id))
      if (index === -1) throw new Error(`分组 #${id} 不存在`)
      state.groups.splice(index, 1)
      state.credentials.forEach((item) => {
        if (item.group_id === Number(id)) item.group_id = null
      })
      recomputeCounts()
      emit('vault:credentials_changed', {})
      return { ok: true }
    },

    // ── 插件（放入 plugins/ 目录即自动加载）────────────────
    async list_plugins(_sync = false) {
      await delay()
      recomputeCounts()
      return clone(state.plugins)
    },

    // 启用/禁用插件：只切换状态位，凭据一律保留（禁用后依赖插件的能力不可用）
    async set_plugin_enabled(credentialType, enabled) {
      await delay(120)
      requireUnlocked()
      const plugin = state.plugins.find((p) => p.credential_type === credentialType)
      if (!plugin) return { ok: false, message: '插件不存在' }
      plugin.enabled = !!enabled
      emit('vault:plugins_changed', {})
      return { ok: true, credential_type: credentialType, enabled: !!enabled }
    },

    // ── MCP ───────────────────────────────────────────────
    async get_version() {
      return { version: '1.0.0', build: 'mock-dev', schema_version: '1.0.0',
        display: '1.0.0 (mock-dev)' }
    },

    async dashboard_overview() {
      await delay(80)
      const now = Date.now()
      const status = { valid: 0, restricted: 0, invalid: 0, error: 0, unknown: 0, plugin_disabled: 0 }
      const freshness = { never: 0, day: 0, week: 0, month: 0, older: 0 }
      const categories = new Map()
      const categoryTypes = new Map()
      state.plugins.forEach((plugin) => {
        const key = plugin.category || ''
        const set = categoryTypes.get(key) || new Set()
        if (plugin.credential_type) set.add(plugin.credential_type)
        categoryTypes.set(key, set)
      })
      const groups = new Map()
      const risks = []
      const recent = []
      state.credentials.forEach((cred) => {
        const value = status[cred.status] !== undefined ? cred.status : 'unknown'
        status[value] += 1
        const plugin = pluginOf(cred.credential_type)
        if (plugin && plugin.enabled === false) status.plugin_disabled += 1
        const catKey = (plugin && plugin.category) || '_'
        const cat = categories.get(catKey) || {
          category: (plugin && plugin.category) || '',
          name: (plugin && plugin.category_name) || '未分类',
          types: [...(categoryTypes.get((plugin && plugin.category) || '') || [])].sort(),
          count: 0, valid: 0, restricted: 0, invalid: 0, error: 0, unknown: 0,
        }
        cat.count += 1
        cat[value] += 1
        categories.set(catKey, cat)
        const groupKey = cred.group_id == null ? 'none' : cred.group_id
        const grp = groups.get(groupKey) || {
          id: cred.group_id ?? null, name: cred.group_name || '未分组',
          color: '', count: 0, valid: 0, restricted: 0, invalid: 0, error: 0, unknown: 0,
        }
        grp.count += 1
        grp[value] += 1
        groups.set(groupKey, grp)

        const verified = cred.last_verified_at ? new Date(cred.last_verified_at) : null
        const ageDays = verified ? (now - verified.getTime()) / 86400000 : null
        if (!verified || Number.isNaN(ageDays)) freshness.never += 1
        else if (ageDays <= 1) freshness.day += 1
        else if (ageDays <= 7) freshness.week += 1
        else if (ageDays <= 30) freshness.month += 1
        else freshness.older += 1
        if (verified && !Number.isNaN(ageDays)) {
          recent.push({
            id: cred.id, name: cred.name, credential_type: cred.credential_type,
            status: value, at: cred.last_verified_at,
          })
        }
        const message = (cred.status_detail && cred.status_detail.message) || ''
        let reason = ''
        let severity = 9
        if (value === 'invalid') { reason = message || '校验失败'; severity = 0 }
        else if (value === 'error') { reason = message || '验证异常'; severity = 1 }
        else if (!verified || Number.isNaN(ageDays)) { reason = '从未验证'; severity = 2 }
        else if (ageDays > 7) { reason = `已 ${Math.floor(ageDays)} 天未验证`; severity = 3 }
        if (severity < 9) {
          risks.push({
            id: cred.id, name: cred.name, credential_type: cred.credential_type,
            category: (plugin && plugin.category) || '',
            category_name: (plugin && plugin.category_name) || '未分类',
            status: value, last_verified_at: cred.last_verified_at,
            reason, severity, plugin_enabled: !(plugin && plugin.enabled === false),
          })
        }
      })
      state.groups.forEach((group) => {
        const bucket = groups.get(group.id)
        if (bucket) { bucket.name = group.name; bucket.color = group.color || '' }
      })
      risks.sort((a, b) => a.severity - b.severity)
      recent.sort((a, b) => new Date(b.at) - new Date(a.at))
      const running = state.tasks.filter((task) => task.status === 'running')
      const enabledSchedules = state.schedules.filter((item) => item.enabled)
      const nextRuns = enabledSchedules
        .map((item) => (item.next_run_at ? new Date(item.next_run_at).getTime() : NaN))
        .filter((value) => Number.isFinite(value))
      const total = state.credentials.length
      return {
        ok: true,
        generated_at: iso(),
        totals: {
          credentials: total,
          groups: state.groups.length,
          plugins: state.plugins.length,
          enabled_plugins: state.plugins.filter((p) => p.enabled !== false).length,
          schedules: state.schedules.length,
          enabled_schedules: enabledSchedules.length,
        },
        health: { rate: total ? status.valid / total : 0, valid: status.valid, total },
        status,
        freshness,
        categories: [...categories.values()].sort((a, b) => b.count - a.count),
        groups: [...groups.values()].sort((a, b) => b.count - a.count),
        risks: risks.slice(0, 12),
        recent: recent.slice(0, 8),
        tasks: {
          running: running.length,
          total: state.tasks.length,
          items: running.slice(0, 4).map((task) => ({
            id: task.id, title: task.title, current: task.current, total: task.total,
            text: task.text,
          })),
        },
        schedules: {
          total: state.schedules.length,
          enabled: enabledSchedules.length,
          next_run_at: nextRuns.length ? new Date(Math.min(...nextRuns)).toISOString() : null,
        },
        system: {
          mcp: {
            running: state.mcpRunning, host: state.mcpHost, port: state.mcpPort,
            active_tokens: state.mcpToken ? 1 : 0,
            url: `http://${state.mcpHost}:${state.mcpPort}/sse`,
          },
          proxy: {
            count: state.proxies.length + state.proxyChains.length,
            display: proxySnapshot().global_display,
          },
          tls_version: state.tlsVersion,
          anonymous: state.anonymousMode,
        },
      }
    },

    async get_mcp_status() {
      await delay(60)
      return {
        running: state.mcpRunning,
        port: state.mcpPort,
        active_tokens: state.mcpToken ? 1 : 0,
        url: `http://${state.mcpHost}:${state.mcpPort}/sse`,
      }
    },

    async start_mcp() {
      await delay(500)
      state.mcpRunning = true
      emit('vault:mcp_status', { running: true, port: state.mcpPort, active_tokens: 0 })
      return { ok: true, port: state.mcpPort, url: `http://localhost:${state.mcpPort}/sse` }
    },

    async stop_mcp() {
      await delay(300)
      state.mcpRunning = false
      emit('vault:mcp_status', { running: false, port: state.mcpPort, active_tokens: 0 })
      return { ok: true }
    },

    async get_mcp_options() {
      await delay(40)
      return {
        ok: true,
        host: state.mcpHost,
        port: state.mcpPort,
        defaults: { host: '127.0.0.1', port: 8765 },
        running: state.mcpRunning,
      }
    },

    async set_mcp_options(host, port) {
      await delay(120)
      const nextHost = String(host || '').trim() || '127.0.0.1'
      // Mock 只做最基本的形状校验；合法主机交给后端判断
      if (!/^[A-Za-z0-9.:-]+$/.test(nextHost)) {
        return { ok: false, message: `监听地址不合法：${nextHost}（只允许 IP 或 localhost）` }
      }
      const nextPort = Number(port)
      if (!Number.isInteger(nextPort) || nextPort < 1 || nextPort > 65535) {
        return { ok: false, message: '端口需在 1–65535 之间' }
      }
      const wasRunning = state.mcpRunning
      state.mcpHost = nextHost
      state.mcpPort = nextPort
      emit('vault:mcp_status', {
        running: state.mcpRunning,
        host: state.mcpHost,
        port: state.mcpPort,
        active_tokens: state.mcpToken ? 1 : 0,
      })
      return {
        ok: true,
        host: state.mcpHost,
        port: state.mcpPort,
        restarted: wasRunning,
        url: `http://${state.mcpHost}:${state.mcpPort}/sse`,
      }
    },

    async list_mcp_permissions() {
      await delay()
      return clone(state.mcpPermissions)
    },

    async set_mcp_permission(toolName, enabled) {
      await delay(100)
      const target = state.mcpPermissions.find((item) => item.tool_name === toolName)
      if (!target) return { ok: false, message: '工具不存在' }
      target.enabled = !!enabled
      return { ok: true }
    },

    async get_mcp_token() {
      await delay()
      if (!state.mcpToken) {
        state.mcpToken = {
          id: nextId(),
          token_prefix: `kr_${Math.random().toString(36).slice(2, 6)}`,
          created_at: iso(),
          last_used_at: null,
        }
      }
      return { exists: true, ...clone(state.mcpToken) }
    },

    async rotate_mcp_token() {
      await delay(300)
      const secret = `kr_${Math.random().toString(36).slice(2)}${Math.random().toString(36).slice(2)}`
      state.mcpToken = {
        id: nextId(),
        token_prefix: secret.slice(0, 7),
        created_at: iso(),
        last_used_at: null,
      }
      return {
        id: state.mcpToken.id,
        token: secret,                   // 明文仅此一次
        token_prefix: state.mcpToken.token_prefix,
      }
    },

    // ── 定时计划 ──────────────────────────────────────────
    async list_schedules() {
      await delay()
      return clone(state.schedules)
    },

    async create_schedule(name, triggerType, triggerArgs = {}, targetScope = 'all', targetId = null,
      credentialIds = []) {
      await delay(160)
      const created = {
        id: nextId(),
        name,
        trigger_type: triggerType,
        trigger_args: clone(triggerArgs) || {},
        target_scope: targetScope,
        target_id: targetId == null ? null : Number(targetId),
        // 仅 target_scope === 'credentials' 时有值（目录树勾选的具体凭据 id）
        credential_ids: (credentialIds || []).map(Number),
        enabled: true,
        last_run_at: null,
        next_run_at: null,
        created_at: iso(),
      }
      state.schedules.push(created)
      return clone(created)
    },

    async update_schedule(id, payload = {}) {
      await delay(160)
      const target = state.schedules.find((item) => item.id === Number(id))
      if (!target) throw new Error(`计划 #${id} 不存在`)
      Object.assign(target, clone(payload) || {})
      return clone(target)
    },

    async delete_schedule(id) {
      await delay(120)
      const index = state.schedules.findIndex((item) => item.id === Number(id))
      if (index === -1) throw new Error(`计划 #${id} 不存在`)
      state.schedules.splice(index, 1)
      return { ok: true }
    },

    // ── 后台任务 ──────────────────────────────────────────
    async list_tasks() {
      await delay(60)
      const items = clone(state.tasks)
      // 与后端一致：先按创建时间倒序，再让进行中的排在最前（保持稳定）
      items.sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')))
      items.sort((a, b) =>
        (a.status === 'running' ? 0 : 1) - (b.status === 'running' ? 0 : 1))
      return items
    },

    async cancel_task(taskId) {
      await delay(80)
      const task = state.tasks.find((item) => item.id === String(taskId))
      if (!task || task.status !== 'running') {
        return { ok: false, error: '任务不存在或已结束' }
      }
      task.cancel_requested = true
      task.text = task.text || '正在取消…'
      emit('vault:tasks', clone(task))
      // Mock 没有真实工作线程：模拟插件在下一个检查点停下
      setTimeout(() => {
        const current = state.tasks.find((item) => item.id === task.id)
        if (!current || current.status !== 'running') return
        current.status = 'canceled'
        current.text = '已取消'
        current.finished_at = iso()
        emit('vault:tasks', clone(current))
      }, 400)
      return { ok: true }
    },

    async clear_finished_tasks() {
      await delay(80)
      const before = state.tasks.length
      state.tasks = state.tasks.filter((item) => item.status === 'running')
      return { ok: true, removed: before - state.tasks.length }
    },

    // ── 托盘 ──────────────────────────────────────────────
    async get_tray_status() {
      await delay(40)
      return {
        mcp_running: state.mcpRunning,
        mcp_host: state.mcpHost,
        mcp_port: state.mcpPort,
        active_tokens: state.mcpToken ? 1 : 0,
        is_locked: !state.unlocked,
      }
    },

    async minimize_to_tray() {
      await delay(40)
      return { ok: true }
    },

    async log_frontend_error(message) {
      // 开发模式下只打浏览器控制台，够用了。
      console.error('[Keyrealm][mock] 前端报错：', message)
      return { ok: true }
    },

    // ── 系统设置批量读取 ──────────────────────────────────
    // 与后端 get_settings_bundle() 同结构：一次调用返回设置页所需的全部只读状态。
    // 各字段直接复用下面对应的 getter，语义保持一致。
    async get_settings_bundle() {
      const [
        closeAction, autoLock, neverLock, lightMode, secretPreview, anonymousMode,
        splashDisabled, autostart, tlsOptions, updateChannel, updateProxy, updateToken,
        updateAutoCheck, updateStatus, updateCheckResult, dbMigrationStatus,
      ] = await Promise.all([
        api.get_close_action(),
        api.get_auto_lock(),
        api.get_never_lock(),
        api.get_light_mode(),
        api.get_secret_preview(),
        api.get_anonymous_mode(),
        api.get_splash_disabled(),
        api.get_autostart(),
        api.get_tls_options(),
        api.get_update_channel(),
        api.get_update_proxy(),
        api.get_update_token(),
        api.get_update_auto_check(),
        api.update_status(),
        api.get_update_check_result(),
        api.db_migration_status(),
      ])
      return {
        ok: true,
        close_action: closeAction,
        auto_lock: autoLock,
        never_lock: neverLock,
        light_mode: lightMode,
        secret_preview: secretPreview,
        anonymous_mode: anonymousMode,
        splash_disabled: splashDisabled,
        autostart,
        tls_options: tlsOptions,
        update_channel: updateChannel,
        update_proxy: updateProxy,
        update_token: updateToken,
        update_auto_check: updateAutoCheck,
        update_status: updateStatus,
        update_check_result: updateCheckResult,
        db_migration_status: dbMigrationStatus,
        errors: {},
      }
    },

    // ── 关闭窗口行为 ──────────────────────────────────────
    async get_close_action() {
      await delay(40)
      return {
        action: state.closeAction,
        options: [
          { value: 'ask', label: '每次询问我' },
          { value: 'quit', label: '直接退出程序' },
          { value: 'background', label: '后台运行（最小化到托盘）' },
        ],
      }
    },

    async set_close_action(action) {
      await delay(40)
      if (!['ask', 'quit', 'background'].includes(action)) {
        return { ok: false, message: `无效的关闭行为：${action || '(空)'}` }
      }
      state.closeAction = action
      return { ok: true, action }
    },

    async confirm_close_action(action, remember = false) {
      await delay(40)
      if (remember && ['quit', 'background'].includes(action)) {
        state.closeAction = action
      }
      return { ok: true, action }
    },

    // ── 空闲自动锁定 ──────────────────────────────────────
    async get_auto_lock() {
      await delay(40)
      return {
        minutes: state.autoLockMinutes,
        options: [
          { value: 0, label: '关闭' },
          { value: 1, label: '1 分钟' },
          { value: 5, label: '5 分钟' },
          { value: 10, label: '10 分钟' },
          { value: 15, label: '15 分钟' },
          { value: 30, label: '30 分钟' },
          { value: 60, label: '60 分钟' },
        ],
      }
    },

    async set_auto_lock(minutes) {
      await delay(40)
      if (![0, 1, 5, 10, 15, 30, 60].includes(Number(minutes))) {
        return { ok: false, message: `不支持的档位：${minutes} 分钟` }
      }
      state.autoLockMinutes = Number(minutes)
      return { ok: true, minutes: state.autoLockMinutes }
    },

    async touch_activity() {
      return { ok: true }
    },

    // ── 不锁定 ────────────────────────────────────────────
    async get_never_lock() {
      await delay(40)
      return {
        enabled: state.neverLock,
        persisted: state.neverLock,
        protection: state.neverLock ? 'machine' : '',
        protection_label: state.neverLock ? '本机绑定加密文件' : '',
      }
    },

    async set_never_lock(enabled) {
      await delay(40)
      state.neverLock = Boolean(enabled)
      return {
        ok: true,
        enabled: state.neverLock,
        persisted: state.neverLock,
        protection: state.neverLock ? 'machine' : '',
        protection_label: state.neverLock ? '本机绑定加密文件' : '',
      }
    },

    // ── 轻量模式 ──────────────────────────────────────────
    async get_light_mode() {
      await delay(40)
      return { enabled: state.lightMode }
    },

    async set_light_mode(enabled) {
      await delay(40)
      state.lightMode = Boolean(enabled)
      return { ok: true, enabled: state.lightMode }
    },

    // ── 敏感值预览 ────────────────────────────────────────
    async get_secret_preview() {
      await delay(40)
      return { enabled: state.secretPreview }
    },

    async set_secret_preview(enabled) {
      await delay(40)
      state.secretPreview = Boolean(enabled)
      return { ok: true, enabled: state.secretPreview }
    },

    // ── 匿名模式 ──────────────────────────────────────────
    async get_anonymous_mode() {
      await delay(40)
      return { enabled: state.anonymousMode }
    },

    async set_anonymous_mode(enabled) {
      await delay(40)
      state.anonymousMode = Boolean(enabled)
      return { ok: true, enabled: state.anonymousMode }
    },

    // ── 全局 TLS 版本 / 证书校验 ───────────────────────────
    async get_tls_options() {
      await delay(40)
      return {
        ok: true,
        tls_version: state.tlsVersion,
        tls_versions: [...TLS_VERSIONS],
        tls_verify: state.tlsVerify,
        tls_verify_values: ['', 'off', 'on'],
      }
    },

    async set_tls_version(value = '') {
      await delay(40)
      const text = String(value || '').trim().toLowerCase()
      state.tlsVersion = TLS_VERSIONS.includes(text) ? text : 'auto'
      return {
        ok: true,
        tls_version: state.tlsVersion,
        tls_versions: [...TLS_VERSIONS],
        tls_verify: state.tlsVerify,
        tls_verify_values: ['', 'off', 'on'],
      }
    },

    async set_tls_verify(value = '') {
      await delay(40)
      const text = String(value || '').trim().toLowerCase()
      state.tlsVerify = text === 'on' ? 'on' : ''
      return {
        ok: true,
        tls_version: state.tlsVersion,
        tls_versions: [...TLS_VERSIONS],
        tls_verify: state.tlsVerify,
        tls_verify_values: ['', 'off', 'on'],
      }
    },

    // ── 类别 / 插件默认设置 ───────────────────────────────
    async get_credential_defaults(credentialType) {
      await delay(60)
      const plugin = pluginOf(credentialType)
      return {
        ok: true,
        values: clone(presetDefaultsFor(credentialType)),
        // 未知插件在后端 plugin_uses_proxy() 里返回 False
        uses_proxy: !!plugin,
        inherited_proxy: '',
        inherited_tls: state.tlsVersion,
        inherited_tls_verify: state.tlsVerify || '',
        tls_versions: [...TLS_VERSIONS],
      }
    },

    async get_scope_options(scope, scopeKey, credentialType = '') {
      await delay(60)
      const fields = scope === 'plugin'
        ? presetableFields(pluginOf(credentialType || scopeKey))
        : categoryPresetableFields(scopeKey)
      return {
        ok: true,
        scope,
        scope_key: scopeKey,
        values: clone(scopeValuesOf(scope, scopeKey)),
        fields,
        reserved: [...RESERVED_KEYS],
        uses_proxy: scope === 'plugin'
          ? !!pluginOf(credentialType || scopeKey)
          : state.plugins.some((p) => p.category === scopeKey),
        tls_versions: [...TLS_VERSIONS],
      }
    },

    async set_scope_options(scope, scopeKey, values, credentialType = '') {
      await delay(80)
      if (scope !== 'category' && scope !== 'plugin') {
        return { ok: false, message: `无效作用域：${scope}` }
      }
      const allowed = new Set([
        ...(scope === 'plugin'
          ? presetableFields(pluginOf(credentialType || scopeKey)).map((f) => f.key)
          : categoryPresetableFields(scopeKey).map((f) => f.key)),
        ...RESERVED_KEYS,
      ])
      const cleaned = {}
      Object.entries(values || {}).forEach(([key, value]) => {
        if (!allowed.has(key)) return
        if (RESERVED_KEYS.includes(key) && (value === undefined || value === null || value === '')) return
        cleaned[key] = value
      })
      state.presetScopes[scopeStoreKey(scope, scopeKey)] = clone(cleaned)
      return { ok: true, scope, scope_key: scopeKey, values: clone(cleaned) }
    },

    async clear_scope_options(scope, scopeKey) {
      await delay(60)
      delete state.presetScopes[scopeStoreKey(scope, scopeKey)]
      return { ok: true }
    },

    // ── 开屏动画 ──────────────────────────────────────────
    async get_splash_disabled() {
      await delay(40)
      return { disabled: state.splashDisabled, always: state.splashAlways }
    },

    async set_splash_disabled(disabled) {
      await delay(40)
      state.splashDisabled = Boolean(disabled)
      return { ok: true, disabled: state.splashDisabled }
    },

    async set_splash_always(always) {
      await delay(40)
      state.splashAlways = Boolean(always)
      return { ok: true, always: state.splashAlways }
    },

    async claim_splash() {
      await delay(40)
      const already = state.splashClaimed
      if (!already) state.splashClaimed = true
      if (state.splashDisabled) return { show: false, reason: 'disabled', always: false }
      if (state.splashAlways) return { show: true, reason: 'always', always: true }
      if (already) return { show: false, reason: 'already', always: false }
      return { show: true, reason: 'startup', always: false }
    },

    // ── 开机自启动 ────────────────────────────────────────
    async get_autostart() {
      await delay(40)
      return {
        supported: true,
        enabled: state.autostartEnabled,
        platform: 'mock',
        target: 'mock://autostart/keyrealm',
      }
    },

    async set_autostart(enabled) {
      await delay(40)
      state.autostartEnabled = Boolean(enabled)
      return { ok: true, enabled: state.autostartEnabled }
    },

    // ── 凭据目录树顺序 ────────────────────────────────────
    async get_tree_order() {
      await delay(40)
      return { ok: true, ...state.treeOrder }
    },

    async set_tree_order(categories = [], plugins = []) {
      await delay(40)
      state.treeOrder = {
        categories: Array.isArray(categories) ? categories.map(String) : [],
        plugins: Array.isArray(plugins) ? plugins.map(String) : [],
      }
      return { ok: true, ...state.treeOrder }
    },

    // ── 验证代理 ──────────────────────────────────────────
    // 与后端 proxy_store 同契约：id 是 UUID 字符串；`_proxySnapshot()` 就是
    // `api.list_proxies()` 的返回形状（改完直接回吐最新全量列表，调用方不必再 list 一次）。
    async list_proxies() {
      await delay(40)
      return proxySnapshot()
    },

    async create_proxy(name, url) {
      await delay(60)
      const bad = proxyUrlError(url)
      if (bad) return { ok: false, message: bad }
      state.proxies.push({
        id: randomProxyId(),
        name: String(name || '').trim() || '未命名代理',
        url: String(url).trim(),
        scheme: proxyScheme(url),
        sort_order: state.proxies.length,
        created_at: iso(),
      })
      emit('vault:proxies_changed')
      return proxySnapshot()
    },

    async update_proxy(proxy_id, name = null, url = null) {
      await delay(60)
      const item = state.proxies.find((p) => p.id === proxy_id)
      if (!item) return { ok: false, message: '代理不存在' }
      if (url !== null) {
        const bad = proxyUrlError(url)
        if (bad) return { ok: false, message: bad }
        item.url = String(url).trim()
        item.scheme = proxyScheme(url)
      }
      if (name !== null) item.name = String(name).trim() || item.name
      emit('vault:proxies_changed')
      return proxySnapshot()
    },

    async get_proxy_usage(proxy_id) {
      await delay(40)
      const credentials = state.credentials
        .filter((c) => {
          const d = c.data_plain || {}
          return d._proxy_mode === 'proxy' && d._proxy_id === proxy_id
        })
        .map((c) => ({
          id: c.id,
          name: c.name,
          credential_type: c.credential_type,
          plugin_name: pluginOf(c.credential_type)?.name || c.credential_type,
        }))
      return {
        ok: true,
        proxy_id,
        credentials,
        presets: [],
        total: credentials.length,
        global_default: state.globalProxyId === proxy_id,
      }
    },

    async delete_proxy(proxy_id, resetReferences = false) {
      await delay(60)
      const users = state.proxyChains.filter((c) => (c.members || []).includes(proxy_id))
      if (users.length) {
        return { ok: false, message: `该代理被代理链「${users.map((c) => c.name).join('、')}」引用，请先修改或删除代理链` }
      }
      const usageCredentials = state.credentials
        .filter((c) => {
          const d = c.data_plain || {}
          return d._proxy_mode === 'proxy' && d._proxy_id === proxy_id
        })
        .map((c) => ({
          id: c.id,
          name: c.name,
          credential_type: c.credential_type,
          plugin_name: pluginOf(c.credential_type)?.name || c.credential_type,
        }))
      const usage = {
        credentials: usageCredentials,
        presets: [],
        total: usageCredentials.length,
        global_default: state.globalProxyId === proxy_id,
      }
      if (usage.total && !resetReferences) {
        return { ok: false, error: 'proxy_in_use', message: '该代理仍被凭据或默认设置使用，请确认后再删除', usage }
      }
      if (usage.total) {
        for (const cred of usage.credentials) {
          const item = state.credentials.find((c) => c.id === cred.id)
          if (item && item.data_plain) {
            delete item.data_plain._proxy_mode
            delete item.data_plain._proxy_id
          }
        }
      }
      const idx = state.proxies.findIndex((p) => p.id === proxy_id)
      if (idx < 0) return { ok: false, message: '代理不存在' }
      state.proxies.splice(idx, 1)
      // 删掉的正是全局默认那一条 → 自动回落到直连，不留悬空引用
      if (state.globalProxyId === proxy_id) state.globalProxyId = null
      emit('vault:proxies_changed')
      return proxySnapshot()
    },

    async set_global_proxy(proxy_id = null) {
      await delay(60)
      // null / 0 / 空串 = 直连（与后端同一套「空值即直连」的判定）
      const direct = proxy_id === null || proxy_id === undefined || proxy_id === '' || proxy_id === 0 || proxy_id === '0'
      const known = state.proxies.some((p) => p.id === proxy_id)
        || state.proxyChains.some((c) => c.id === proxy_id)
      if (!direct && !known) {
        return { ok: false, message: '代理不存在' }
      }
      state.globalProxyId = direct ? null : proxy_id
      emit('vault:proxies_changed')
      return proxySnapshot()
    },

    async create_proxy_chain(name, member_ids) {
      await delay(60)
      const members = Array.isArray(member_ids) ? member_ids.map(String) : []
      if (!String(name || '').trim()) return { ok: false, message: '代理链名称不能为空' }
      if (members.length < 2) return { ok: false, message: '代理链至少需要 2 个代理' }
      if (!members.every((id) => state.proxies.some((p) => p.id === id))) {
        return { ok: false, message: '成员代理不存在' }
      }
      state.proxyChains.push({
        id: `chain_${randomProxyId()}`,
        name: String(name).trim(),
        members,
      })
      emit('vault:proxies_changed')
      return proxySnapshot()
    },

    async update_proxy_chain(chain_id, name, member_ids) {
      await delay(60)
      const chain = state.proxyChains.find((c) => c.id === chain_id)
      if (!chain) return { ok: false, message: '代理链不存在' }
      const members = Array.isArray(member_ids) ? member_ids.map(String) : []
      if (!String(name || '').trim()) return { ok: false, message: '代理链名称不能为空' }
      if (members.length < 2) return { ok: false, message: '代理链至少需要 2 个代理' }
      chain.name = String(name).trim()
      chain.members = members
      emit('vault:proxies_changed')
      return proxySnapshot()
    },

    async delete_proxy_chain(chain_id) {
      await delay(60)
      const index = state.proxyChains.findIndex((c) => c.id === chain_id)
      if (index < 0) return { ok: false, message: '代理链不存在' }
      state.proxyChains.splice(index, 1)
      if (state.globalProxyId === chain_id) state.globalProxyId = null
      emit('vault:proxies_changed')
      return proxySnapshot()
    },

    async test_proxy_id(proxy_id = null) {
      await delay(900)   // 真实实现要在直连 / 代理两种模式下各跑一轮探测，慢一点更贴合
      const target = proxy_id
        ? state.proxies.find((p) => p.id === proxy_id)
        : state.proxies.find((p) => p.id === state.globalProxyId)
      if (proxy_id && !target) return { ok: false, message: '代理不存在' }

      const direct = {
        ip: { ok: true, ip: '198.51.100.7', country: '中国', region: '北京', city: '北京', isp: '联通' },
        domestic: { ok: true, ms: 21 },
        foreign: { ok: false },
      }
      const directLine = '直连出口 IP：198.51.100.7（中国 北京 北京 · 联通），国内站点可达，国外站点不可达'

      // 全局被设为「直连」时（target 为空）与后端一致：只测直连，proxied 为 null
      if (!target) {
        return {
          ok: true,
          proxy: '',
          proxy_source: 'global',
          direct,
          proxied: null,
          verdict: {
            level: 'warn',
            headline: '未配置代理，仅测试了直连',
            details: [directLine, '未配置代理，本次仅测试直连。填入代理地址（如 socks5://127.0.0.1:10808）后可测试代理效果。'],
          },
        }
      }

      const socks = target.scheme === 'socks5'
      return {
        ok: true,
        proxy: target.url,
        proxy_source: proxy_id ? `proxy:${target.id}` : 'global',
        direct,
        proxied: {
          ip: { ok: true, ip: '203.0.113.2', country: '美国', region: 'California', city: 'Los Angeles', isp: 'Zenlayer' },
          domestic: { ok: true, ms: 364 },
          foreign: { ok: true, ms: 364 },
        },
        verdict: socks
          ? { level: 'ok', headline: '代理工作正常：出口已切换，国外站点由不可达变为可达',
              details: [directLine, '代理出口 IP：203.0.113.2（美国 California Los Angeles · Zenlayer），国内站点可达，国外站点可达'] }
          : { level: 'warn', headline: '代理可用，但国内站点延迟明显升高',
              details: [directLine, '代理出口 IP：203.0.113.2（美国 California Los Angeles · Zenlayer），国内站点可达，国外站点可达', '若不需访问国外站点，建议对该凭据改用直连'] },
      }
    },

    // ── 简易操作（插件可选能力）────────────────────────────
    async list_credential_actions(credentialId) {
      await delay(60)
      const cred = state.credentials.find((c) => c.id === Number(credentialId))
      return credentialActionsFor(cred)
    },

    async credential_capabilities(credentialId) {
      await delay(60)
      const cred = state.credentials.find((c) => c.id === Number(credentialId))
      // 与后端一致：锁库 / 凭据不存在都返回「未知」，由前端 fail-open。
      if (!state.unlocked || !cred) return { available: null, note: '', error: true }
      return {
        available: credentialActionsFor(cred).map((a) => String(a.id)),
        note: '',
        error: false,
      }
    },

    async list_draft_models(credentialType, data = null, force = false) {
      await delay(120)
      const plugin = pluginOf(credentialType)
      if (!plugin) return []
      const hasModelField = (plugin.fields_schema || []).some((f) => f.type === 'model')
      return hasModelField ? ['mock-model', 'mock-model-mini', 'mock-model-pro'] : []
    },

    async run_credential_action(credentialId, actionId, params) {
      await delay(400)
      requireUnlocked()
      if (actionId === 'inbox') {
        const keyword = String((params && params.search) || '').trim().toLowerCase()
        const all = Array.from({ length: 45 }, (_, index) => {
          const no = 45 - index
          return {
            uid: String(no),
            folder: (params && params.folder) || 'INBOX',
            date: `2026-10-05 ${String(9 + (index % 8)).padStart(2, '0')}:${String(index % 60).padStart(2, '0')}`,
            from: index % 2 === 0 ? 'notice@example.com' : 'team@example.com',
            subject: no % 3 === 0 ? `系统告警 #${no}` : `项目周报 #${no}`,
            body: no % 5 === 0 ? '本周进度同步与风险说明' : '请查收附件并确认',
            attach: no % 4 === 0 ? '有' : '—',
          }
        })
        const matched = keyword
          ? all.filter((mail) => mail.subject.toLowerCase().includes(keyword)
            || mail.body.toLowerCase().includes(keyword))
          : all
        const offset = Math.max(0, parseInt((params && params.offset) || 0, 10) || 0)
        const page = matched.slice(offset, offset + 20)
        const hasMore = offset + page.length < matched.length
        return {
          ok: true,
          rows: page.map(({ body, ...row }) => row),
          total: matched.length,
          has_more: hasMore,
          ...(hasMore ? { next_params: { offset: offset + page.length } } : {}),
          empty_text: keyword ? '没有匹配的邮件' : '收件箱是空的',
        }
      }
      const messages = (params && params.messages) || []
      const last = messages.length ? messages[messages.length - 1].content : ''
      return { ok: true, output: `（Mock 回复）你说的是：「${last}」` }
    },

    async list_credential_models(credentialId, force = false) {
      await delay(200)
      const cred = state.credentials.find((c) => c.id === Number(credentialId))
      if (!cred) return []
      return ['mock-model', 'mock-model-mini', 'mock-model-pro']
    },

    async stream_credential_action(credentialId, actionId, params) {
      requireUnlocked()
      const streamId = `mock-${Date.now()}`
      const messages = (params && params.messages) || []
      const last = messages.length ? messages[messages.length - 1].content : ''
      const reply = `（Mock 流式回复）你说的是：「${last}」`
      const chunks = reply.match(/.{1,4}/g) || []
      let index = 0
      const timer = setInterval(() => {
        if (index >= chunks.length) {
          clearInterval(timer)
          emit('vault:action_stream', { stream_id: streamId, done: true, ok: true, output: reply, error: '' })
          return
        }
        emit('vault:action_stream', { stream_id: streamId, delta: chunks[index] })
        index += 1
      }, 70)
      return { ok: true, stream_id: streamId }
    },

    // ── SSH 控制台（Mock：本地模拟回显，不建立真实连接）──
    async ssh_open(credentialId, interactive = false) {
      requireUnlocked()
      const id = `mock-ssh-${Date.now()}`
      state.mockSshSessions[id] = { cwd: '~' }
      return {
        ok: true,
        session_id: id,
        summary: 'mock@example.com',
        mode: 'shell',
        shell_kind: interactive ? 'pty' : 'pipe',
        interactive: !!interactive,
        history_off: true,
        host_key: 'SHA256:mock',
        banner: 'Mock SSH 会话',
      }
    },

    async ssh_exec(sessionId, command) {
      requireUnlocked()
      const session = state.mockSshSessions[sessionId]
      if (!session) return { ok: false, error: '会话不存在或已断开', closed: true }
      const cmd = String(command || '').trim()
      if (cmd.startsWith('cd ')) session.cwd = cmd.slice(3).trim() || '~'
      return {
        ok: true,
        output: `（Mock）已执行：${cmd}`,
        cwd: session.cwd,
        exit_code: 0,
      }
    },

    async ssh_close(sessionId) {
      delete state.mockSshSessions[sessionId]
      return { ok: true }
    },

    // ── SSH 文件管理（Mock：固定虚拟目录，不建立真实连接）──
    async ssh_files_open(credentialId) {
      requireUnlocked()
      const id = `mock-sftp-${Date.now()}`
      state.mockSshFiles[id] = { path: '/home/mock' }
      return {
        ok: true,
        session_id: id,
        summary: 'mock@example.com',
        mode: 'files',
        host_key: 'SHA256:mock',
      }
    },

    async ssh_files_list(sessionId, path = '') {
      requireUnlocked()
      const session = state.mockSshFiles[sessionId]
      if (!session) return { ok: false, error: '会话不存在或已断开' }
      const base = String(path || session.path || '/home/mock')
      const home = '/home/mock'
      let entries
      if (base === '/' || base === '') {
        entries = [
          { name: 'home', path: '/home', is_dir: true, is_link: false, size: 0, mtime: 0 },
          { name: 'etc', path: '/etc', is_dir: true, is_link: false, size: 0, mtime: 0 },
          { name: 'readme.txt', path: '/readme.txt', is_dir: false, is_link: false, size: 42, mtime: 0 },
        ]
      } else if (base === '/etc') {
        entries = [
          { name: 'hostname', path: '/etc/hostname', is_dir: false, is_link: false, size: 12, mtime: 0 },
          { name: 'hosts', path: '/etc/hosts', is_dir: false, is_link: false, size: 96, mtime: 0 },
        ]
      } else {
        entries = [
          { name: 'downloads', path: `${home}/downloads`, is_dir: true, is_link: false, size: 0, mtime: 0 },
          { name: 'notes.txt', path: `${home}/notes.txt`, is_dir: false, is_link: false, size: 38, mtime: 0 },
        ]
      }
      const parent = base === '/' ? '/' : base.replace(/\/[^/]*$/, '') || '/'
      return { ok: true, path: base, home, parent, entries, truncated: false }
    },

    async ssh_files_read(sessionId, path, maxBytes = null) {
      requireUnlocked()
      if (!state.mockSshFiles[sessionId]) return { ok: false, error: '会话不存在或已断开' }
      const name = String(path || '').split('/').pop() || 'file.txt'
      const text = `（Mock）${name} 的预览内容\n第二行示例文本。\n`
      const b64 = btoa(unescape(encodeURIComponent(text)))
      return {
        ok: true,
        name,
        path,
        size: text.length,
        mime: 'text/plain',
        kind: 'text',
        truncated: false,
        content_b64: b64,
      }
    },

    async ssh_files_upload(sessionId, directory, name, contentB64) {
      requireUnlocked()
      if (!state.mockSshFiles[sessionId]) return { ok: false, error: '会话不存在或已断开' }
      const size = Math.floor(String(contentB64 || '').length * 0.75)
      return { ok: true, path: `${directory || ''}/${name}`, size }
    },

    async ssh_files_download(sessionId, remotePath, localPath) {
      requireUnlocked()
      if (!state.mockSshFiles[sessionId]) return { ok: false, error: '会话不存在或已断开' }
      return { ok: true, path: localPath, size: 0 }
    },

    async ssh_files_delete(sessionId, remotePath, recursive = false) {
      requireUnlocked()
      if (!state.mockSshFiles[sessionId]) return { ok: false, error: '会话不存在或已断开' }
      return { ok: true, path: remotePath, deleted: recursive ? 1 : 1 }
    },

    async ssh_files_create(sessionId, directory, name, isDir = false, contentB64 = '') {
      requireUnlocked()
      if (!state.mockSshFiles[sessionId]) return { ok: false, error: '会话不存在或已断开' }
      const size = Math.floor(String(contentB64 || '').length * 0.75)
      return { ok: true, path: `${directory || ''}/${name}`, name, is_dir: !!isDir, size }
    },

    async ssh_files_rename(sessionId, remotePath, newName) {
      requireUnlocked()
      if (!state.mockSshFiles[sessionId]) return { ok: false, error: '会话不存在或已断开' }
      const base = String(remotePath || '').replace(/\/[^/]*$/, '')
      return {
        ok: true,
        path: `${base}/${newName}`,
        old_path: remotePath,
        name: newName,
        renamed: true,
      }
    },

    // ── 系统「另存为」 ────────────────────────────────────
    async pick_save_path(defaultName = '', fileTypes = null) {
      await delay(80)
      const safe = String(defaultName || 'download')
        .replace(/[\\/:*?"<>|]/g, '_')
        .replace(/\.\./g, '_')
        .slice(0, 120) || 'download'
      return { ok: true, path: `/mock/downloads/${safe}` }
    },

    // ── 备份 / 恢复 ────────────────────────────────────────
    async export_backup(scope = 'all', encrypted = true) {
      await delay(140)
      requireUnlocked()
      const count = scope === 'all' ? state.credentials.length : state.credentials.length
      return { ok: true, path: `/mock/keyrealm-backup-${Date.now()}.json`, count, encrypted: !!encrypted }
    },

    async import_backup() {
      await delay(220)
      requireUnlocked()
      return {
        ok: true, encrypted: false, imported: 0,
        skipped_plugin: 0, skipped_duplicate: 0, failed_count: 0, failed: [],
        created_groups: 0,
        log_file: 'import-20260101-000000.log', failed_log_file: '',
        path: '/mock/keyrealm-backup.json',
      }
    },

    // ── 日志 ──────────────────────────────────────────────
    async get_log_config() {
      await delay(40)
      return { level: state.logLevel, levels: clone(LOG_LEVELS), log_file: MOCK_LOG_FILE }
    },

    // mock 里没有真的「用系统程序打开文件」这回事，回个成功保持按钮可用即可
    async open_log_file(name) {
      await delay(60)
      return { ok: true, path: `/mock/logs/${name}` }
    },

    async open_external_url(url) {
      await delay(60)
      // 开发模式没有 pywebview，退回浏览器新标签页；白名单与后端保持一致
      if (url === 'https://github.com/YZBRH/keyrealm') {
        window.open(url, '_blank', 'noopener')
        return { ok: true }
      }
      return { ok: false, message: '不允许打开该链接' }
    },

    async set_log_level(level) {
      await delay(80)
      const next = String(level || '').trim().toUpperCase()
      if (!LOG_LEVELS.includes(next)) {
        return { ok: false, message: `无效日志级别：${level || '(空)'}` }
      }
      state.logLevel = next
      mockLog('backend.api', 'INFO', `日志级别已设置为 ${next}`)
      return { ok: true, level: next }
    },

    async get_logs(limit = 200, level = '') {
      await delay(80)
      const max = Math.max(1, Math.min(Number(limit) || 200, 2000))
      const threshold = String(level || '').trim().toUpperCase()
      const filtered =
        threshold && LOG_LEVELS.includes(threshold)
          ? state.logs.filter((entry) => LOG_LEVEL_VALUES[entry.level] >= LOG_LEVEL_VALUES[threshold])
          : state.logs
      const entries = filtered.slice(-max).map((entry) => entry.text)
      return { ok: true, entries, count: entries.length, log_file: MOCK_LOG_FILE }
    },

    async clear_logs() {
      await delay(60)
      state.logs.length = 0
      mockLog('backend.api', 'INFO', '日志已清空')
      return { ok: true, message: '日志已清空' }
    },

    async get_mcp_operation_logs(limit = 200, search = '') {
      await delay(50)
      const q = String(search || '').trim().toLowerCase()
      const rows = state.mcpOperationLogs.filter((row) => {
        if (!q) return true
        return [row.client_ip, row.tool, row.operation, row.params, row.result, row.message]
          .some((value) => String(value || '').toLowerCase().includes(q))
      })
      const entries = rows.slice(0, Math.max(1, Math.min(Number(limit) || 200, 1000))).map((row) => {
        const { params, result, ...rest } = row
        return {
          ...rest,
          params_preview: String(params || '').slice(0, 200),
          result_preview: String(result || '').slice(0, 200),
        }
      })
      return { ok: true, entries: clone(entries), count: entries.length }
    },

    async get_mcp_operation_log(id) {
      await delay(30)
      const row = state.mcpOperationLogs.find((item) => item.id === id)
      if (!row) return { ok: false, message: '记录不存在' }
      return { ok: true, entry: clone(row) }
    },

    async clear_mcp_operation_logs() {
      await delay(50)
      const removed = state.mcpOperationLogs.length
      state.mcpOperationLogs.length = 0
      return { ok: true, removed }
    },

    // ── 程序内更新（dev 桩：不跑 git / 网络，返回假数据）────
    async get_update_channel() {
      await delay(40)
      return { channel: state.updateChannel || 'formal' }
    },
    async set_update_channel(channel) {
      await delay(40)
      state.updateChannel = channel === 'test' ? 'test' : 'formal'
      return { ok: true, channel: state.updateChannel }
    },
    async get_update_proxy() {
      await delay(40)
      return { ok: true, mode: 'global', proxy_id: '', resolved: '' }
    },
    async set_update_proxy(mode, proxyId = '') {
      await delay(40)
      return { ok: true, mode, proxy_id: proxyId, resolved: '' }
    },
    async start_update_check() {
      await delay(200)
      return { ok: true, task_id: 'mock-check' }
    },
    async get_update_check_result() {
      await delay(40)
      return {
        ok: true,
        kind: 'formal',
        has_update: false,
        reason: 'dev mock：未联网，视为与远端一致',
        current: { version: '1.3.0', commit: 'mock000', schema_version: '1.0.0', frozen: false, source_ok: true },
        latest: { version: '1.3.0', commit: 'mock000', schema_version: '1.0.0' },
        db_change: false,
        db_chain: [],
        source_ok: true,
        checked_at: new Date().toISOString(),
      }
    },
    async get_update_auto_check() {
      await delay(20)
      return { enabled: true }
    },
    async set_update_auto_check(enabled) {
      await delay(40)
      return { ok: true, enabled: Boolean(enabled) }
    },
    async get_update_token() {
      await delay(40)
      const token = String(state.updateToken || '')
      return {
        ok: true,
        configured: !!token,
        mask: token ? maskSecret(token) : '',
      }
    },
    async set_update_token(token) {
      await delay(60)
      const text = String(token || '').trim()
      if (!text) {
        state.updateToken = ''
        return { ok: true, configured: false, mask: '' }
      }
      if (!state.unlocked) return { ok: false, message: '请先解锁后再保存访问令牌' }
      state.updateToken = text
      return { ok: true, configured: true, mask: maskSecret(text) }
    },
    async take_update_notice() {
      await delay(20)
      return {}
    },
    async update_check(kind = 'formal') {
      await delay(400)
      return {
        ok: true,
        kind,
        has_update: false,
        reason: 'dev mock：未联网，视为与远端一致',
        current: { version: '1.3.0', commit: 'mock000', schema_version: '1.0.0', frozen: false, source_ok: true },
        latest: { version: '1.3.0', commit: 'mock000', schema_version: '1.0.0' },
        db_change: false,
        db_chain: [],
        source_ok: true,
        prepared: null,
      }
    },
    async update_status() {
      await delay(40)
      return {}
    },
    async db_migration_status() {
      await delay(40)
      return { ok: true, disk: '1.0.0', app: '1.0.0', needs_migration: false, chain: [] }
    },
    async start_update() {
      await delay(120)
      return { ok: true, message: 'dev mock：已模拟发起更新（不会真的关闭程序）' }
    },
    async apply_prepared_update() {
      await delay(120)
      return { ok: true, message: 'dev mock：已模拟交棒安装（不会真的关闭程序）' }
    },
  }

  return api
}

/** 在普通浏览器中安装 Mock 桥接（仅开发模式调用）。 */
export async function installDevBridge(gracePeriod = 800) {
  if (window.pywebview && window.pywebview.api) return false
  await delay(gracePeriod)
  if (window.pywebview && window.pywebview.api) return false

  window.pywebview = { api: createMockApi() }
  window.__VAULT_MOCK__ = { password: MOCK_PASSWORD }
  window.dispatchEvent(new CustomEvent('pywebviewready'))
  console.info(
    `[Keyrealm] 开发模式：未检测到 pywebview，已启用内存 Mock 后端。主密码：${MOCK_PASSWORD}`,
  )
  return true
}
