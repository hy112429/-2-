import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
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
