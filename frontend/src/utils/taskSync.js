function taskId(task) {
  return String(task?.id ?? '')
}

export function updateRunningIds(ids, task) {
  const id = taskId(task)
  if (!id) return
  if (task.status === 'running') ids.add(id)
  else ids.delete(id)
}

export function upsertTask(list, snapshot) {
  const id = taskId(snapshot)
  const index = list.findIndex(task => taskId(task) === id)
  const running = snapshot.status === 'running'
  if (index >= 0) {
    // 普通进度推送不移动行；跨组时才按后端顺序重新插入。
    if ((list[index].status === 'running') === running) {
      list[index] = snapshot
      return
    }
    list.splice(index, 1)
  }
  const before = list.findIndex(task => {
    if ((task.status === 'running') !== running) return running
    return (task.created_at || '') <= (snapshot.created_at || '')
  })
  if (before < 0) list.push(snapshot)
  else list.splice(before, 0, snapshot)
}

/** 列表与角标各用独立实例。只在最新一次全量请求期间缓存每个 ID 的最后一条推送。 */
export function createTaskSync({ fetchList, replace, apply, setLoading, onError }) {
  let sequence = 0
  let pending = null

  async function refresh() {
    const request = ++sequence
    pending = new Map()
    setLoading?.(true)
    try {
      const list = await fetchList()
      if (request !== sequence) return
      replace(Array.isArray(list) ? list : [])
      for (const snapshot of pending.values()) apply(snapshot)
    } catch (err) {
      if (request === sequence) onError?.(err)
    } finally {
      if (request === sequence) {
        pending = null
        setLoading?.(false)
      }
    }
  }

  function onEvent(event) {
    const snapshot = event?.detail
    const id = taskId(snapshot)
    if (!id) return refresh()
    pending?.set(id, snapshot)
    apply(snapshot)
  }

  return { refresh, onEvent }
}
