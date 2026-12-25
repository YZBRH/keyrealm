"""用可控请求运行任务列表和角标的实际事件绑定，不连接后端。"""
import subprocess
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / 'frontend/src'


def run_sync(test):
    view = (SRC / 'views/Tasks.vue').read_text(encoding='utf-8')
    layout = (SRC / 'components/AppLayout.vue').read_text(encoding='utf-8')
    script = '''
    import assert from 'node:assert/strict'
    import {createTaskSync, upsertTask, updateRunningIds} from './utils/taskSync.js'
    const ref = value => ({value}), computed = fn => ({get value() { return fn() }})
    const tasks = ref([]), loading = ref(false), requests = [], errors = []
    const ElMessage = {error: msg => errors.push(msg)}
    const api = {listTasks: () => new Promise((resolve, reject) => requests.push({resolve, reject}))}
    ''' + view[view.index('const { refresh: load,'):view.index('async function cancelTask')] + layout[
        layout.index('const runningIds ='):layout.index('// 侧栏品牌')
    ] + '''
    const push = detail => {onTasksEvent({detail}); onTasksChanged({detail})}
    const A = {id:'A', status:'running', created_at:'2026-02-01'}
    const B = {id:'B', status:'running', created_at:'2026-01-01'}
    const refresh = () => Promise.all([load(), refreshTaskCount()])
    const finish = (offset, rows) => requests.slice(offset, offset+2).forEach(r => r.resolve([...rows]))
    ''' + test
    result = subprocess.run(['node', '--input-type=module', '-e', script], cwd=SRC,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_running_first():
    run_sync('''
    push(B); push(A); push({...B, current:2})
    assert.deepEqual(tasks.value.map(t => t.id), ['A','B'])
    push({...A, status:'done'})
    assert.deepEqual(tasks.value.map(t => t.id), ['B','A'])
    assert.equal(runningCount.value, 1)
    push({...B, status:'failed'})
    assert.deepEqual(tasks.value.map(t => t.id), ['A','B'])
    ''')


def test_refresh_replays_push_and_ignores_stale_response():
    run_sync('''
    const old = refresh(), latest = refresh()
    push(A); push({...A, status:'done'})
    finish(2, [A,B]); await latest
    finish(0, [A]); await old
    assert.deepEqual(tasks.value, [B, {...A, status:'done'}])
    assert.deepEqual([...runningIds.value], ['B'])
    assert.equal(runningCount.value, 1)
    assert.equal(loading.value, false)
    ''')


def test_badge_releases_finished_ids():
    run_sync('''
    for (let id=0; id<1000; id++) {
      for (let i=0; i<2; i++) onTasksChanged({detail:{id, status:'running'}})
      assert.equal(runningCount.value, 1)
      for (let i=0; i<2; i++) onTasksChanged({detail:{id:String(id), status:'done'}})
    }
    assert.equal(runningIds.value.size, 0)
    assert.equal(runningCount.value, 0)
    ''')
