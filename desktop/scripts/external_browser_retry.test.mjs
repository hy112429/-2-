import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { readFile } from 'node:fs/promises'
import { PassThrough } from 'node:stream'
import { createRequire } from 'node:module'
import { test } from 'node:test'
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
  new Function('exports', 'require', 'module', ...Object.keys(globals), compiled + `
    module.exports.pageOperationsForTest = () => accountPageOperations.size;
    module.exports.replaceVideoWorkerForTest = worker => { runProductVideoBrowser = worker; };
    module.exports.occupyDownloadForTest = options => {
      const key = canonicalProfilePath(resolveProfilePath(options, false));
      productVideoProfiles.add(key);
      return () => { productVideoProfiles.delete(key); deferredProductVideoClose.delete(key); };
    };`)(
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

function readOnlySelectionFixture() {
  const children = []
  const terminations = []
  const timers = new Map()
  const progress = []
  const warnings = []
  let clock = 0
  const requireStub = (specifier) => {
    if (specifier === 'fs') {
      return { existsSync: () => true, mkdirSync: () => {}, readFileSync: () => '50372\n' }
    }
    if (specifier === 'child_process') {
      return { spawn(executable, args) {
        const child = new EventEmitter()
        if (executable === 'taskkill') {
          terminations.push(args)
          child.unref = () => {}
          return child
        }
        assert.equal(executable, 'fixture-python')
        child.pid = children.length + 1000
        child.exitCode = null
        child.stdout = new PassThrough()
        child.stderr = new PassThrough()
        child.writes = []
        child.stdin = { write: (line) => child.writes.push(JSON.parse(line)) }
        child.send = (message) => child.stdout.write(JSON.stringify(message) + '\n')
        child.exit = () => { child.exitCode = 1; child.emit('exit', 1) }
        child.close = () => { child.stdout.end(); child.stderr.end(); child.emit('close', 1) }
        children.push(child)
        queueMicrotask(() => child.send({ type: 'ready' }))
        return child
      } }
    }
    if (specifier === './engine') {
      return { getEngineDir: () => '', getPythonPath: () => 'fixture-python', getPythonSpawnEnvironment: () => ({}) }
    }
    return localRequire(specifier)
  }
  const client = loadBrowserModule(requireStub, {
    process: { env: {}, platform: 'win32' },
    Date: { now: () => clock },
    console: { warn: (message) => warnings.push(message), info: (message) => warnings.push(message) },
    setTimeout: (callback, milliseconds) => {
      const id = Symbol()
      timers.set(id, { callback, milliseconds, dueAt: clock + milliseconds })
      return id
    },
    clearTimeout: (id) => timers.delete(id),
    fetch: async (url) => {
      assert.equal(url, 'http://127.0.0.1:50372/json/version')
      return { ok: true, json: async () => ({ webSocketDebuggerUrl: 'ws://127.0.0.1:50372/devtools/browser/fixture' }) }
    }
  })
  const options = { profileKey: 'account-4' }
  const data = { previewOnly: true, settings: { _collectorSourceKey: 'selectionSquare', _sourceCategoryTabOffsets: { selectionSquare: 3 } } }
  return {
    client, children, terminations, progress, warnings, options, data,
    run: () => client.commandManagedBrowser('run-selection', data, options, (value) => progress.push(value)),
    advance: (ms) => { clock += ms },
    fire: (milliseconds) => {
      const matches = [...timers].filter(([, timer]) => timer.milliseconds === milliseconds)
      assert.equal(matches.length, 1)
      const [id, timer] = matches[0]
      timers.delete(id)
      clock = Math.max(clock, timer.dueAt)
      timer.callback()
    }
  }
}

const afterBridgeEvent = () => new Promise((done) => setImmediate(done))

test('只读采集等待旧桥接完整退出，仅重试本轮同一来源与游标一次', async () => {
  const fixture = readOnlySelectionFixture()
  const result = fixture.run()
  await afterBridgeEvent()
  const [old] = fixture.children
  const [initial] = old.writes
  fixture.advance(7000)
  old.send({ type: 'progress', id: initial.id, stage: '应用当前类目及商品筛选', message: 'fixture-private-response' })
  fixture.advance(12000)
  old.send({ type: 'progress', id: initial.id, stage: '等待本轮商品列表响应' })
  await afterBridgeEvent()
  await assert.rejects(fixture.client.commandManagedBrowser('open', {}, fixture.options), /暂未发送新命令/)
  fixture.fire(600000)
  assert.deepEqual(fixture.terminations, [['/pid', '1000', '/T', '/F']])
  assert.equal(old.writes.length, 1)
  await assert.rejects(fixture.run(), /等待超时的选品桥接退出/)
  old.exit()
  await afterBridgeEvent()
  assert.equal(fixture.children.length, 1)
  old.close()
  await afterBridgeEvent()
  assert.equal(fixture.children.length, 2)
  const [, updated] = fixture.children
  const [retried] = updated.writes
  assert.notEqual(retried.id, initial.id)
  assert.deepEqual({ ...retried, id: initial.id }, initial)
  assert.match(fixture.warnings[0], /最后阶段：等待本轮商品列表响应 581 秒.*此前阶段：.*应用当前类目及商品筛选 12 秒/)
  assert.doesNotMatch(fixture.warnings[0], /fixture-private-response/)
  assert.equal(fixture.progress.at(-1).stage, '重连只读采集')
  updated.send({ type: 'result', id: retried.id, ok: true, candidates: ['fixture'] })
  assert.deepEqual((await result).candidates, ['fixture'])
})

test('只读采集再次超时后报告阶段，停止重试', async () => {
  const fixture = readOnlySelectionFixture()
  const outcome = assert.rejects(fixture.run(), /最后阶段：等待桥接开始采集 600 秒.*旧桥接已退出/)
  await afterBridgeEvent()
  for (let index = 0; index < 2; index += 1) {
    fixture.fire(600000)
    fixture.children[index].exit()
    fixture.children[index].close()
    await afterBridgeEvent()
  }
  await outcome
  assert.equal(fixture.children.length, 2)
  assert.equal(fixture.terminations.length, 2)
})

test('无法确认旧桥接退出时拒绝复用或另建桥接', async () => {
  const fixture = readOnlySelectionFixture()
  const outcome = assert.rejects(fixture.run(), /尚未确认旧桥接退出/)
  await afterBridgeEvent()
  fixture.fire(600000)
  fixture.fire(10000)
  await outcome
  await assert.rejects(fixture.run(), /等待超时的选品桥接退出/)
  assert.equal(fixture.children.length, 1)
  assert.equal(fixture.children[0].writes.length, 1)
})

test('写操作超时且结果未知时，不允许只读采集接管桥接', async () => {
  const fixture = readOnlySelectionFixture()
  const outcome = assert.rejects(
    fixture.client.commandManagedBrowser('run-selection', { previewOnly: false, selectedIndexes: [0] }, fixture.options),
    /Chrome 操作超时（run-selection）/
  )
  await afterBridgeEvent()
  fixture.fire(600000)
  await outcome
  await assert.rejects(fixture.run(), /暂未发送新命令/)
  assert.equal(fixture.children.length, 1)
  assert.deepEqual(fixture.terminations, [])

  const [existing] = fixture.children
  const [write] = existing.writes
  existing.send({ type: 'result', id: write.id, ok: true })
  const readResult = fixture.run()
  await afterBridgeEvent()
  const read = existing.writes[1]
  assert.equal(read.previewOnly, true)
  existing.send({ type: 'result', id: read.id, ok: true })
  await readResult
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

test('选择账号收尾时下载正在占用 profile，返回明确保留且不发送关闭命令', async () => {
  const { client, options, commands, attempts } = browserCloseFixture({
    onCloseCommand: fixture => { fixture.listening = false }
  })
  const release = client.occupyDownloadForTest(options)
  assert.equal(await client.closeManagedAccountBrowser(options), 'download_active')
  assert.equal(await client.closeAutomationLaunchedBrowser(options), false)
  assert.deepEqual(attempts, [])
  assert.deepEqual(commands, [])
  release()
  assert.equal(await client.closeManagedAccountBrowser(options), true)
  assert.deepEqual(commands, [{ id: 1, method: 'Browser.close' }])
})

test('账号关窗 IPC 单独返回下载保留标志，不把没有退出的浏览器报为已关闭', async () => {
  const login = await readFile(new URL('../src/main/login.ts', import.meta.url), 'utf8')
  const start = login.indexOf("ipcMain.handle('browser:closeAccount'")
  const end = login.indexOf("ipcMain.handle('browser:recoverHistoricalCart'", start)
  assert.ok(start >= 0 && end > start)
  const compile = ts.transpileModule(login.slice(start, end), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  for (const [result, response] of [
    ['download_active', { ok: true, closed: false, preservedForDownload: true }],
    [true, { ok: true, closed: true }], [false, { ok: true, closed: false }]
  ]) {
    let handler
    new Function('ipcMain', 'closeManagedAccountBrowser', compile)(
      { handle: (_, fn) => { handler = fn } }, async options => {
        assert.equal(options.profileKey, 'account-2')
        return result
      })
    assert.deepEqual(await handler(null, { accountId: 2 }), response)
  }
})

test('选品账号实际收尾仅在关闭未确认时停止后续账号，下载占用保留原结果', async () => {
  const view = (await readFile(new URL('../src/renderer/src/components/SelectionSettingsView.vue', import.meta.url), 'utf8')).replace(/\r\n/g, '\n')
  const start = view.indexOf('if (!keepBrowserOpenForLogin) {', view.indexOf('const runAccount = async'))
  const end = view.indexOf('\n    }\n    let phaseAccounts', start)
  assert.ok(start >= 0 && end > start)
  const tail = ts.transpileModule(view.slice(start, end), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const closeAccount = new Function('fixture', `return (async () => {
    const { window, account, context, task, accountOutcome, appendAccountLog, persist, manualPausePending } = fixture;
    let browserCloseFailure = '', accountFailure = null;
    const keepBrowserOpenForLogin = false;
    ${tail}
  })()`)
  const utilsSource = await readFile(new URL('../src/renderer/src/utils/selection_batch.ts', import.meta.url), 'utf8')
  const utils = { exports: {} }
  new Function('exports', 'require', 'module', ts.transpileModule(utilsSource, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
  }).outputText)(utils.exports, () => ({ classifySelectionError: () => 'UNKNOWN' }), utils)
  for (const [reply, expected] of [
    [{ ok: true, closed: false, preservedForDownload: true }, true],
    [{ ok: true, closed: true }, true],
    [{ ok: true, closed: false }, false],
    [{ ok: false, closed: false, preservedForDownload: true }, false]
  ]) {
    const calls = [], logs = [], saved = []
    const accounts = [{ id: 1, name: '账号一', status: 'active' }, { id: 2, name: '账号二', status: 'active' }]
    await utils.exports.runSequentialSelectionBatch(accounts, async account => {
      calls.push(account.id)
      return closeAccount({ account, context: {}, task: { state: 'needs_retry', stage: 'video_pending' },
        accountOutcome: { status: '部分完成', continueBatch: true, message: '原缺额保留' },
        appendAccountLog: async entry => logs.push(entry), persist: async patch => saved.push(patch),
        manualPausePending: () => false,
        window: { api: { browser: { closeAccount: async () => account.id === 1 ? reply : { ok: true, closed: true } } } }
      })
    }, () => {}, null, true)
    assert.deepEqual(calls, expected ? [1, 2] : [1])
    assert.equal(saved.length, expected ? 0 : 1)
    if (reply.ok && reply.preservedForDownload) assert.equal(logs[0].code, 'INFO_ACCOUNT_BROWSER_DOWNLOAD_ACTIVE')
    if (!expected) assert.equal(logs[0].code, 'ACCOUNT_BROWSER_CLOSE_FAILED')
  }
})

test('登录重连必须确认旧窗口退出，下载占用时保持原预检结果', async () => {
  const view = (await readFile(new URL('../src/renderer/src/components/SelectionSettingsView.vue', import.meta.url), 'utf8')).replace(/\r\n/g, '\n')
  const start = view.indexOf('if (reconnectLoginCheckNeeded(blocked, switchFailure) && !manualPausePending()) {')
  const end = view.indexOf('\n          if (manualPausePending()) {', start)
  assert.ok(start >= 0 && end > start)
  const reconnect = new Function('fixture', `return (async () => {
    const { window, account, context, checkLoginTargets, appendAccountLog } = fixture;
    const blocked = {}, target = {}, batchId = 'isolated', loginPreflight = { value: null };
    const reconnectLoginCheckNeeded = () => true, manualPausePending = () => false;
    const loginTargetsPassed = () => true, recordLoginAttempt = () => async () => {};
    let waitingForLogin = true, switchFailure = { classification: 'ACCOUNT_SWITCH_DISCONNECT' };
    ${view.slice(start, end)}
    return { switchFailure, waitingForLogin };
  })()`)
  for (const [reply, shouldReconnect] of [
    [{ ok: true, closed: false, preservedForDownload: true }, false],
    [{ ok: true, closed: true }, true]
  ]) {
    let calls = 0
    const result = await reconnect({ account: { id: 1 }, context: {}, appendAccountLog: async () => {},
      window: { api: { browser: { closeAccount: async () => reply } } },
      checkLoginTargets: async () => { calls++; return [{}] } })
    assert.equal(calls, shouldReconnect ? 1 : 0)
    assert.equal(result.waitingForLogin, !shouldReconnect)
    assert.equal(Boolean(result.switchFailure), !shouldReconnect)
  }
  await assert.rejects(reconnect({ account: { id: 1 }, context: {}, appendAccountLog: async () => {},
    window: { api: { browser: { closeAccount: async () => ({ ok: true, closed: false }) } } },
    checkLoginTargets: () => assert.fail('旧浏览器退出未确认，不能重连') }), /未能确认旧浏览器关闭/)
})


test('选中商品的成功检查点及时发出展示回执，失败和未就绪事件不计数', () => {
  const start = source.indexOf('onSelectionCheckpoint: poolSelection ? (payload) => {')
  const end = source.indexOf('} : undefined', start)
  const body = source.slice(start + 'onSelectionCheckpoint: poolSelection ? (payload) => {'.length, end)
  const code = ts.transpileModule(body, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const events = []
  const results = new Map()
  const productId = '3437416736280974914'
  const callback = new Function('selectedProducts', 'started', 'attempted', 'results', 'renewTimeout', 'timeoutMs', 'onProgress',
    'let checkpointReady = false; return (payload) => {' + code + '}')(
      new Set([productId]), new Set(), new Set(), results, () => {}, 60000, (event) => events.push(event))
  callback({ phase: 'confirmed', productId, item: { productId, cartAdded: true } })
  assert.equal(events.length, 0)
  callback({ phase: 'ready' })
  callback({ phase: 'finished', productId, item: { productId, cartAdded: false } })
  assert.equal(events.length, 0)
  callback({ phase: 'confirmed', productId, item: { productId, cartAdded: true } })
  assert.equal(events.length, 1)
  assert.equal(events[0].stage, '加车回读已确认')
  assert.equal(events[0].productId, productId)
  callback({ phase: 'confirmed', productId: '3820927851633443249', item: { productId: '3820927851633443249', cartAdded: true } })
  assert.equal(events.length, 1)
  assert.equal(results.get(productId).cartAdded, true)
})


function deferredValue() {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

test('同账号登录预检等待采集网页完成，等待不启动60秒执行计时器', async () => {
  const f = readOnlySelectionFixture()
  const collecting = deferredValue()
  f.client.replaceVideoWorkerForTest((_options, work) => work())
  const material = f.client.withProductVideoBrowser(f.options, () => collecting.promise, () => {})
  await afterBridgeEvent()
  const login = f.client.commandManagedBrowser('check-account-logins', { accountId: 4 }, f.options)
  await afterBridgeEvent()
  assert.equal(f.children.length, 0)
  f.advance(120000)
  collecting.resolve('videos-discovered')
  assert.equal(await material, 'videos-discovered')
  await afterBridgeEvent()
  const child = f.children[0]
  assert.equal(child.writes[0].action, 'check-account-logins')
  child.send({ type: 'result', id: child.writes[0].id, ok: true })
  assert.equal((await login).ok, true)
  assert.equal(f.client.pageOperationsForTest(), 0)
})

test('登录预检执行中同账号采集排队，其他账号不被阻塞，失败释放锁', async () => {
  const f = readOnlySelectionFixture()
  f.client.replaceVideoWorkerForTest((_options, work) => work())
  const login = f.client.commandManagedBrowser('check-account-logins', { accountId: 4 }, f.options)
  await afterBridgeEvent()
  let entered = false
  const material = f.client.withProductVideoBrowser(f.options, async () => { entered = true; return 7 }, () => {})
  assert.equal(await f.client.withProductVideoBrowser({ profileKey: 'account-5' }, async () => 9, () => {}), 9)
  assert.equal(entered, false)
  const child = f.children[0]
  const rejected = assert.rejects(login, /fixture-login-failure/)
  child.send({ type: 'result', id: child.writes[0].id, ok: false, error: 'fixture-login-failure' })
  await rejected
  assert.equal(await material, 7)
  assert.equal(f.client.pageOperationsForTest(), 0)
})

test('登录检查报超时后迟到回执前不发送新预检，不丢失最后阶段', async () => {
  const f = readOnlySelectionFixture()
  const first = f.client.commandManagedBrowser('check-account-logins', { accountId: 4 }, f.options)
  await afterBridgeEvent()
  const child = f.children[0]
  child.send({ type: 'progress', id: child.writes[0].id, stage: '登录预检：创作者中心' })
  await afterBridgeEvent()
  const failed = assert.rejects(first, /Chrome 操作超时.*最后阶段：登录预检：创作者中心/)
  f.fire(60000)
  await failed
  const second = f.client.commandManagedBrowser('check-account-logins', { accountId: 4 }, f.options)
  await afterBridgeEvent()
  assert.equal(child.writes.length, 1)
  child.send({ type: 'result', id: child.writes[0].id, ok: true })
  await afterBridgeEvent()
  f.fire(100)
  await afterBridgeEvent()
  assert.equal(child.writes.length, 2)
  child.send({ type: 'result', id: child.writes[1].id, ok: true })
  assert.equal((await second).ok, true)
  assert.equal(f.client.pageOperationsForTest(), 0)
})

test('采集只保护网页阶段，文件下载可以继续而登录预检正常开始', async () => {
  const f = readOnlySelectionFixture()
  f.client.replaceVideoWorkerForTest((_options, work) => work())
  const fileDownload = deferredValue()
  const downloaded = f.client.withProductVideoBrowser(f.options, async () => 'links', () => {})
    .then(() => fileDownload.promise)
  await afterBridgeEvent()
  const login = f.client.commandManagedBrowser('check-account-logins', { accountId: 4 }, f.options)
  await afterBridgeEvent()
  const child = f.children[0]
  assert.equal(child.writes.length, 1)
  child.send({ type: 'result', id: child.writes[0].id, ok: true })
  assert.equal((await login).ok, true)
  fileDownload.resolve('file-saved')
  assert.equal(await downloaded, 'file-saved')
})

test('同账号采集抛错后仍允许下一次登录预检，不跨账号累计锁', async () => {
  const f = readOnlySelectionFixture()
  f.client.replaceVideoWorkerForTest((_options, work) => work())
  await assert.rejects(f.client.withProductVideoBrowser(f.options, async () => { throw new Error('fixture-collector') }, () => {}), /fixture-collector/)
  assert.equal(f.client.pageOperationsForTest(), 0)
  const login = f.client.commandManagedBrowser('check-account-logins', { accountId: 4 }, f.options)
  await afterBridgeEvent()
  const child = f.children[0]
  child.send({ type: 'result', id: child.writes[0].id, ok: true })
  await login
  assert.equal(f.client.pageOperationsForTest(), 0)
})

test('超时后原桥接退出也可释放后续采集，且不重放旧登录命令', async () => {
  const f = readOnlySelectionFixture()
  f.client.replaceVideoWorkerForTest((_options, work) => work())
  const login = f.client.commandManagedBrowser('check-account-logins', { accountId: 4 }, f.options)
  await afterBridgeEvent()
  const child = f.children[0]
  const failed = assert.rejects(login, /Chrome 操作超时/)
  f.fire(60000)
  await failed
  let entered = false
  const material = f.client.withProductVideoBrowser(f.options, async () => { entered = true; return 'links' }, () => {})
  await afterBridgeEvent()
  assert.equal(entered, false)
  child.exit()
  await afterBridgeEvent()
  f.fire(100)
  assert.equal(await material, 'links')
  assert.equal(child.writes.length, 1)
  assert.equal(f.client.pageOperationsForTest(), 0)
})

test('客户端退出后取消排队的预检，不重启浏览器或桥接', async () => {
  const f = readOnlySelectionFixture()
  const gate = deferredValue()
  f.client.replaceVideoWorkerForTest((_options, work) => work())
  const material = f.client.withProductVideoBrowser(f.options, () => gate.promise, () => {})
  await afterBridgeEvent()
  const login = f.client.commandManagedBrowser('check-account-logins', { accountId: 4 }, f.options)
  const cancelled = assert.rejects(login, /客户端正在退出/)
  f.client.disposeExternalBrowserBridges()
  gate.resolve('original-result')
  assert.equal(await material, 'original-result')
  await cancelled
  assert.equal(f.children.length, 0)
  assert.equal(f.client.pageOperationsForTest(), 0)
})

function windowBudgetFixture() {
  const ports = new Map(), launches = [], waits = [], slots = [], mod = {exports:{}}
  const req = name => name === 'fs' ? { existsSync:()=>true, mkdirSync(){}, readFileSync:()=>'', readdirSync:()=>[] } : localRequire(name)
  new Function('exports','require','module','ports','launches','waits','slots','setTimeout','console', compiled + `
    readActivePort = async path => ports.get(canonicalProfilePath(path)) ?? null;
    recycleIdleAutomationBrowsers = async () => { slots.push(windowBudgetSlots.size); };
    launchChromeWithinBudget = async path => {
      launches.push(path);
      if (path.includes('fail')) throw new Error('fixture-start-failed');
      const key = canonicalProfilePath(path), port = 50000 + launches.length;
      ports.set(key, port); windowBudgetSlots.set(key, {pid:port,launching:false}); return port;
    };
    module.exports.launch = launchChrome;
    module.exports.size = () => windowBudgetSlots.size;
    module.exports.closed = path => { const key=canonicalProfilePath(path); ports.delete(key); windowBudgetSlots.delete(key); };
    module.exports.stopWaiting = () => { accountPageOperationsDisposed=true; };
    module.exports.allowManual = path => manualWindowRequests.add(canonicalProfilePath(path));
  `)(mod.exports,req,mod,ports,launches,waits,slots,callback=>{waits.push(callback)}, {info(){},warn(){}})
  return {...mod.exports,launches,waits,slots,step:async()=>{waits.splice(0).forEach(fn=>fn()); await afterBridgeEvent()}}
}

test('自动窗口并发准入最多两个，同账号连接优先复用；满额不启动第三个',async()=>{
  const h=windowBudgetFixture()
  await Promise.all([h.launch('account-1'),h.launch('account-2')])
  assert.equal(h.size(),2);assert.equal(h.launches.length,2)
  await h.launch('account-1');assert.equal(h.launches.length,2)
  let resolved=false
  const pending=h.launch('account-3').then(()=>{resolved=true})
  await afterBridgeEvent()
  assert.equal(resolved,false);assert.equal(h.launches.length,2)
  assert.ok(h.slots.every(n=>n===2));assert.equal(h.waits.length,1)
  h.closed('account-1');await h.step();await pending
  assert.equal(h.size(),2);assert.equal(h.launches.length,3)
})

test('全是占用窗口时等待可随应用退出取消，不强关现有窗口',async()=>{
  const h=windowBudgetFixture();await h.launch('account-1');await h.launch('account-2')
  const pending=assert.rejects(h.launch('account-3'),/客户端正在退出/)
  await afterBridgeEvent();h.stopWaiting();await h.step();await pending
  assert.equal(h.launches.length,2);assert.equal(h.size(),2)
})

test('真正启动失败释放空预约，不永久堵住后续账号',async()=>{
  const h=windowBudgetFixture();await assert.rejects(h.launch('fail-account'),/fixture-start-failed/)
  assert.equal(h.size(),0);await h.launch('account-1');await h.launch('account-2');assert.equal(h.size(),2)
})

test('用户明确打开窗口不被后台准入阻塞，但该窗口计入后续自动额度',async()=>{
  const h=windowBudgetFixture();await h.launch('account-1');await h.launch('account-2')
  h.allowManual('account-manual');await h.launch('account-manual');assert.equal(h.size(),3)
  const pending=assert.rejects(h.launch('account-3'),/客户端正在退出/)
  await afterBridgeEvent();assert.equal(h.launches.length,3)
  h.stopWaiting();await h.step();await pending
})


test('窗口额度身份账本只在确认旧端口关闭后释放，超时和身份变化都保留额度',async()=>{
  const mod={exports:{}};let mode='timeout'
  const req=name=>name==='fs'?{existsSync:()=>true,readdirSync:()=>[]}:localRequire(name)
  new Function('exports','require','module','process','getMode',compiled+`
    probeBrowserCloseTarget = async () => {
      if (getMode() === 'closed') return null;
      if (getMode() === 'alive') return 50100;
      throw new Error('identity unknown or timeout');
    };
    module.exports.seed=()=>windowBudgetSlots.set('fixture-account',{target:{port:50100,browserPath:'/devtools/browser/fixture'},pid:123});
    module.exports.refresh=refreshWindowBudget;
    module.exports.size=()=>windowBudgetSlots.size;
  `)(mod.exports,req,mod,{env:{},platform:'win32',kill(){throw Object.assign(new Error('gone'),{code:'ESRCH'})}},()=>mode)
  mod.exports.seed()
  for(mode of ['timeout','changed','alive']){await mod.exports.refresh();assert.equal(mod.exports.size(),1,mode)}
  mode='closed';await mod.exports.refresh();assert.equal(mod.exports.size(),0)
})


test('启动前盘点旧账号和千川窗口，未知端口继续占额，明确关闭的旧记录不占额',async()=>{
  const mod={exports:{}}
  const req=name=>name==='fs'?{existsSync:()=>true,readdirSync:()=>['account-1','account-2','qianchuan-1','other'].map(name=>({name,isDirectory:()=>true}))}:localRequire(name)
  new Function('exports','require','module',compiled+`
    readBrowserCloseTarget = path => ({port:path.endsWith('account-2')?2:1,browserPath:'/devtools/browser/fixture'});
    probeBrowserCloseTarget = async (path,target) => {
      if(path.endsWith('account-2'))return null;
      if(path.endsWith('qianchuan-1'))throw new Error('temporary timeout');
      return target.port;
    };
    module.exports.refresh=refreshWindowBudget;
    module.exports.paths=()=>[...windowBudgetSlots.keys()];
  `)(mod.exports,req,mod)
  await mod.exports.refresh();const paths=mod.exports.paths()
  assert.equal(paths.length,2);assert.ok(paths.some(p=>p.endsWith('account-1')));assert.ok(paths.some(p=>p.endsWith('qianchuan-1')))
  assert.ok(!paths.some(p=>p.endsWith('account-2')))
})
