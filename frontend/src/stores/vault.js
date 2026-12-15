import { defineStore } from 'pinia'
import { api } from '@/api'
import { inlineIcon } from '@/utils/pluginIcon'

const emptyFilters = () => ({
  group_id: null,
  credential_type: null,
  credential_types: null,
  status: null,
  search: '',
})

const emptyBatch = () => ({
  running: false,
  done: 0,
  total: 0,
  currentName: '',
  status: '',
  // 后台任务 id：横幅上的「取消」据此中断当前批量验证
  taskId: '',
  // 本次要验证的凭据 id（由 batch_started 事件给）。让对应行的「验证」按钮转成 loading，
  // 免得用户对着已被后台处理的条目重复点。
  ids: [],
  // 谁触发的：manual / mcp / schedule。**只用于决定要不要整页互斥**——只有用户自己点的
  // （manual）才锁整页；MCP 与定时任务都在用户没看着的时候跑，锁住界面只会让人莫名点不动。
  trigger: '',
  result: null,
})

/**
 * 按用户保存的顺序清单重排一项列表（用于目录树的类别层与插件层）。
 *
 * 语义与侧栏导航一致（见 AppLayout.vue 的 applyOrder）：
 * - 清单里有的按其顺序排在**前**；
 * - 清单里没有的（新增的插件、或用户从未拖过的类别）按**自然顺序追加到末尾**；
 * - 清单里已不存在的键（插件被卸载 / 改名）直接忽略。
 *
 * 这样即使插件增删改名，已保存的顺序也不会失效，更不需要迁移脚本。
 */
function applyTreeOrder(items, order, keyOf) {
  if (!Array.isArray(order) || !order.length) return items
  const pending = new Map(items.map((item) => [keyOf(item), item]))
  const ordered = []
  for (const key of order) {
    const item = pending.get(key)
    if (item) {
      ordered.push(item)
      pending.delete(key)
    }
  }
  for (const item of items) {
    if (pending.has(keyOf(item))) ordered.push(item)
  }
  return ordered
}

// 列表请求序号：快速翻页 / 连续改筛选时，只让最后一次请求的结果落到 state，
// 避免慢的旧响应把界面覆盖回上一页。
let credentialsFetchSeq = 0
// 当前页请求（按 id 批量取已装饰行）单独编号：它不应作废还在路上的轻量排序行请求，
// 否则「筛选刷新途中翻页」会把新的筛选结果丢掉。
let credentialsPageSeq = 0
// 并发请求的 loading 计数：排序行与当前页可能同时在途，单个 finally 不能提前关掉转圈。
let credentialsLoadingDepth = 0

function beginCredentialsLoading(store) {
  credentialsLoadingDepth += 1
  store.loadingCredentials = true
}

function endCredentialsLoading(store) {
  credentialsLoadingDepth = Math.max(0, credentialsLoadingDepth - 1)
  if (credentialsLoadingDepth === 0) store.loadingCredentials = false
}
// 插件列表的并发请求合并（多个页面同时挂载时只发一次）
let pluginsInflight = null

