import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'
import { parse, compileScript } from '@vue/compiler-sfc'
import { createSSRApp } from 'vue'
import { renderToString } from '@vue/server-renderer'

const mainSource = await readFile(new URL('../src/main/index.ts', import.meta.url), 'utf8')
const preloadSource = await readFile(new URL('../src/preload/index.ts', import.meta.url), 'utf8')
const appSource = await readFile(new URL('../src/renderer/src/App.vue', import.meta.url), 'utf8')
const statusSource = await readFile(new URL('../src/renderer/src/components/StatusBar.vue', import.meta.url), 'utf8')
const mainAst = ts.createSourceFile('index.ts', mainSource, ts.ScriptTarget.Latest, true)
const schedulers = [
  'startAutoPublisher', 'startQianchuanUploadScheduler', 'startQianchuanPlanScheduler',
  'startCartVideoDownloadScheduler', 'startPostPublishReconcileScheduler', 'startSelectionScheduleScheduler'
]

function transpile(source) {
  return ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true }
  }).outputText
}

function mainHarness(outcomes = [], { isolated = false, failScheduler } = {}) {
  const names = new Set(['clientInitialized', 'clientInitialization', 'pendingStartupSchedulers'])
  const declarations = mainAst.statements.filter((node) =>
    ts.isFunctionDeclaration(node) && ['ensureDatabaseSchema', 'initializeClient'].includes(node.name?.text) ||
    ts.isVariableStatement(node) && node.declarationList.declarations.some((item) => names.has(item.name.getText(mainAst)))
  )
  assert.ok(declarations.some((node) => ts.isFunctionDeclaration(node) && node.name?.text === 'initializeClient'),
    '必须使用同一主进程启动入口')
  let registration
  function visit(node) {
    if (ts.isCallExpression(node) && node.expression.getText(mainAst) === 'ipcMain.handle' &&
        node.arguments[0]?.text === 'app:initialize') registration = node.getText(mainAst)
    ts.forEachChild(node, visit)
  }
  visit(mainAst)
  assert.ok(registration, '启动入口必须通过预加载接口可达')
  const calls = []
  const starts = []
  const handlers = new Map()
  let databaseReady = false
  let failedScheduler = false
  const paths = { databasePath: 'D:/isolated/ad_client.db', downloadsDir: 'D:/isolated/downloads' }
  const dependencies = {
    isolatedTestRoot: isolated ? 'D:/isolated' : undefined,
    getClientPaths: () => paths,
    runEngineCommand: async (script, args) => {
      calls.push({ script, args })
      const response = outcomes.length ? outcomes.shift() : { ok: true }
      if (response instanceof Error) throw response
      const outcome = await response
      databaseReady = outcome.ok
      return outcome
    },
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    ...Object.fromEntries(schedulers.map((name) => [name, () => {
      assert.equal(databaseReady, true, '数据库未确认前不能启动调度器')
      if (name === failScheduler && !failedScheduler) {
        failedScheduler = true
        throw new Error('测试调度器启动失败')
      }
      starts.push(name)
    }]))
  }
  const source = declarations.map((node) => node.getText(mainAst)).join('\n') +
    `\n${registration};\nexports.initializeClient = initializeClient;`
  const exports = {}
  new Function(...Object.keys(dependencies), 'exports', transpile(source))(...Object.values(dependencies), exports)
  return { ...exports, calls, starts, handlers, paths }
}

function appPathsBridge(main) {
  const ast = ts.createSourceFile('preload.ts', preloadSource, ts.ScriptTarget.Latest, true)
  const declaration = ast.statements.find((node) => ts.isVariableStatement(node) &&
    node.declarationList.declarations.some((item) => item.name.getText(ast) === 'appPaths'))
  assert.ok(declaration)
  const exports = {}
  const ipcRenderer = { invoke: async (channel) => {
    if (channel === 'app:getPaths') return main.paths
    const handler = main.handlers.get(channel)
    assert.ok(handler, `未知启动IPC：${channel}`)
    return handler()
  } }
  new Function('ipcRenderer', 'exports', transpile(declaration.getText(ast) + '\nexports.bridge = appPaths;'))(
    ipcRenderer, exports
  )
  return exports.bridge
}

