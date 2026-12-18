const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Module = require('node:module')
const ts = require('typescript')

const sourcePath = path.resolve(__dirname, '../src/main/baiying_batch.ts')
const compiled = ts.transpileModule(fs.readFileSync(sourcePath, 'utf8') + '\nexport { runCartVideoDownload as testCartDownload };', {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true }
}).outputText
const productId = '3827855045362319495'
const commodityId = '3827965688014831943'
const handlers = new Map()
let scenario
let discoveredAccountIds
let windowEvents
let diagnostics
let downloadModes

class ProductVideoBrowserExitError extends Error {
  constructor(message, reason = 'exit_unconfirmed') { super(message); this.reason = reason }
}

function reply(result) { return { promise: Promise.resolve({ ok: true, result }) } }

const stubs = {
  './assets': { startMaterialDownload() {}, updateMaterialDownload() {}, failActiveMaterialDownload() {}, reportMaterialDownloadFile() {}, recordMaterialScreening() {} },
  electron: { clipboard: { readText: () => '' }, ipcMain: { handle(name, handler) { handlers.set(name, handler) } } },
  './cart_download_slots': { withCartDownloadSlot: (work) => work() },
  './probe': { onProductCaptured() {} },
  './external_browser': {
    inspectManagedBrowserPages: async (options) => ({ inspectable: true, baiyingOpen: options.profileKey === `account-${scenario.openId}` }),
    withManagedCollectorBrowser: async (_options, work) => work(),
    ProductVideoBrowserExitError,
    withProductVideoBrowser: async ({ profileKey }, work, report, mode = 'id') => {
      downloadModes.push(mode)
      windowEvents.push(`start ${profileKey}`)
      if (scenario.ownershipFailure === profileKey) {
        report('preserved', 'startup_pending')
        throw new ProductVideoBrowserExitError('短时复查后仍未看到本次启动页，已保留并停止', 'startup_pending')
      }
      try { return await work() }
      finally {
        windowEvents.push(`closing ${profileKey}`)
        if (scenario.beforeExit) await scenario.beforeExit(profileKey)
        if (scenario.exitFailure === profileKey) {
          report('unconfirmed', 'exit_unconfirmed', '未确认原 Chrome 进程退出')
        } else {
          windowEvents.push(`exited ${profileKey}`)
          report('closed')
        }
      }
    },
    validateManagedProfilePath: (key) => `D:\\profiles\\${key}`,
    commandManagedBrowser: async () => ({ ok: true, baiying: { state: 'logged_in' } })
  },
  './app-dirs': {
    getClientPaths: () => ({ databasePath: 'D:\\client\\client.sqlite' }),
    getDownloadDir: () => 'D:\\client\\downloads'
  },
  './engine': {
    appendProductDownloadLog(context, record) { diagnostics.push({ ...context, ...record }) },
    async runEngineCommand(script, args) {
      assert.equal(script, 'baiying_cart_download_state.py')
      const command = args[2]
      if (command === 'start') return { ok: true, result: { started: true, job: { attemptCount: 1, commodityId, targetCount: 10 } } }
      if (command === 'finish') return { ok: true, result: { job: { status: 'exhausted', targetCount: 10 } } }
      throw new Error(`unexpected cart command: ${command}`)
    },
    runScript(script, options) {
      if (script === 'account_manager.py') {
        return reply({ accounts: [...scenario.activeIds.map((id) => ({ id, name: `账号 ${id}`, status: 'active' })), ...(scenario.source === '选品登记' ? [{id:6,name:'原账号',status:'disabled'}] : [])] })
      }
      if (script === 'selection_settings.py') return reply({ settings: { account: {} } })
      if (script === 'baiying_promotion_videos.py') {
        if (options.args.includes('--existing-videos')) return reply({ videoIds: [], files: [] })
        if (options.args.includes('--resolve-account')) {
          return reply({ found: true, accountId: 6, commodityId, accountSource: scenario.source })
        }
        if (options.args.includes('--find-open-product')) {
          const profile = options.args[options.args.indexOf('--profile-path') + 1]
          const id = Number(profile.match(/account-(\d+)$/)[1])
          return reply(scenario.openId === id ? { found: true, commodityId } : { found: false })
        }
        const accountId = Number(options.args[options.args.indexOf('--collector-account-id') + 1])
        discoveredAccountIds.push(accountId)
        const mode = scenario.attempts?.[accountId]
        if (mode === 'exception') return { promise: Promise.reject(new Error('查询失败')) }
        if (mode === 'login') return { promise: Promise.resolve({ ok: false, error: '百应登录态已失效' }) }
        return reply({ ok: true, productId, commodityId, videos: mode === 'empty' ? [] : [{ videoId: '7694555774554623272', url: 'https://example.test/video.mp4' }] })
      }
      if (script === 'baiying_cache.py') return reply({ saved: true })
      throw new Error(`unexpected script: ${script}`)
    }
  }
}

