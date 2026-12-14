import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { test } from 'node:test'
import { EventEmitter, once } from 'node:events'
import { PassThrough } from 'node:stream'
import ts from 'typescript'

const require = createRequire(import.meta.url)
const source = await readFile(new URL('../src/main/external_browser.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const localRequire = (specifier) => {
  if (specifier === './engine') return { getEngineDir: () => '', getPythonPath: () => '', getPythonSpawnEnvironment: () => ({}) }
  if (specifier === './app-dirs') return { getClientPaths: () => ({
    databasePath: 'D:\\software\\codex\\isolated-test.db',
    browserProfilesDir: 'D:\\software\\codex\\browser-profiles'
  }) }
  if (specifier === './probe') return { captureExternalBaiyingResponse: () => undefined }
  return require(specifier)
}

function loadBrowserModule(requireStub = localRequire, globals = {}) {
  const moduleValue = { exports: {} }
  new Function('exports', 'require', 'module', ...Object.keys(globals), compiled)(
    moduleValue.exports, requireStub, moduleValue, ...Object.values(globals)
  )
  return moduleValue.exports
}

const { prepareManagedBrowserRetry, bridgeProcessTreeTermination, validateManagedProfilePath } = loadBrowserModule()

test('每个千川档案解析到不同的专属 Chrome 资料目录，同一档案稳定复用', () => {
  const first = validateManagedProfilePath('qianchuan-1')
  const second = validateManagedProfilePath('qianchuan-2')
  assert.notEqual(first, second)
  assert.equal(first, validateManagedProfilePath('qianchuan-1'))
  assert.ok(first.endsWith('qianchuan-1'))
  assert.ok(second.endsWith('qianchuan-2'))
})

test('断线后只自动恢复带完整商品 ID 检查点的选品执行', () => {
  assert.deepEqual(
    prepareManagedBrowserRetry('inspect-selection', { includeCategoryTree: true }),
    { includeCategoryTree: true }
  )
  assert.deepEqual(
    prepareManagedBrowserRetry('open', { url: 'https://buyin.jinritemai.com' }),
    { url: 'https://buyin.jinritemai.com' }
  )
  assert.deepEqual(
    prepareManagedBrowserRetry('run-selection', { previewOnly: true }),
    { previewOnly: true }
  )
  const resumable = prepareManagedBrowserRetry('run-selection', {
    previewOnly: false,
    candidateSnapshot: [{ cardIndex: 4, productId: '商品ID-1' }],
    selectedIndexes: [4]
  })
  assert.equal(resumable.refreshCandidatesById, true)
  assert.equal(prepareManagedBrowserRetry('run-selection', { selectedIndexes: [4] }), null)
  assert.equal(prepareManagedBrowserRetry('run-selection', {
    candidateSnapshot: [{ cardIndex: 4, title: '缺少商品 ID' }],
    selectedIndexes: [4]
  }), null)
  assert.equal(prepareManagedBrowserRetry('run-selection', {
    candidateSnapshot: [{ cardIndex: 4, productId: '商品ID-1' }],
    selectedIndexes: [5]
  }), null)
})

test('Windows 客户端退出时按进程树清理桥接 Python，但不结束 Chrome', () => {
  assert.deepEqual(bridgeProcessTreeTermination('win32', 1234), {
    command: 'taskkill',
    args: ['/pid', '1234', '/T', '/F']
  })
  assert.equal(bridgeProcessTreeTermination('win32', undefined), null)
  assert.equal(bridgeProcessTreeTermination('linux', 1234), null)
})

function selectionBridgeFixture() {
  const timers = new Map()
  const children = []
  const events = new EventEmitter()
  const options = { profileKey: 'account-1' }
  const kills = []
  const spawn = (command, args) => {
    if (command === 'taskkill') {
      kills.push(Number(args[1]))
      return Object.assign(new EventEmitter(), { unref() {} })
    }
    assert.equal(args[1], 'watch')
    const child = Object.assign(new EventEmitter(), {
      pid: 100 + children.length, exitCode: null,
      stdout: new PassThrough(), stderr: new PassThrough(), stdin: new PassThrough(),
      kill() { kills.push(child.pid) },
      emitLine(data) { child.stdout.write(JSON.stringify(data) + '\n') },
      finish() { child.exitCode = 1; child.emit('exit', 1); child.emit('close', 1) }
    })
    children.push(child)
    child.stdin.on('data', (line) => events.emit('command', child, JSON.parse(line)))
    queueMicrotask(() => child.emitLine({ type: 'ready' }))
    return child
  }
  const client = loadBrowserModule((name) => {
    if (name === 'fs') return { existsSync: () => true, mkdirSync() {}, readFileSync: () => '50000' }
    if (name === 'child_process') return { spawn }
    return localRequire(name)
  }, {
    fetch: async () => ({ ok: true, json: async () => ({ webSocketDebuggerUrl: 'ws://127.0.0.1:50000' }) }),
    setTimeout: (fn, ms) => { const key = {}; timers.set(key, { fn, ms }); return key },
    clearTimeout: (key) => timers.delete(key)
  })
  const fire = (ms) => {
    const entry = [...timers].find(([, timer]) => timer.ms === ms)
    assert.ok(entry, '未找到定时器 ' + ms)
    timers.delete(entry[0])
    entry[1].fn()
  }
  const run = (data = { previewOnly: true }, progress) =>
    client.commandManagedBrowser('run-selection', data, options, progress)
  return { run, next: () => once(events, 'command'), children, kills, fire, timers,
    close: () => client.closeManagedAccountBrowser(options) }
}

test('只读连接卡住先等桥接退出，再重试一次，第二次失败显示卡点', async () => {
  const f = selectionBridgeFixture()
  const first = f.next()
  const result = f.run()
  const [child, command] = await first
  child.emitLine({ id: command.id, type: 'progress', stage: '检查百应选品标签' })
  f.fire(600_000)
  assert.deepEqual(f.kills, [child.pid])
  child.emitLine({ id: command.id, type: 'result', ok: true })
  await assert.rejects(f.close(), /仍有执行中的操作/)
  assert.equal(f.children.length, 1)
  const second = f.next()
  child.finish()
  const [retry, request] = await second
  assert.equal(request.previewOnly, true)
  retry.emitLine({ id: request.id, type: 'progress', stage: '创建百应选品后台页' })
  f.fire(600_000)
  retry.finish()
  await assert.rejects(result, /重连一次.*创建百应选品后台页/)
  assert.deepEqual(f.kills, [child.pid, retry.pid])
  assert.equal(f.children.length, 2)
  assert.equal(f.timers.size, 0)
})

test('同一账号只读重连后返回新桥接结果，原筛选和来源游标不变', async () => {
  const f = selectionBridgeFixture()
  const sent = f.next()
  const settings = { _candidatePoolCollectOnly: true, _sourceCategoryTabOffsets: { hotSpot: 3 } }
  const progress = []
  const result = f.run({ previewOnly: true, settings }, (item) => progress.push(item))
  const [child] = await sent
  f.fire(600_000)
  const next = f.next()
  child.finish()
  const [retry, command] = await next
  assert.deepEqual(command.settings, settings)
  assert.equal(progress.at(-1).stage, '重新连接百应选品页')
  retry.emitLine({ type: 'result', id: command.id, ok: true, candidateCount: 3 })
  assert.equal((await result).candidateCount, 3)
  assert.deepEqual(f.kills, [child.pid])
  assert.equal(f.timers.size, 0)
})

test('只读选品每次超时都先回收该次命令登记的标签，再决定是否重试', async () => {
  const f = selectionBridgeFixture()
  const first = f.next()
  const result = f.run()
  const [child, command] = await first
  const targetId = '1'.repeat(32)
  const retryTargetId = '2'.repeat(32)
  child.emitLine({ id: 'other-command', type: 'selection-tab', targetId: '3'.repeat(32) })
  child.emitLine({ id: command.id, type: 'selection-tab', targetId: 'invalid' })
  child.emitLine({ id: command.id, type: 'selection-tab', targetId })
  f.fire(600_000)
  const cleanup = f.next()
  child.finish()
  const [nextChild, cleanupCommand] = await cleanup
  assert.equal(cleanupCommand.action, 'cleanup-selection-tabs')
  assert.deepEqual(cleanupCommand.targetIds, [targetId])

  const retried = f.next()
  nextChild.emitLine({ id: cleanupCommand.id, type: 'result', ok: true, retainedTargetIds: [] })
  const [retryChild, retry] = await retried
  assert.equal(retryChild, nextChild)
  assert.equal(retry.action, 'run-selection')
  retryChild.emitLine({ id: retry.id, type: 'selection-tab', targetId: retryTargetId })
  f.fire(600_000)
  const lastCleanup = f.next()
  retryChild.finish()
  const [cleanupChild, cleanupRetryCommand] = await lastCleanup
  assert.equal(cleanupRetryCommand.action, 'cleanup-selection-tabs')
  assert.deepEqual(cleanupRetryCommand.targetIds, [retryTargetId])
  cleanupChild.emitLine({ id: cleanupRetryCommand.id, type: 'result', ok: true, retainedTargetIds: [] })
  await assert.rejects(result, /只读选品已重连一次/)
  assert.deepEqual(f.kills, [child.pid, retryChild.pid])
  assert.equal(f.timers.size, 0)
})

test('超时诊断需保留已登记页面时不重放选品命令', async () => {
  const f = selectionBridgeFixture()
  const first = f.next()
  const result = f.run()
  const [child, command] = await first
  const targetId = 'a'.repeat(32)
  child.emitLine({ id: command.id, type: 'selection-tab', targetId })
  f.fire(600_000)
  const cleanup = f.next()
  child.finish()
  const [nextChild, cleanupCommand] = await cleanup
  assert.equal(cleanupCommand.action, 'cleanup-selection-tabs')
  const commandsAfterCleanup = []
  nextChild.stdin.on('data', (line) => commandsAfterCleanup.push(JSON.parse(line)))
  nextChild.emitLine({ id: cleanupCommand.id, type: 'result', ok: true, retainedTargetIds: [targetId] })
  await assert.rejects(result, /有选品标签需核查，已保留原页面/)
  assert.deepEqual(commandsAfterCleanup, [])
  assert.equal(f.timers.size, 0)
})

test('正式消费超时仍保留已尝试商品，不进入只读重放', async () => {
  const f = selectionBridgeFixture()
  const sent = f.next()
  const result = f.run({
    previewOnly: false, settings: { _poolConsumerOnly: true, _visibleSourcesOnly: true },
    selectedIndexes: [0, 1], candidateSnapshot: [{ cardIndex: 0, productId: '1' }, { cardIndex: 1, productId: '2' }]
  })
  const [child, { id }] = await sent
  for (const phase of ['ready', 'started', 'attempting']) {
    child.emitLine({ type: 'selection-checkpoint', id, phase, productId: '1' })
  }
  f.fire(600_000)
  child.finish()
  const response = await result
  assert.equal(response.poolConsumerTimedOut, true)
  assert.equal(response.completed[0].cartAttempted, true)
  assert.equal(response.completed[0].cartAdded, false)
  assert.deepEqual(response.preCartUntouchedProductIds, ['2'])
  assert.equal(f.children.length, 1)
})

test('只读选品从发出命令起使用交接版固定时限，阶段变化不重设计时', async () => {
  const f = selectionBridgeFixture()
  const sent = f.next()
  const result = f.run()
  const [child, { id }] = await sent
  const report = (stage, index) => child.emitLine({ id, type: 'progress', stage, index, total: 209 })
  const timer = () => [...f.timers.keys()][0]
  const start = timer()
  assert.equal(f.timers.get(start).ms, 600_000)
  for (const [stage, index] of [
    ['检查百应选品标签'], ['创建百应选品后台页'], ['读取优先选品来源'],
    ['打开百应选品广场'], ['只读核验候选条件', 11], ['只读核验候选条件', 12]
  ]) {
    report(stage, index)
    assert.equal(timer(), start)
    assert.equal(f.timers.get(start).ms, 600_000)
  }
  assert.ok([...f.timers.values()].every(({ ms }) => ms > 61_000))
  child.emitLine({ type: 'result', id, ok: true, candidateCount: 2 })
  assert.equal((await result).candidateCount, 2)
  assert.equal(f.timers.size, 0)
  assert.deepEqual(f.kills, [])
})

test('只读超时无法确认桥接退出时不重放、不关闭浏览器', async () => {
  const f = selectionBridgeFixture()
  const sent = f.next()
  const result = f.run()
  const [child] = await sent
  f.fire(600_000)
  f.fire(10_000)
  await assert.rejects(result, /尚未确认选品桥接退出/)
  await assert.rejects(f.run(), /等待超时的选品桥接退出/)
  await assert.rejects(f.close(), /仍有执行中的操作/)
  assert.equal(f.children.length, 1)
  child.finish()
})

test('桥接上另有加车请求时不结束进程，也不自动重放', async () => {
  const f = selectionBridgeFixture()
  const sent = f.next()
  const result = f.run()
  const [child, read] = await sent
  const next = f.next()
  const cart = f.run({ previewOnly: false })
  const [, action] = await next
  f.fire(600_000)
  await assert.rejects(result, /浏览器还有其他请求/)
  child.emitLine({ type: 'progress', id: read.id, stage: '只读核验候选条件', index: 1, total: 5 })
  child.emitLine({ type: 'result', id: read.id, ok: true })
  f.fire(600_000)
  await assert.rejects(cart, /操作超时/)
  assert.equal(action.previewOnly, false)
  assert.deepEqual(f.kills, [])
  assert.equal(f.children.length, 1)
  assert.equal(f.timers.size, 0)
})

function browserCloseFixture({ onConnect, onCloseCommand, onProbe } = {}) {
  const originalPort = 50372
  const originalPath = '/devtools/browser/bda784be-09b6-45b0-afdd-aeddca87edd3'
  const originalUrl = `ws://127.0.0.1:${originalPort}${originalPath}`
  const options = { profileKey: 'account-close-fixture' }
  const attempts = []
  const commands = []
  const fixture = {
    originalUrl,
    currentRecord: `${originalPort}\n${originalPath}\n`,
    listening: true,
    attempts,
    commands
  }

  class DebugSocket extends EventTarget {
    static CLOSING = 2
    readyState = 0

    constructor(url) {
      super()
      attempts.push(url)
      queueMicrotask(() => {
        if (onConnect?.(fixture, attempts.length) === false) {
          this.dispatchEvent(new Event('error'))
        } else {
          this.readyState = 1
          this.dispatchEvent(new Event('open'))
        }
      })
    }

    send(message) {
      commands.push(JSON.parse(message))
      onCloseCommand?.(fixture)
      queueMicrotask(() => this.dispatchEvent(new MessageEvent('message', { data: '{"id":1,"result":{}}' })))
    }

    close() {
      this.readyState = 3
      queueMicrotask(() => this.dispatchEvent(new Event('close')))
    }
  }

  const requireStub = (specifier) => {
    if (specifier === 'fs') {
      return {
        ...require(specifier),
        mkdirSync: () => {},
        readFileSync: (path) => {
          assert.ok(path.endsWith('DevToolsActivePort'), path)
          return fixture.currentRecord
        }
      }
    }
    if (specifier === 'child_process') return { spawn: () => assert.fail('关闭流程启动了 Chrome 或 Python 桥接') }
    return localRequire(specifier)
  }
  let time = 0
  const client = loadBrowserModule(requireStub, {
    Date: { now: () => (time += 3100) },
    setTimeout: (callback, milliseconds) => setTimeout(callback, milliseconds === 250 ? 0 : milliseconds),
    WebSocket: DebugSocket,
    fetch: async (url) => {
      assert.equal(url, `http://127.0.0.1:${originalPort}/json/version`)
      await onProbe?.(fixture)
      if (!fixture.listening) throw new TypeError('fetch failed', { cause: { code: 'ECONNREFUSED' } })
      return { ok: true, json: async () => ({ webSocketDebuggerUrl: originalUrl }) }
    }
  })
  return { ...fixture, state: fixture, client, options }
}

test('关闭连接首次失败时只重试同一个 Chrome，会话退出才返回成功', async () => {
  const { client, options, attempts, commands, originalUrl } = browserCloseFixture({
    onConnect: (_fixture, attempt) => attempt !== 1,
    onCloseCommand: (fixture) => { fixture.listening = false }
  })
  assert.equal(await client.closeManagedAccountBrowser(options), true)
  assert.deepEqual(attempts, [originalUrl, originalUrl])
  assert.deepEqual(commands, [{ id: 1, method: 'Browser.close' }])
})

test('Chrome 回应关闭命令但仍在运行时最多发送两次并报告未关闭', async () => {
  const { client, options, attempts, commands } = browserCloseFixture()
  await assert.rejects(client.closeManagedAccountBrowser(options), /重试后仍未确认账号浏览器关闭.*仍保持运行/)
  assert.equal(attempts.length, 2)
  assert.equal(commands.length, 2)
})

test('会话在重试前被替换时不会关闭新窗口，也不会确认可以切号', async () => {
  const { client, options, attempts, commands, originalUrl } = browserCloseFixture({
    onConnect: (fixture) => {
      fixture.currentRecord = '50401\n/devtools/browser/cd0d3c53-12a2-412c-a58e-b97005d7b91e\n'
      fixture.listening = false
      return false
    }
  })
  await assert.rejects(client.closeManagedAccountBrowser(options), /会话已变化/)
  assert.deepEqual(attempts, [originalUrl])
  assert.deepEqual(commands, [])
})

test('端口暂时超时不算关闭，端口明确停止监听才通过', async () => {
  const unreachable = browserCloseFixture({
    onProbe: () => { throw new DOMException('probe timed out', 'TimeoutError') }
  })
  await assert.rejects(unreachable.client.closeManagedAccountBrowser(unreachable.options), /仍未确认账号浏览器关闭/)
  assert.deepEqual(unreachable.attempts, [])

  const alreadyClosed = browserCloseFixture()
  alreadyClosed.state.listening = false
  assert.equal(await alreadyClosed.client.closeManagedAccountBrowser(alreadyClosed.options), true)
  assert.deepEqual(alreadyClosed.attempts, [])
})

test('同一账号的重复关闭请求共用一次关闭，会话确认前禁止重新打开', async () => {
  let allowProbe
  const ready = new Promise((resolve) => { allowProbe = resolve })
  const { client, options, commands } = browserCloseFixture({
    onProbe: () => ready,
    onCloseCommand: (fixture) => { fixture.listening = false }
  })
  const first = client.closeManagedAccountBrowser(options)
  const second = client.closeManagedAccountBrowser(options)
  allowProbe()
  try {
    await assert.rejects(client.commandManagedBrowser('open', {}, options), /专属浏览器正在关闭/)
  } finally {
    assert.deepEqual(await Promise.all([first, second]), [true, true])
  }
  assert.deepEqual(commands, [{ id: 1, method: 'Browser.close' }])
})