function appHarness(main) {
  const { descriptor } = parse(appSource, { filename: 'App.vue' })
  const compiled = transpile(compileScript(descriptor, { id: 'startup-app' }).content)
  const mounted = []
  const engineCommands = []
  const listeners = new Set()
  const timers = new Map()
  const window = {
    addEventListener() {}, removeEventListener() {},
    setTimeout: (callback, delay) => { const id = timers.size + 1; timers.set(id, { callback, delay }); return id },
    clearTimeout: (id) => timers.delete(id),
    api: {
      appPaths: appPathsBridge(main),
      dir: { getDownloadDir: async () => main.paths.downloadsDir, onDownloadDirChanged: () => () => {} },
      publish: { onProgress: () => () => {} },
      engine: {
        onEvent: (callback) => { listeners.add(callback); return () => listeners.delete(callback) },
        run: async (command) => {
          engineCommands.push(command)
          queueMicrotask(() => listeners.forEach((callback) => callback({
            taskId: 'assets', type: 'result', data: { rows: [{ n: 3 }] }
          })))
          return { taskId: 'assets' }
        }
      }
    }
  }
  const module = { exports: {} }
  const require = (name) => {
    if (name === 'vue') return {
      defineComponent: (value) => value, ref: (value) => ({ value }),
      onMounted: (callback) => mounted.push(callback), onBeforeUnmount() {}
    }
    if (name.endsWith('.vue')) return {}
    if (name === './utils/notifications') return { notifyGlobal() {} }
    if (name === './utils/app_refresh') return { refreshMountedViews: async () => {} }
    throw new Error(`启动隔离测试禁止加载：${name}`)
  }
  new Function('require', 'module', 'exports', 'window', compiled)(require, module, module.exports, window)
  const state = module.exports.default.setup({}, { expose() {} })
  return { state, engineCommands, timers, mount: async () => { for (const callback of mounted) await callback() } }
}

async function statusHtml(state) {
  const vue = await import('vue')
  const { descriptor } = parse(statusSource, { filename: 'StatusBar.vue' })
  const compiled = transpile(compileScript(descriptor, { id: 'startup-status', inlineTemplate: true }).content)
  const module = { exports: {} }
  new Function('require', 'module', 'exports', compiled)((name) => {
    assert.equal(name, 'vue')
    return vue
  }, module, module.exports)
  return renderToString(createSSRApp(module.exports.default, {
    assetCount: 3, recordCount: 0, downloadDir: 'D:/isolated/downloads',
    startupReady: state.startupReady.value, startupError: state.startupError.value
  }))
}

test('首次数据库初始化失败后，界面重试能启动全部原调度器再显示就绪', async () => {
  const main = mainHarness([{ ok: false, error: '数据库暂时占用' }, { ok: true }])
  await assert.rejects(main.initializeClient(), /暂时占用/)
  assert.deepEqual(main.starts, [])
  const app = appHarness(main)
  await app.mount()
  assert.equal(app.state.startupReady.value, true)
  assert.equal(main.calls.length, 2)
  assert.deepEqual(main.starts, schedulers)
  assert.ok(app.engineCommands.every((command) => !command.args.includes('init')), '界面不能另行初始化数据库')
  assert.match(await statusHtml(app.state), /本机就绪/)
})

test('持续初始化失败时界面和状态栏均报错，不启动业务调度器', async () => {
  const main = mainHarness([{ ok: false, error: '数据库不可用' }, { ok: false, error: '数据库不可用' }])
  await assert.rejects(main.initializeClient())
  const app = appHarness(main)
  await app.mount()
  assert.equal(app.state.startupReady.value, false)
  assert.match(app.state.startupError.value, /数据库不可用/)
  assert.deepEqual(main.starts, [])
  const html = await statusHtml(app.state)
  assert.match(html, /启动失败/)
  assert.doesNotMatch(html, /本机就绪/)
})