export const useVaultStore = defineStore('vault', {
  state: () => ({
    credentials: [],
    // 名称 / 分组 / 状态排序用的轻量行（只有排序键 + 行标识，无凭据值 / 掩码）。
    // 表格里的 credentials 只保留当前页的已装饰行，二者分两段取数。
    credentialSortRows: [],
    sortRowsLoaded: false,
    // 当前筛选条件下的总条数（服务端分页 / 轻量排序行都来自后端；全量模式 = credentials.length）
    credentialTotal: 0,
    // 最近一次列表请求，用于「凭据变化」事件后按当前模式刷新（避免每次都拉全量）
    lastCredentialsRequest: null,
    groups: [],
    plugins: [],
    // 目录树的自定义顺序（类别 / 插件两层）。存的是**顺序清单**而非全量快照：没被列到的
    // 条目按自然顺序追加到末尾，因此新增插件不会让已存顺序失效。空数组 = 该层用默认顺序。
    treeOrder: { categories: [], plugins: [] },
    // 顺序只需在本会话首次拉到插件列表时取一次；用户拖拽后是本地改 + 回存，不必反复拉。
    treeOrderLoaded: false,
    loadingCredentials: false,
    filters: emptyFilters(),
    batch: emptyBatch(),
  }),

  getters: {
    enabledPlugins: (state) => state.plugins.filter((plugin) => plugin.enabled),

    pluginByType: (state) => {
      const map = {}
      state.plugins.forEach((plugin) => {
        map[plugin.credential_type] = plugin
      })
      return map
    },

    // 类型下拉一律只列**已启用**的插件：禁用插件不该出现在「新建凭据」的类型里
    // （选不到就不会新建出「一建好就验证不了」的凭据），
    // 也不该出现在系统设置的「指定类型」里（定时验证本就跳过禁用插件）。
    // 注意：这只是**下拉可选项**的收窄；已禁用插件名下**已有**凭据的渲染（编辑表单的
    // fields_schema、凭据列表的置灰与状态）一律走 pluginByType，不受这里影响。
    typeOptions() {
      return this.enabledPlugins.map((plugin) => ({
        label: `${inlineIcon(plugin.icon, '')} ${plugin.name}`.trim(),
        value: plugin.credential_type,
      }))
    },

    /** 按类别分组的类型选项（供可搜索下拉的分组展示） */
    typeGroups() {
      const groups = {}
      this.enabledPlugins.forEach((plugin) => {
        const key = plugin.category || ''
        if (!groups[key]) {
          groups[key] = { label: plugin.category_name || plugin.category || '其他', options: [] }
        }
        groups[key].options.push({
          label: `${inlineIcon(plugin.icon, '')} ${plugin.name}`.trim(),
          value: plugin.credential_type,
        })
      })
      return Object.values(groups)
    },

    /** 左侧目录树：类别节点 → 服务节点（与 plugins/ 目录层次一致） */
    pluginTree: (state) => {
      const categories = {}
      state.plugins.forEach((plugin) => {
        // 被禁用且名下没有凭据的插件：目录树里不再显示它（避免树里挂一堆点进去没内容的空节点）
        if (!plugin.enabled && !(plugin.credential_count || 0)) return
        const key = plugin.category || ''
        if (!categories[key]) {
          categories[key] = {
            id: `cat:${key || 'root'}`,
            label: plugin.category_name || plugin.category || '其他',
            icon: plugin.category_icon || '📁',
            category: key,
            rel_path: key,
            children: [],
          }
        }
        categories[key].children.push({
          id: `type:${plugin.credential_type}`,
          label: plugin.name,
          icon: inlineIcon(plugin.icon),
          icon_image: plugin.icon_image || null,
          // 深色主题下这个 logo 要不要垫浅色底，由后端逐个判定（backend/icon_ink.py）
          icon_lift: !!plugin.icon_lift,
          credential_type: plugin.credential_type,
          category: key,
          rel_path: plugin.rel_path || '',
          count: plugin.credential_count || 0,
        })
      })
      return applyTreeOrder(Object.values(categories), state.treeOrder.categories,
        (cat) => cat.category).map((cat) => ({
        ...cat,
        children: applyTreeOrder(cat.children, state.treeOrder.plugins,
          (child) => child.credential_type),
        count: cat.children.reduce((sum, child) => sum + child.count, 0),
        types: cat.children.map((child) => child.credential_type),
      }))
    },

    groupOptions: (state) =>
      state.groups.map((group) => ({ label: group.name, value: group.id })),
  },

  actions: {
    clear() {
      // 作废在途的列表请求：锁库后旧响应不能再把凭据塞回内存
      credentialsFetchSeq += 1
      credentialsPageSeq += 1
      credentialsLoadingDepth = 0
      this.loadingCredentials = false
      this.credentials = []
      // 先清标志再清数组：sync watcher 看到空数组时不会再触发取页
      this.sortRowsLoaded = false
      this.credentialSortRows = []
      this.credentialTotal = 0
      this.lastCredentialsRequest = null
      this.groups = []
      this.plugins = []
      this.treeOrder = { categories: [], plugins: [] }
      // 锁库后设置可能在别处被改（例如从备份恢复），解锁时重新同步一次
      this.treeOrderLoaded = false
      this.filters = emptyFilters()
      this.batch = emptyBatch()
    },

    // ── 凭据 ──────────────────────────────────────────────
    async fetchCredentials() {
      const seq = ++credentialsFetchSeq
      credentialsPageSeq += 1
      beginCredentialsLoading(this)
      try {
        const items = await api.listCredentials(this.filters)
        if (seq !== credentialsFetchSeq) return this.credentials
        this.credentials = Array.isArray(items) ? items : []
        this.credentialTotal = this.credentials.length
        this.lastCredentialsRequest = { kind: 'full' }
        // 新的全量列表落地后，旧的「按 id 取页」响应不能再覆盖表格
        credentialsPageSeq += 1
      } finally {
        endCredentialsLoading(this)
      }
      return this.credentials
    },

    /** 服务端分页：只拉当前页（时间类排序由后端保证全局有序）。 */
    async fetchCredentialsPage({ offset = 0, limit = 50, sortField = 'created_at',
      sortDir = 'desc' } = {}) {
      const seq = ++credentialsFetchSeq
      credentialsPageSeq += 1
      beginCredentialsLoading(this)
      try {
        const res = await api.listCredentialsPage(this.filters, offset, limit,
          sortField, sortDir)
        if (seq !== credentialsFetchSeq) return this.credentials
        this.credentials = Array.isArray(res && res.items) ? res.items : []
        this.credentialTotal = Number(res && res.total) || 0
        this.lastCredentialsRequest = { kind: 'page', offset, limit, sortField, sortDir }
        credentialsPageSeq += 1
      } finally {
        endCredentialsLoading(this)
      }
      return this.credentials
    },

    /** 轻量排序行：当前筛选下只取排序键 + 行标识（无凭据值 / 掩码）。
     *  名称 / 分组 / 状态的排序仍在前端用 Collator 做，但不必再把全量完整行拉回来。 */
    async fetchCredentialSortRows() {
      const seq = ++credentialsFetchSeq
      credentialsPageSeq += 1
      beginCredentialsLoading(this)
      try {
        const res = await api.listCredentialSortKeys(this.filters)
        if (seq !== credentialsFetchSeq) return this.credentialSortRows
        // 先更新计数 / 标志 / 刷新入口，最后再换数组：视图对 credentialSortRows
        // 有 sync watcher，它触发时必须看到一致的 store 状态。
        this.credentialTotal = Number(res && res.total) || 0
        this.sortRowsLoaded = true
        this.lastCredentialsRequest = { kind: 'sort' }
        // 排序键变了：还在路上的「按 id 取页」（旧顺序）作废
        credentialsPageSeq += 1
        this.credentialSortRows = Array.isArray(res && res.items) ? res.items : []
      } finally {
        endCredentialsLoading(this)
      }
      return this.credentialSortRows
    },

    /** 按 id 批量取已装饰行（保持顺序、缺失 id 跳过），只替换当前页。
     *  不改变 lastCredentialsRequest：刷新入口仍是「重新取轻量排序行」。 */
    async fetchCredentialsByIds(ids) {
      const seq = ++credentialsPageSeq
      beginCredentialsLoading(this)
      try {
        const items = await api.listCredentialsByIds(Array.isArray(ids) ? ids : [])
        if (seq !== credentialsPageSeq) return this.credentials
        this.credentials = Array.isArray(items) ? items : []
      } finally {
        endCredentialsLoading(this)
      }
      return this.credentials
    },

    /** 按最近一次请求的模式刷新（凭据增删改 / 事件回调后调用）。 */
    async refreshCredentials() {
      const last = this.lastCredentialsRequest
      if (!last) return this.credentials
      if (last.kind === 'page') return this.fetchCredentialsPage(last)
      if (last.kind === 'sort') return this.fetchCredentialSortRows()
      return this.fetchCredentials()
    },

    /** 当前筛选下的**候选清单**（批量验证 / 删除 / 去重对话框用），不覆盖表格数据。
     *  只取 id / 名称 / 类型 / 分组 / 状态这些展示与勾选所需的最小字段：完整已装饰行在
     *  2 万条时约 8.5MB，而对话框既不展示凭据值也不需要掩码。 */
    async fetchCredentialCandidates() {
      const res = await api.listCredentialCandidates(this.filters)
      return Array.isArray(res && res.items) ? res.items : []
    },

    async createCredential(payload) {
      const created = await api.createCredential(payload)
      if (created && created.id != null) this.upsertCredential(created)
      await Promise.all([this.fetchGroups(), this.fetchPlugins()])
      return created
    },

    async updateCredential(id, payload) {
      const updated = await api.updateCredential(id, payload)
      if (updated && updated.id != null) this.upsertCredential(updated)
      await Promise.all([this.fetchGroups(), this.fetchPlugins()])
      return updated
    },

    /** 手动覆盖状态；只影响本条凭据，不重拉分组/插件。 */
    async setCredentialStatus(id, status, note = '') {
      const result = await api.setCredentialStatus(id, status, note)
      const updated = result && result.credential ? result.credential : result
      if (updated && updated.id != null) this.upsertCredential(updated)
      return result
    },

    async deleteCredential(id) {
      const result = await api.deleteCredential(id)
      this.credentials = this.credentials.filter((item) => item.id !== id)
      if (this.sortRowsLoaded) {
        const before = this.credentialSortRows.length
        this.credentialSortRows = this.credentialSortRows.filter((item) => item.id !== id)
        this.credentialTotal = Math.max(
          0, this.credentialTotal - (before - this.credentialSortRows.length),
        )
      }
      await Promise.all([this.fetchGroups(), this.fetchPlugins()])
      return result
    },

    async deleteCredentials(ids) {
      const list = (ids || []).map(Number)
      const result = await api.deleteCredentials(list)
      const remove = new Set(list)
      this.credentials = this.credentials.filter((item) => !remove.has(item.id))
      if (this.sortRowsLoaded) {
        const before = this.credentialSortRows.length
        this.credentialSortRows = this.credentialSortRows.filter((item) => !remove.has(item.id))
        this.credentialTotal = Math.max(
          0, this.credentialTotal - (before - this.credentialSortRows.length),
        )
      }
      await Promise.all([this.fetchGroups(), this.fetchPlugins()])
      return result
    },

    async verifyCredential(id) {
      const result = await api.verifyCredential(id)
      const target = this.credentials.find((item) => item.id === id)
      if (target) {
        const now = new Date().toISOString()
        target.status = result.status
        target.status_detail = { ...(target.status_detail || {}), message: result.message }
        if (result.account_info) target.status_detail.account_info = result.account_info
        target.last_verified_at = now
        if (result.status === 'valid' || result.status === 'restricted') target.last_valid_at = now
      }
      return result
    },

    /** 批量验证：进度与结果通过后端事件驱动（见 applyBatchProgress / applyBatchDone）。
     *  concurrency / timeout 来自「批量验证」对话框，传了即随本次验证落库。 */
    async batchVerify(scope = 'all', groupId = null, credentialType = null, credentialIds = null,
      concurrency = null, timeout = null) {
      // 先把 trigger 写成 manual：这里的入口只有用户在对话框里点「验证 N 条」一种，
      // 而 batch_started 事件要等后端线程起来才到——中间那段空窗期若 trigger 为空，
      // 整页互斥会滞后一拍。写死反而准确。
      this.batch = { ...emptyBatch(), running: true, trigger: 'manual' }
      try {
        return await api.batchVerify(scope, groupId, credentialType, credentialIds,
          concurrency, timeout)
      } catch (err) {
        this.batch.running = false
        throw err
      }
    },

    /** 批量验证的运行参数（并发线程数 / 请求超时）与取值范围，用于对话框回填。 */
    async fetchBatchOptions() {
      return await api.getBatchOptions()
    },

    // ── 分组 ──────────────────────────────────────────────
    async fetchGroups() {
      const items = await api.listGroups()
      this.groups = Array.isArray(items) ? items : []
      return this.groups
    },

    async createGroup(payload) {
      const created = await api.createGroup(payload.name, payload.description || '', payload.color || '#409EFF')
      await this.fetchGroups()
      return created
    },

    async updateGroup(id, payload) {
      const updated = await api.updateGroup(id, payload)
      await this.fetchGroups()
      return updated
    },

    async deleteGroup(id) {
      const result = await api.deleteGroup(id)
      await Promise.all([this.fetchGroups(), this.refreshCredentials()])
      return result
    },

    // ── 插件（放入 plugins/ 目录后重启或手动刷新加载）────
    async fetchPlugins(sync = false) {
      const items = await api.listPlugins(sync)
      this.plugins = (Array.isArray(items) ? items : []).map((plugin) => ({
        ...plugin,
        enabled: !!plugin.enabled,
      }))
      // 目录树顺序只需本会话拉一次；拿到插件列表后立刻同步，保证树首次渲染就是用户排的顺序。
      if (!this.treeOrderLoaded) await this.fetchTreeOrder()
      return this.plugins
    },

    /** 页面挂载时用：已有插件列表就不重复拉。
     *  插件列表带 74 个插件的完整字段表 + 图标 data URL（约 350KB），每次切页都重拉
     *  会让切换明显发卡；插件增改删有 ``vault:plugins_changed`` 事件统一刷新。 */
    async ensurePlugins() {
      if (this.plugins && this.plugins.length) return this.plugins
      if (!pluginsInflight) {
        pluginsInflight = this.fetchPlugins().finally(() => { pluginsInflight = null })
      }
      return pluginsInflight
    },

    /** 拉取用户自定义的目录树顺序（失败不抛：顺序拉不到就按默认顺序展示，不应挡住界面） */
    async fetchTreeOrder() {
      try {
        const result = await api.getTreeOrder()
        this.treeOrder = {
          categories: Array.isArray(result?.categories) ? result.categories : [],
          plugins: Array.isArray(result?.plugins) ? result.plugins : [],
        }
        this.treeOrderLoaded = true
      } catch {
        this.treeOrder = { categories: [], plugins: [] }
        this.treeOrderLoaded = true
      }
      return this.treeOrder
    },

    /** 保存目录树顺序。先本地生效（拖拽后界面立刻按新序渲染），再回存；回存失败则整体回退。 */
    async saveTreeOrder(categories, plugins) {
      const previous = this.treeOrder
      const next = {
        categories: (categories || []).map(String),
        plugins: (plugins || []).map(String),
      }
      this.treeOrder = next
      try {
        const result = await api.setTreeOrder(next.categories, next.plugins)
        this.treeOrder = {
          categories: Array.isArray(result?.categories) ? result.categories : next.categories,
          plugins: Array.isArray(result?.plugins) ? result.plugins : next.plugins,
        }
      } catch (err) {
        this.treeOrder = previous
        throw err
      }
      return this.treeOrder
    },

    /** 恢复目录树默认顺序（清掉两层清单） */
    async resetTreeOrder() {
      return await this.saveTreeOrder([], [])
    },

    /** 启用/禁用插件；随后刷新插件列表（凭据行的置灰由 pluginByType 派生，无需重拉凭据） */
    async setPluginEnabled(credentialType, enabled) {
      const result = await api.setPluginEnabled(credentialType, enabled)
      await this.fetchPlugins()
      return result
    },

    // ── 后端事件 ──────────────────────────────────────────
    upsertCredential(credential) {
      const index = this.credentials.findIndex((item) => item.id === credential.id)
      if (index === -1) {
        // 只有「全量列表」模式下才把新 id 插进数组。服务端分页（kind=page）与轻量排序
        // （kind=sort）里 credentials 只是当前页：非本页凭据的 credential_updated 事件
        // 若也 unshift，就会在表格里冒出「幽灵行」（实测行数 10→11、顺序错乱）。
        // 这类情况交给页面自己的刷新/翻页去拿正确数据。
        const kind = this.lastCredentialsRequest && this.lastCredentialsRequest.kind
        if (!kind || kind === 'full') this.credentials.unshift(credential)
        return
      }
      this.credentials.splice(index, 1, { ...this.credentials[index], ...credential })
    },

    applyCredentialUpdated(credential) {
      if (!credential || credential.id == null) return
      this.upsertCredential(credential)
    },

    applyBatchProgress(detail) {
      if (!detail) return
      this.batch.running = true
      this.batch.done = detail.current ?? this.batch.done
      this.batch.total = detail.total ?? this.batch.total
      this.batch.currentName = detail.credential_name || ''
      this.batch.status = detail.status || ''
    },

    /** 批量验证开始：记下本次涉及的凭据 id（行内按钮据此转 loading），并顺手重置进度，
     *  免得上一次的计数在第一条进度到达前先显示出来。 */
    applyBatchStarted(detail) {
      if (!detail) return
      this.batch.running = true
      this.batch.done = 0
      this.batch.total = detail.total ?? 0
      this.batch.currentName = ''
      this.batch.status = ''
      this.batch.trigger = detail.trigger || ''
      this.batch.taskId = detail.task_id || ''
      this.batch.ids = Array.isArray(detail.credentials) ? detail.credentials : []
    },

    async applyBatchDone(detail) {
      this.batch.running = false
      // 结束时必须清掉：留着会让整批条目一直显示 loading，直到下一次批量验证
      this.batch.ids = []
      this.batch.trigger = ''
      this.batch.taskId = ''
      this.batch.result = detail || null
      await this.refreshCredentials()
      return this.batch.result
    },

    /** 重载页面后把仍在跑的批量验证接回界面。
     *  started / progress 都是「推送」事件，重载后已经错过，只能拿一次任务快照兜底。
     *  任务里不存凭据 id，所以行内 loading 恢复不了——这里只保证横幅还能显示进度。
     *  也同样不存触发方，故**不置 trigger**：重载后默认不锁整页（拿不准时宁可放过，
     *  锁错了用户会莫名点不动；后端另有 in-flight 保护，重复点也不会真的重跑）。 */
    async resumeBatchFromTasks() {
      if (this.batch.running) return
      let list = []
      try {
        list = await api.listTasks()
      } catch {
        // 未解锁 / 后端未就绪：静默，批量验证本来就是后台自己的事
        return
      }
      const task = (Array.isArray(list) ? list : []).find(
        (item) => item && item.kind === 'batch_verify' && item.status === 'running',
      )
      if (!task) return
      this.batch.running = true
      this.batch.done = Number(task.current) || 0
      this.batch.total = Number(task.total) || 0
      this.batch.currentName = task.text || ''
      this.batch.taskId = task.id || ''
    },

    async cancelBatch() {
      if (!this.batch.running) return { ok: false, message: '当前没有进行中的批量验证' }
      let taskId = this.batch.taskId
      if (!taskId) {
        // 页面重载后可能还没接上任务快照：现查一次，避免「按钮点了没反应」
        const list = await api.listTasks()
        const task = (Array.isArray(list) ? list : []).find(
          (item) => item && item.kind === 'batch_verify' && item.status === 'running',
        )
        taskId = task && task.id
        if (taskId) this.batch.taskId = taskId
      }
      if (!taskId) return { ok: false, message: '找不到正在运行的批量验证任务' }
      const result = await api.cancelTask(taskId)
      if (result && result.ok === false) {
        throw new Error(result.message || '取消失败')
      }
      return result
    },
  },
})