const loaded = new Module(sourcePath, module)
loaded.filename = sourcePath
loaded.paths = Module._nodeModulePaths(path.dirname(sourcePath))
const originalLoad = Module._load
Module._load = function (request, parent, isMain) {
  if (parent && parent.filename === sourcePath && Object.prototype.hasOwnProperty.call(stubs, request)) return stubs[request]
  return originalLoad.call(this, request, parent, isMain)
}
try { loaded._compile(compiled, sourcePath) }
finally { Module._load = originalLoad }
loaded.exports.registerBaiyingBatchIpc()

async function query(nextScenario) {
  scenario = nextScenario
  discoveredAccountIds = []
  windowEvents = []
  diagnostics = []
  downloadModes = []
  const result = await handlers.get('baiying:promotionVideos')(null, { productId })
  return { result, discoveredAccountIds, windowEvents, diagnostics }
}

async function checkProductVideoBrowserWrapper() {
  const source = fs.readFileSync(path.resolve(__dirname, '../src/main/external_browser.ts'), 'utf8')
  const uuid = '12345678-1234-1234-1234-123456789abc'
  const startupMarker = `about:blank#touguang-product-video-${uuid}`
  const launchStart = source.indexOf('async function launchChrome(')
  const launchEnd = source.indexOf('function parseBridgeLine(', launchStart)
  assert.ok(launchStart >= 0 && launchEnd > launchStart)
  const compiledLaunch = ts.transpileModule(source.slice(launchStart, launchEnd), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const loadLaunch = new Function('fixture', `
    const { readActivePort, spawn, waitForActivePort, automationLaunchedProfiles, automationLaunchTargets, readBrowserCloseTarget } = fixture;
    const canonicalProfilePath = value => value;
    const findChrome = () => 'chrome.exe';
    const MANAGED_START_PAGE = 'about:blank#touguang-managed-start';
    ${compiledLaunch}
    return launchChrome;
  `)
  let activePort = null
  const chromeArguments = []
  const automationLaunchedProfiles = new Set()
  const automationLaunchTargets = new Map()
  const launchTarget = { port: 4567, browserPath: '/devtools/browser/4567' }
  const launchChrome = loadLaunch({
    readActivePort: async () => activePort,
    spawn: (_, args) => { chromeArguments.push(args); return { pid: 72, on() {}, unref() {} } },
    waitForActivePort: async () => 4567, automationLaunchedProfiles, automationLaunchTargets,
    readBrowserCloseTarget: () => launchTarget
  })
  const productVideoLaunch = { marker: startupMarker }
  assert.equal(await launchChrome('account-2', productVideoLaunch), 4567)
  assert.equal(productVideoLaunch.pid, 72)
  assert.equal(chromeArguments[0].at(-1), startupMarker)
  assert.equal(automationLaunchedProfiles.size, 0)
  await launchChrome('account-3')
  assert.equal(chromeArguments[1].at(-1), 'about:blank#touguang-managed-start')
  assert.ok(automationLaunchedProfiles.has('account-3'))
  assert.deepEqual(automationLaunchTargets.get('account-3'), {
    target: launchTarget, pid: 72, marker: 'about:blank#touguang-managed-start'
  })
  activePort = 4567
  const unlaunched = { marker: startupMarker }
  assert.equal(await launchChrome('account-2', unlaunched), activePort)
  assert.equal(unlaunched.pid, undefined)
  assert.equal(chromeArguments.length, 2)

  const start = source.indexOf('export class ProductVideoBrowserExitError')
  const end = source.indexOf('export async function checkManagedWebLogin', start)
  assert.ok(start >= 0 && end > start)
  const closeStart = source.indexOf('async function closeManagedBrowserProfile(')
  const closeEnd = source.indexOf('async function recycleCollectorWindow(', closeStart)
  assert.ok(closeStart >= 0 && closeEnd > closeStart)
  const compiled = ts.transpileModule((source.slice(closeStart, closeEnd) + source.slice(start, end)).replace(/^export /gm, ''), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const load = new Function('fixture', `
    const { basename, join, getSession, readBrowserCloseTarget, probeBrowserCloseTarget, sendBridgeCommand,
      closingBrowserProfiles, bridgeSessions, creatingSessions, automationLaunchedProfiles, userOpenedProfiles,
      productVideoProfiles, resolveProfilePath, existsSync, retireSession, process, Date, setTimeout, randomUUID,
      automationLaunchTargets, getClientPaths, readActivePort, deferredProductVideoClose, closeBrowserWithRetry } = fixture;
    const canonicalProfilePath = value => value;
    ${compiled}
    return { withProductVideoBrowser, ProductVideoBrowserExitError, closeManagedAccountBrowser, closeAutomationLaunchedBrowser };
  `)

  function setup(mode = 'borrowed') {
    const key = 'D:\\profiles\\account-2'
    const socket = { port: 4567, browserPath: '/devtools/browser/4567' }
    const options = { profileKey: 'account-2' }
    const session = { port: socket.port, pending: new Map(), timedOutCommands: new Set() }
    const events = []
    const existingBrowser = !mode.startsWith('new')
    const knownMarker = 'about:blank#touguang-managed-start'
    const knownAutomation = ['borrowedAutomation', 'borrowedChanged', 'busyAutomation', 'databaseBusyAutomation',
      'databaseStillBusy', 'busyStillActive', 'busyChanged', 'busyExited', 'login', 'timeout', 'changed',
      'busyDuringLookup', 'refused'].includes(mode)
    let opened = existingBrowser, dead = false, exitProbes = 0, now = 0, swapped = false, inspections = 0
    const fixture = {
      basename: path.win32.basename, join: path.win32.join,
      closingBrowserProfiles: new Map(), bridgeSessions: new Map(opened ? [[key, session]] : []), creatingSessions: new Map(),
      automationLaunchedProfiles: new Set(),
      automationLaunchTargets: new Map(knownAutomation ? [[key, {
        target: mode === 'borrowedChanged' ? { ...socket, browserPath: '/devtools/browser/other' } : socket,
        pid: 72, marker: knownMarker
      }]] : []),
      getClientPaths: () => ({ databasePath: 'isolated.sqlite' }),
      readActivePort: async () => {
        assert.ok(fixture.productVideoProfiles.has(key), '借用探测开始前必须登记占用')
        return opened ? socket.port : null
      },
      userOpenedProfiles: new Map(['manual', 'newAfterManual', 'busyManual'].includes(mode) ? [[key, Symbol()]] : []),
      productVideoProfiles: new Set(), resolveProfilePath: () => key, existsSync: () => true,
      deferredProductVideoClose: new Set(),
      closeBrowserWithRetry: () => assert.fail('下载进行中不应调用主动关窗'),
      Date: { now: () => now }, setTimeout: (callback, ms) => { now += ms; callback() },
      randomUUID: () => uuid,
      getSession: async (_, borrowed, launch) => {
        assert.equal(borrowed, opened ? socket : undefined)
        assert.equal(launch?.marker, opened ? undefined : startupMarker)
        if (launch && mode !== 'newUntracked') launch.pid = 72
        events.push(opened ? 'borrow' : 'launch')
        opened = true
        fixture.bridgeSessions.set(key, session)
        return session
      },
      readBrowserCloseTarget: () => opened ? socket : null,
      probeBrowserCloseTarget: async (_, target) => {
        assert.equal(target, socket)
        if (swapped) throw new Error('会话已变化')
        return dead ? null : 'verified websocket'
      },
      sendBridgeCommand: async (_, action, data) => {
        if (action === 'inspect-product-video-browser') {
          assert.deepEqual(data, { accountId: 2, databasePath: 'isolated.sqlite',
            ...(existingBrowser ? knownAutomation ? { knownAutomationMarker: knownMarker, knownAutomationPid: 72 } : {}
              : { startupMarker, expectedPid: 72 }) })
          inspections++
          if (mode === 'newSessionChanged' && inspections === 1) swapped = true
          if (mode === 'newManualRace') fixture.userOpenedProfiles.set(key, Symbol())
          if ((mode === 'newPending' && inspections < 3) || mode === 'newNever' || mode === 'newSessionChanged') {
            return { reason: 'startup_pending' }
          }
          if ((mode === 'databaseBusyAutomation' && inspections === 1) || mode === 'databaseStillBusy') return { reason: 'busy' }
          return { unknown: { reason: 'unknown' }, preflight: { reason: 'login_preflight' },
            qianchuan: { reason: 'protected_platform' }, newUnknown: { reason: 'unknown' },
            newProtected: { reason: 'login_preflight' }, newPidMismatch: { reason: 'process_mismatch' },
            newWrongPidReceipt: { lease: 'lease', browserProcessId: 99 } }[mode] ?? { lease: 'lease', browserProcessId: 72 }
        }
        assert.equal(action, 'close-product-video-browser')
        assert.deepEqual(data, { lease: 'lease' })
        events.push('close')
        if (mode === 'refused') return { browserClosed: false, reason: 'unknown' }
        dead = mode !== 'timeout'
        return { browserClosed: true }
      },
      process: { kill(pid, signal) {
        assert.equal(pid, 72)
        assert.equal(signal, 0)
        if (++exitProbes < 2) { events.push('pid still alive'); return }
        events.push('pid gone')
        throw Object.assign(new Error('exited'), { code: 'ESRCH' })
      } },
      retireSession: () => events.push('retire')
    }
    if (mode.startsWith('busy') && mode !== 'busyDuringLookup') session.pending.set('selection', {})
    if (mode === 'selectionTimedOut') session.timedOutCommands.add('selection')
    const loaded = load(fixture)
    const run = (downloadMode = 'id', onQuery) => loaded.withProductVideoBrowser(options, async () => {
      events.push('query')
      assert.ok(fixture.productVideoProfiles.has(key), '所有查询均须登记原 profile 占用')
      await onQuery?.()
      if (['busyAutomation', 'busyManual', 'busyUnknown', 'busyChanged', 'busyExited'].includes(mode)) session.pending.clear()
      if (mode === 'busyChanged') swapped = true
      if (mode === 'busyExited') dead = true
      if (mode === 'login') throw new Error('登录态失效')
      if (mode === 'changed') swapped = true
      if (mode === 'busyDuringLookup') session.pending.set('selection', {})
      return 'videos'
    }, (state, reason) => events.push(reason ? `${state}:${reason}` : state), downloadMode)
    return { fixture, run, events, key, get inspections() { return inspections }, Error: loaded.ProductVideoBrowserExitError,
      close: () => loaded.closeManagedAccountBrowser(options),
      closeAutomation: () => loaded.closeAutomationLaunchedBrowser(options) }
  }

  const untracked = setup('borrowed')
  assert.equal(await untracked.run(), 'videos')
  assert.deepEqual(untracked.events, ['borrow', 'preserved:unknown', 'query'])
  assert.equal(untracked.fixture.productVideoProfiles.size, 0)
  for (const mode of ['new', 'newAfterManual', 'newPending', 'borrowedAutomation', 'login']) {
    const test = setup(mode)
    if (mode === 'login') await assert.rejects(test.run(), /登录态失效/)
    else assert.equal(await test.run(), 'videos')
    assert.deepEqual(test.events, [mode.startsWith('new') ? 'launch' : 'borrow', 'query', 'close',
      'pid still alive', 'pid gone', 'retire', 'closed'])
    assert.equal(test.inspections, mode === 'newPending' ? 3 : 1)
  }
  const manual = setup('manual')
  assert.equal(await manual.run(), 'videos')
  assert.deepEqual(manual.events, ['borrow', 'preserved:user_opened', 'query'])
  for (const [mode, expectedInspections] of [
    ['unknown', 1], ['newUnknown', 1], ['newNever', 4], ['newSessionChanged', 1],
    ['newPidMismatch', 1], ['newWrongPidReceipt', 1], ['newUntracked', 0], ['newManualRace', 1],
    ['newProtected', 1]
  ]) {
    const test = setup(mode)
    await assert.rejects(test.run(), test.Error)
    assert.equal(test.inspections, expectedInspections)
    assert.ok(!test.events.includes('query') && !test.events.includes('close'))
  }
  for (const mode of ['busy', 'selectionTimedOut', 'preflight', 'qianchuan']) {
    const test = setup(mode)
    await assert.rejects(test.run(), /已保留/)
    assert.ok(!test.events.includes('close') && !test.events.includes('query'))
  }
  for (const mode of ['timeout', 'changed', 'busyDuringLookup', 'refused']) {
    const test = setup(mode)
    assert.equal(await test.run(), 'videos')
    assert.ok(test.events.includes('unconfirmed:exit_unconfirmed'))
    assert.equal(test.events.includes('close'), ['timeout', 'refused'].includes(mode))
    assert.ok(!test.events.includes('retire'))
    assert.equal(test.fixture.closingBrowserProfiles.size, 0)
  }
  for (const [mode, reason] of [['manual', 'user_opened'], ['busy', 'busy'], ['selectionTimedOut', 'busy'],
    ['unknown', 'unknown'], ['preflight', 'login_preflight'], ['qianchuan', 'protected_platform']]) {
    const test = setup(mode)
    assert.equal(await test.run('cart'), 'videos')
    assert.ok(test.events.includes(`preserved:${reason}`))
    assert.ok(!test.events.includes('close'))
  }
  for (const mode of ['new', 'borrowedAutomation', 'timeout', 'refused']) {
    const test = setup(mode)
    assert.equal(await test.run('cart'), 'videos')
    assert.ok(test.events.includes('close'))
    assert.ok(test.events.includes(['timeout', 'refused'].includes(mode) ? 'unconfirmed:exit_unconfirmed' : 'closed'))
  }
  const changed = setup('borrowedChanged')
  await assert.rejects(changed.run(), /调试身份已变化/)
  assert.ok(!changed.events.includes('close'))
  const changedCart = setup('borrowedChanged')
  assert.equal(await changedCart.run('cart'), 'videos')
  assert.deepEqual(changedCart.events, ['preserved:process_mismatch', 'query'])

  for (const [mode, downloadMode, shouldClose] of [
    ['new', 'id', true], ['borrowedAutomation', 'cart', true], ['busyAutomation', 'cart', true],
    ['databaseBusyAutomation', 'cart', true], ['busyManual', 'cart', false], ['busyUnknown', 'cart', false],
    ['databaseStillBusy', 'cart', false], ['busyStillActive', 'cart', false], ['busyChanged', 'cart', false],
    ['busyExited', 'cart', false]
  ]) {
    const test = setup(mode)
    assert.equal(await test.run(downloadMode, async () => {
      assert.equal(await test.close(), 'download_active')
      assert.equal(await test.closeAutomation(), false)
      assert.ok(!test.events.includes('close'))
      assert.ok(test.fixture.deferredProductVideoClose.has(test.key))
    }), 'videos')
    assert.equal(test.events.includes('close'), shouldClose, mode)
    assert.equal(test.events.filter(event => event === 'query').length, 1)
    assert.equal(test.fixture.productVideoProfiles.size, 0)
    assert.equal(test.fixture.deferredProductVideoClose.size, 0)
    assert.equal(test.events.filter(event => event === 'launch').length, mode === 'new' ? 1 : 0)
  }
  const failed = setup('borrowedAutomation')
  await assert.rejects(failed.run('cart', async () => {
    assert.equal(await failed.close(), 'download_active')
    throw new Error('原查询失败')
  }), /原查询失败/)
  assert.ok(failed.events.includes('closed'))
  assert.equal(failed.fixture.productVideoProfiles.size, 0)
}

async function main() {
  const fallback = await query({ source: '百应浏览缓存', activeIds: [1] })
  assert.equal(fallback.result.ok, true)
  assert.equal(fallback.result.accountId, 1)
  assert.match(fallback.result.accountSource, /实际采集账号/)
  assert.deepEqual(fallback.discoveredAccountIds, [1])

  const selected = await query({ source: '选品登记', activeIds: [1] })
  assert.equal(selected.result.ok, true)
  assert.equal(selected.result.accountId, 6)
  assert.deepEqual(selected.discoveredAccountIds, [1])

  const opened = await query({ source: '百应浏览缓存', activeIds: [1, 2], openId: 2 })
  assert.equal(opened.result.ok, true)
  assert.equal(opened.result.accountId, 2)
  assert.deepEqual(opened.discoveredAccountIds, [2])

  const ambiguous = await query({ source: '百应浏览缓存', activeIds: [1, 2] })
  assert.equal(ambiguous.result.ok, true)
  assert.ok([1,2].includes(ambiguous.result.accountId))
  assert.equal(ambiguous.discoveredAccountIds.length, 1)
  for (const first of ['empty', 'exception', 'login']) {
    const outcome = await query({ source: '百应浏览缓存', activeIds: [1, 2], openId: 1, attempts: { 1: first } })
    assert.equal(outcome.result.ok, true)
    assert.deepEqual(outcome.discoveredAccountIds, [1, 2])
    assert.deepEqual(outcome.windowEvents, ['start account-1', 'closing account-1', 'exited account-1',
      'start account-2', 'closing account-2', 'exited account-2'])
  }
  let closeStarted, allowExit
  const closing = new Promise(resolve => { closeStarted = resolve })
  const exit = new Promise(resolve => { allowExit = resolve })
  const delayed = query({ source: '百应浏览缓存', activeIds: [1, 2], openId: 1, attempts: { 1: 'empty' },
    beforeExit: (key) => { if (key === 'account-1') { closeStarted(); return exit } } })
  await closing
  assert.deepEqual(discoveredAccountIds, [1])
  allowExit()
  assert.deepEqual((await delayed).discoveredAccountIds, [1, 2])
  const unconfirmed = await query({ source: '百应浏览缓存', activeIds: [1, 2], openId: 1, attempts: { 1: 'empty' }, exitFailure: 'account-1' })
  assert.equal(unconfirmed.result.ok, true)
  assert.deepEqual(unconfirmed.discoveredAccountIds, [1, 2])
  assert.ok(unconfirmed.diagnostics.some(log => log.stage === 'account_window_cleanup' && log.result === 'unconfirmed'
    && log.reason === 'exit_unconfirmed' && log.accountId === 1))
  const unknown = await query({ source: '百应浏览缓存', activeIds: [1, 2], openId: 1, ownershipFailure: 'account-1' })
  assert.equal(unknown.result.ok, false)
  assert.deepEqual(unknown.discoveredAccountIds, [])
  assert.deepEqual(unknown.windowEvents, ['start account-1'])
  assert.ok(unknown.diagnostics.some(log => log.stage === 'account_window_cleanup' && log.result === 'unconfirmed'
    && log.reason === 'startup_pending' && log.accountId === 1))
  scenario = { source: '百应浏览缓存', activeIds: [1, 2], openId: 1, attempts: { 1: 'empty', 2: 'empty' }, exitFailure: 'account-1' }
  discoveredAccountIds = []
  windowEvents = []
  downloadModes = []
  await loaded.exports.testCartDownload(1, productId, commodityId, 10, { completedCount: 0, targetCount: 10 })
  assert.deepEqual(discoveredAccountIds, [1, 2])
  assert.deepEqual(downloadModes, ['cart', 'cart'])
  assert.deepEqual(windowEvents, ['start account-1', 'closing account-1', 'start account-2', 'closing account-2', 'exited account-2'])
  await checkProductVideoBrowserWrapper()
  process.stdout.write('Baiying promotion owner fallback: PASS\n')
}

main().catch((error) => {
  process.stderr.write(`${error.stack || error}\n`)
  process.exitCode = 1
})