test('并发启动共享初始化，重复调用不重复初始化或启动调度器', async () => {
  let finish
  const waiting = new Promise((resolve) => { finish = resolve })
  const main = mainHarness([waiting])
  const first = main.initializeClient()
  const second = main.initializeClient()
  assert.equal(main.calls.length, 1)
  assert.deepEqual(main.starts, [])
  finish({ ok: true })
  await Promise.all([first, second])
  await main.initializeClient()
  assert.equal(main.calls.length, 1)
  assert.deepEqual(main.starts, schedulers)
})

test('引擎抛出异常后可以重试，失败的初始化不会永久占住入口', async () => {
  const main = mainHarness([new Error('引擎暂时不可用'), { ok: true }])
  await assert.rejects(main.initializeClient(), /引擎暂时不可用/)
  await main.initializeClient()
  assert.equal(main.calls.length, 2)
  assert.deepEqual(main.starts, schedulers)
})

test('部分调度器启动失败后重试不重复启动已经成功的调度器', async () => {
  const main = mainHarness([], { failScheduler: schedulers[2] })
  await assert.rejects(main.initializeClient(), /调度器启动失败/)
  await main.initializeClient()
  assert.deepEqual(main.starts, schedulers)
})

test('重复加载界面复用主进程就绪结果，不重复运行数据库迁移', async () => {
  const main = mainHarness()
  await main.initializeClient()
  for (let index = 0; index < 2; index += 1) {
    const app = appHarness(main)
    await app.mount()
    assert.equal(app.state.startupReady.value, true)
  }
  assert.equal(main.calls.length, 1)
  assert.deepEqual(main.starts, schedulers)
})

test('显式隔离模式仍初始化测试数据库，但不启动任何业务调度器', async () => {
  const main = mainHarness([], { isolated: true })
  const app = appHarness(main)
  await app.mount()
  assert.equal(app.state.startupReady.value, true)
  assert.equal(main.calls.length, 1)
  assert.deepEqual(main.starts, [])
})

test('数据库初始化等待期间状态栏显示正在启动，不提前显示就绪', async () => {
  const html = await statusHtml({ startupReady: { value: false }, startupError: { value: '' } })
  assert.match(html, /正在启动/)
  assert.doesNotMatch(html, /本机就绪/)
})

test('初始化较慢时只提示继续等待，不重复启动或提前判定失败', async () => {
  let finish
  const main = mainHarness([new Promise((resolve) => { finish = resolve })])
  const app = appHarness(main)
  const mounted = app.mount()
  await new Promise(setImmediate)
  const timer = [...app.timers.values()].find((item) => item.delay === 30_000)
  assert.ok(timer)
  timer.callback()
  assert.equal(app.state.startupSlow.value, true)
  assert.equal(app.state.startupReady.value, false)
  assert.equal(app.state.startupError.value, '')
  assert.deepEqual(main.starts, [])
  finish({ ok: true })
  await mounted
  assert.equal(app.state.startupReady.value, true)
  assert.equal(main.calls.length, 1)
  assert.deepEqual(main.starts, schedulers)
  assert.ok(![...app.timers.values()].some((item) => item.delay === 30_000))
})

test('主进程正常启动和IPC重试复用同一个入口，界面接线传递真实状态', () => {
  const bootstrap = mainSource.slice(mainSource.indexOf('app.whenReady()'))
  assert.match(bootstrap, /await initializeClient\(\)/)
  assert.doesNotMatch(bootstrap, /await ensureDatabaseSchema\(\)/)
  assert.match(appSource, /:startup-ready="startupReady"/)
  assert.match(appSource, /:startup-error="startupError"/)
})
