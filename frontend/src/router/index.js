import { createRouter, createWebHashHistory } from 'vue-router'
import { useAppStore } from '@/stores/app'

import AppLayout from '@/components/AppLayout.vue'
import Unlock from '@/views/Unlock.vue'
import Dashboard from '@/views/Dashboard.vue'

import { LAZY_VIEWS } from './prefetch'

// pywebview 通过 file:// 加载，必须使用 hash 模式，否则刷新/跳转会 404。
const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    {
      path: '/',
      component: AppLayout,
      redirect: '/dashboard',
      children: [
        { path: 'dashboard', name: 'dashboard', component: Dashboard, meta: { title: '仪表盘' } },
        { path: 'credentials', name: 'credentials', component: LAZY_VIEWS['/credentials'], meta: { title: '凭据管理' } },
        { path: 'plugins', name: 'plugins', component: LAZY_VIEWS['/plugins'], meta: { title: '插件管理' } },
        { path: 'groups', name: 'groups', component: LAZY_VIEWS['/groups'], meta: { title: '分组管理' } },
        { path: 'mcp', name: 'mcp', component: LAZY_VIEWS['/mcp'], meta: { title: 'MCP 设置' } },
        { path: 'logs', name: 'logs', component: LAZY_VIEWS['/logs'], meta: { title: '日志' } },
        { path: 'tasks', name: 'tasks', component: LAZY_VIEWS['/tasks'], meta: { title: '任务' } },
        { path: 'settings', name: 'settings', component: LAZY_VIEWS['/settings'], meta: { title: '系统设置' } },
        { path: 'backup', name: 'backup', component: LAZY_VIEWS['/backup'], meta: { title: '备份' } },
        { path: 'about', name: 'about', component: LAZY_VIEWS['/about'], meta: { title: '关于' } },
      ],
    },
    // 注册页只在「尚未初始化」时需要，正常启动（已初始化 → 解锁页）永远用不到。
    // 改成路由级懒加载，把它的组件与样式从启动主 chunk 里拿出去。
    { path: '/setup', name: 'setup', component: () => import('@/views/Setup.vue') },
    { path: '/unlock', name: 'unlock', component: Unlock },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})

// 启动时读保险库状态。**读不到 ≠ 没初始化** —— 桥还没就绪、或这次调用失败时，绝不能把用户
// 扔到「注册」页面：那看起来就像数据丢了，而且会诱使用户去重新初始化一个已存在的库。
// 故失败时做几次有界重试（只在**抛异常**时重试，「读成功但确实没初始化」不重试）。
const BOOTSTRAP_DEADLINE_MS = 25000   // 总预算：再久就别让用户干等一片空白了
const BOOTSTRAP_RETRY_DELAY_MS = 800

async function readVaultState(appStore) {
  const deadline = Date.now() + BOOTSTRAP_DEADLINE_MS
  for (let attempt = 0; ; attempt++) {
    try {
      await appStore.bootstrap()
      return
    } catch (err) {
      console.error(`[Keyrealm] 读取保险库状态失败（第 ${attempt + 1} 次）：`, err)
      if (Date.now() >= deadline) return
      await new Promise((resolve) => setTimeout(resolve, BOOTSTRAP_RETRY_DELAY_MS))
    }
  }
}

router.beforeEach(async (to) => {
  const appStore = useAppStore()
  await readVaultState(appStore)

  if (!appStore.initialized) {
    return to.name === 'setup' ? true : { name: 'setup' }
  }
  if (!appStore.unlocked) {
    return to.name === 'unlock' ? true : { name: 'unlock' }
  }
  if (to.name === 'setup' || to.name === 'unlock') {
    return { name: 'dashboard' }
  }
  return true
})

export default router