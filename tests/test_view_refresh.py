"""用受控 Promise 验证页面请求时序，不连接运行中的应用。"""
import sqlite3
import subprocess
from pathlib import Path


VIEWS = Path(__file__).resolve().parents[1] / 'frontend/src/views'


def run_view(name, sections, test):
    source = (VIEWS / f'{name}.vue').read_text(encoding='utf-8')
    blocks = []
    for start, end in sections:
        i = source.index(start)
        blocks.append(source[i:source.index(end, i)])
    script = '''
    const assert = require('node:assert/strict')
    const ref = value => ({value})
    const document = {hidden:false, addEventListener() {}}
    const api = {}, requests = [], errors = []
    const request = () => new Promise((resolve, reject) => requests.push({resolve, reject}))
    const ElMessage = {error: msg => errors.push(msg), success() {}}
    let mount, activate, leave
    const onMounted = fn => mount = fn, onActivated = fn => activate = fn, onDeactivated = fn => leave = fn
    const tick = () => new Promise(resolve => setImmediate(resolve))
    ;(async () => {
    ''' + '\n'.join(blocks) + '\n' + test + '\n})().catch(err => { console.error(err); process.exitCode = 1 })'
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


LOGS = [('const mcpLogs =', 'function prettyJson')]


def test_detail_limit_refetch_and_clear():
    run_view('Logs', LOGS, '''
    let mcpLoadSeq = 0, count = 0
    api.getMcpOperationLog = async id => ({entry:{id, version: ++count}})
    api.getMcpOperationLogs = async () => ({entries:[{id:0},{id:1}]})
    const expand = row => onMcpExpandChange(row, [row])
    for (let id=0; id<=200; id++) await expand({id})
    assert.equal(mcpDetails.size, 200)
    await loadMcpLogs()
    const [old, hit] = mcpLogs.value
    assert.equal(old.detail, undefined)
    assert.equal(hit.detail.version, 2)
    await expand(hit)
    await expand(old)
    assert.equal(old.detail.version, 202)
    assert(!mcpDetails.has(1))
    cacheMcpDetail(2, {version:999})
    await expand({id:201})
    assert.equal(mcpDetails.get(2).version, 999)
    assert(!mcpDetails.has(3))
    const ElMessageBox = {confirm() {}}
    api.clearMcpOperationLogs = async () => {}
    api.getMcpOperationLog = request
    const late = expand({id:202})
    await clearMcpLogs()
    requests[0].resolve({entry:{id:202}})
    await late
    assert.equal(mcpDetails.size, 0)
    ''')


def test_empty_logs_mount_activation_and_retry():
    run_view('Logs', LOGS + [('onMounted(() =>', 'onDeactivated(() =>')], '''
    let mcpLoadSeq = 0, pageActive = false, now = 0
    Date.now = () => now
    const noop = () => {}, handleVisibilityChange = noop, startAutoRefresh = noop
    const loadLogConfig = noop, loadLogs = noop, cancelAnimationFrame = noop
    const requestAnimationFrame = fn => fn()
    api.getMcpOperationLogs = request
    mount(); activate()
    assert.equal(requests.length, 1)
    requests[0].resolve({entries:[]}); await tick()
    now = 29999; activate()
    assert.equal(requests.length, 1)
    now = 30001; activate()
    requests[1].reject(new Error('timeout')); await tick()
    activate()
    assert.equal(requests.length, 3)
    assert.deepEqual(errors, ['timeout'])
    requests[2].resolve({entries:[]}); await tick()
    assert(!mcpLogsLoading.value)
    ''')


def test_dashboard_serial_refresh_and_leave():
    run_view('Dashboard', [('const pageActive =', '/**'), ('onActivated(() =>', 'onBeforeUnmount(() =>')], '''
    const loading = ref(true), refreshing = ref(false), overview = ref('initial'), error = ref('')
    let reloadTimer
    const startClock = () => {}, stopClock = () => {}
    api.getDashboardOverview = request
    activate(); scheduleReload(); load(); scheduleReload()
    assert.equal(requests.length, 1)
    requests[0].resolve('stale'); await tick()
    assert.equal(overview.value, 'initial')
    assert.equal(requests.length, 2)
    assert(loading.value)
    requests[1].resolve('fresh'); await tick()
    assert.equal(overview.value, 'fresh')
    assert(!loading.value && !refreshing.value)
    assert.equal(requests.length, 2)
    load(true); scheduleReload(); leave()
    requests[2].resolve('late'); await tick()
    assert.equal(requests.length, 3)
    assert.equal(overview.value, 'fresh')
    activate(); leave(); activate()
    assert.equal(requests.length, 4)
    requests[3].resolve('old page'); await tick()
    assert.equal(overview.value, 'fresh')
    requests[4].reject(new Error('timeout')); await tick()
    assert.equal(error.value, 'timeout')
    assert(!loading.value && !refreshing.value)
    ''')


def test_plugin_cleanup_single_commit(monkeypatch):
    from backend import database as db

    conn = sqlite3.connect(':memory:')
    monkeypatch.setattr(db, 'get_conn', lambda: conn)
    conn.execute('CREATE TABLE plugins (credential_type TEXT)')
    conn.execute("INSERT INTO plugins VALUES ('a'), ('b'), ('c')")
    conn.commit()
    queries = []
    conn.set_trace_callback(queries.append)
    db.delete_plugin_records([])
    assert not queries
    db.delete_plugin_records(['a', 'b'])
    assert queries.count('COMMIT') == 1
    assert conn.execute('SELECT * FROM plugins').fetchall() == [('c',)]
    db.delete_plugin_record('c')
    assert not conn.execute('SELECT * FROM plugins').fetchall()
    conn.close()
