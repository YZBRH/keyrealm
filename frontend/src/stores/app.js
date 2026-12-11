import { defineStore } from 'pinia'
import { api } from '@/api'
import { useVaultStore } from './vault'
import { useMcpStore } from './mcp'

let bootstrapPromise = null

// 活动上报节流：后端据此判定空闲，无需每次鼠标移动都打一趟桥
const ACTIVITY_REPORT_INTERVAL = 30 * 1000
let lastActivityReport = 0

// ── 仪表盘首屏预取 ──────────────────────────────────────────
// 解锁成功后到仪表盘挂载之间，有一段「路由切换 + 外层布局挂载」的空窗。
// dashboard_overview 不依赖这两者，先发起就能把它的 IPC 耗时叠进空窗里。
// Dashboard.vue 仍然照常调用 api.getDashboardOverview()，这里给该调用挂一个
// **一次性**缓存：下一次调用直接拿到预取 Promise（消费后失效），因此不会重复请求；
// 超过 TTL 或已锁库则回落到原始实现。
const DASHBOARD_PREFETCH_TTL_MS = 5000
const DASHBOARD_PREFETCH = Symbol.for('keyrealm.dashboardPrefetch')

const dashboardPrefetch = api[DASHBOARD_PREFETCH] || (() => {
  const state = { current: null }
  const original = api.getDashboardOverview
  api.getDashboardOverview = function (...args) {
    const hit = state.current
    state.current = null
    if (hit && Date.now() - hit.at <= DASHBOARD_PREFETCH_TTL_MS) return hit.promise
    return original.apply(this, args)
  }
  state.prefetch = function () {
    state.current = null
    const promise = api.getDashboardOverview()
    // 没人消费（解锁后没进仪表盘就再次锁库）时也要吞掉失败，避免 unhandledRejection；
    // 真正的错误仍会通过 Dashboard 的 load() 走原有的 error + 重试路径。
    if (promise && typeof promise.catch === 'function') promise.catch(() => {})
    state.current = { promise, at: Date.now() }
    return promise
  }
  state.clear = function () {
    state.current = null
  }
  Object.defineProperty(api, DASHBOARD_PREFETCH, { value: state })
  return state
})()

export const useAppStore = defineStore('app', {
  state: () => ({
    bootstrapped: false,
    initialized: false,
    unlocked: false,
    tray: {
      mcp_running: false,
      mcp_host: '127.0.0.1',
      mcp_port: 8765,
      active_tokens: 0,
      is_locked: true,
    },
  }),

  actions: {
    /** 读取初始化/解锁状态。可安全重复调用（并发去重 + 结果缓存）。
     *
     * **失败会抛出**，由调用方决定重试——这点很关键：以前这里把异常吞掉并置
     * `initialized = false`，等于把「读不到」说成「没注册」，用户会被扔到注册页面
     * （看起来就像数据丢了），而且因为下面把 `bootstrapped` 置了真，之后再也不会重试。
     */
    async bootstrap(force = false) {
      if (this.bootstrapped && !force) return
      if (bootstrapPromise && !force) return bootstrapPromise

      const task = (async () => {
        try {
          const initResult = await api.isInitialized()
          this.initialized = !!(initResult && initResult.initialized)
          if (this.initialized) {
            const unlockedResult = await api.isUnlocked()
            this.unlocked = !!(unlockedResult && unlockedResult.unlocked)
          } else {
            this.unlocked = false
          }
          this.bootstrapped = true   // 只有**成功**才算引导完成；失败时留 false，下次调用会重试
        } catch (err) {
          // 前端控制台用户看不到——把真实原因回传到后端日志（best-effort，这条本身失败就算了）。
          api.logFrontendError(
            `读取初始化状态失败：${err && err.message ? err.message : String(err)}`
          ).catch(() => {})
          throw err
        }
      })()

      bootstrapPromise = task
      try {
        await task
      } finally {
        bootstrapPromise = null
      }
    },

    async setupMasterPassword(password) {
      const result = await api.setupMasterPassword(password)
      this.initialized = true
      this.unlocked = true
      // 托盘里随解锁变化的只有 is_locked，本地同步即可；不再串行等 get_tray_status。
      this.tray.is_locked = false
      dashboardPrefetch.prefetch()
      return result
    },

    async unlock(password) {
      const result = await api.unlock(password)
      this.unlocked = true
      // 解锁只改变托盘里的 is_locked，其余字段（MCP 运行状态等）由 vault:mcp_status
      // 事件维持新鲜、启动时也已拉过一次。这里不再 await get_tray_status——
      // 免得把一趟 IPC 挡在路由跳转与首屏预取前面。
      this.tray.is_locked = false
      dashboardPrefetch.prefetch()
      return result
    },

    /** 锁定后的前端收尾：清空内存明文、标记托盘为已锁。**不**调后端。
     *  既用于用户点「立即锁定」，也用于后端广播 vault:locked（托盘/空闲自动锁）时。 */
    applyLocked() {
      this.unlocked = false
      this.tray.is_locked = true
      // 预取快照属于已解锁数据，锁库后必须丢弃，不能再被下一次挂载误用。
      dashboardPrefetch.clear()
      useVaultStore().clear()
      useMcpStore().clear()
    },

    /** 锁定保险库并清空内存中的明文数据。 */
    async lock() {
      try {
        await api.lockVault()
      } finally {
        this.applyLocked()
      }
    },

    /** 上报用户活动（节流至 30s 一次），供后端「空闲自动锁定」计时。
     *  未解锁时不上报——锁着的时候后端也不该攒活动。失败静默：这只是个计时信号。 */
    reportActivity() {
      if (!this.unlocked) return
      const now = Date.now()
      if (now - lastActivityReport < ACTIVITY_REPORT_INTERVAL) return
      lastActivityReport = now
      try {
        const p = api.touchActivity()
        if (p && typeof p.catch === 'function') p.catch(() => {})
      } catch {
        // 桥未就绪等情况：忽略
      }
    },

    async refreshTray() {
      try {
        const status = await api.getTrayStatus()
        if (status) {
          this.tray = {
            mcp_running: !!status.mcp_running,
            mcp_host: status.mcp_host || '127.0.0.1',
            mcp_port: status.mcp_port ?? 8765,
            active_tokens: status.active_tokens ?? 0,
            is_locked: !!status.is_locked,
          }
        }
      } catch {
        // 托盘状态为辅助信息，失败不阻塞主流程
      }
    },

    async minimizeToTray() {
      const result = await api.minimizeToTray()
      await this.refreshTray()
      return result
    },
  },
})