import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { delimiter, join, relative, resolve, sep } from 'node:path'
import { test } from 'node:test'
import yaml from 'js-yaml'
import ts from 'typescript'

const require = createRequire(import.meta.url)
const { validateConfiguration } = require('app-builder-lib/out/util/config/config')
const { DebugLogger } = require('builder-util')
const config = yaml.load(await readFile(new URL('../electron-builder.yml', import.meta.url), 'utf8'))
const pkg = JSON.parse(await readFile(new URL('../package.json', import.meta.url), 'utf8'))
const mainSource = await readFile(new URL('../src/main/index.ts', import.meta.url), 'utf8')
const dirsSource = await readFile(new URL('../src/main/app-dirs.ts', import.meta.url), 'utf8')
const engineSource = await readFile(new URL('../src/main/engine.ts', import.meta.url), 'utf8')
const namespace = 'touguang-client-customer-test-20261218-data-v1'
const appId = 'com.touguang.client.customer.trial20261218'

function compile(source) {
  return ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
  }).outputText
}

function isolatedPaths(manifest = { ...pkg, ...config.extraMetadata }, { packaged = true, ownData = false, env = {} } = {}) {
  const roaming = resolve('D:/isolated-package-test/roaming')
  const appPath = resolve('D:/isolated-package-test/resources/app.asar')
  const state = { appData: roaming, userData: join(roaming, 'touguang-client'), sessionData: join(roaming, 'old-session') }
  const files = new Map()
  for (const root of [resolve('D:/software/投广客户端'),
    join(roaming, 'touguang-client-client-data-v1', 'client-data'),
    join(roaming, 'touguang-client-customer-data-v1', 'client-data')]) {
    files.set(join(root, 'data', 'ad_client.db'), 'old-database')
    files.set(join(root, 'browser-profiles', 'account-1', 'marker'), 'old-profile')
    files.set(join(root, 'downloads', 'old.mp4'), 'old-video')
  }
  const ownDatabase = join(roaming, namespace, 'client-data', 'data', 'ad_client.db')
  if (ownData) files.set(ownDatabase, 'own-database')
  const originalFiles = [...files]
  const reads = []
  const created = []
  const fs = {
    existsSync: (path) => files.has(path),
    mkdirSync: (path) => created.push(path),
    readFileSync: (path) => {
      reads.push(path)
      if (path === join(appPath, 'package.json')) return JSON.stringify(manifest)
      if (files.has(path)) return files.get(path)
      throw new Error('未提供的隔离文件')
    }
  }
  const app = {
    isPackaged: packaged, getName: () => pkg.name, getAppPath: () => appPath,
    getPath: (key) => state[key], setPath: (key, value) => { state[key] = value }
  }
  const dirs = { exports: {} }
  new Function('require', 'module', 'exports', 'process', compile(dirsSource))((name) => {
    if (name === 'electron') return { app }
    if (name === 'fs') return fs
    if (name === 'path') return require('node:path')
    throw new Error(`禁止加载隔离目录外的依赖：${name}`)
  }, dirs, dirs.exports, { env })
  const ast = ts.createSourceFile('index.ts', mainSource, ts.ScriptTarget.Latest, true)
  const start = ast.statements.findIndex((node) => ts.isVariableStatement(node) &&
    node.declarationList.declarations.some((item) => item.name.getText(ast) === 'isolatedTestRoot'))
  assert.ok(start >= 0 && ts.isIfStatement(ast.statements[start + 1]))
  const pathSetup = ast.statements.slice(start, start + 2).map((node) => node.getText(ast)).join('\n')
  new Function('app', 'join', 'readFileSync', 'getIsolatedTestRoot', compile(pathSetup))(
    app, join, fs.readFileSync, dirs.exports.getIsolatedTestRoot
  )
  return { paths: dirs.exports.getClientPaths(), state, reads, created, files: [...files], originalFiles, ownDatabase }
}

test('仓库默认配置是当前独立版，保持应用标识和自身数据目录稳定', async () => {
  assert.equal(config.appId, appId)
  assert.equal(config.productName, '投广管理客户端-甲方测试版-20261218')
  assert.equal(config.extraMetadata?.name, 'touguang-client-customer')
  assert.equal(config.extraMetadata?.touguangDataNamespace, namespace)
  assert.equal(config.win.executableName, 'touguang-client-customer')
  assert.equal(config.nsis.shortcutName, config.productName)
  await validateConfiguration(config, new DebugLogger(false))
})

test('默认打包先校验独立配置，显式使用仓库配置，不依赖D盘临时改写', () => {
  assert.match(pkg.scripts.pack, /^npm run verify:customer-config &&/)
  assert.match(pkg.scripts.pack, /electron-builder --config electron-builder\.yml --win/)
  assert.equal(pkg.scripts['verify:customer-config'], 'node --test scripts/customer_package.test.mjs')
})

test('安装器不执行旧版迁入脚本，也不在安装后自动运行或卸载时删除用户数据', () => {
  assert.equal(config.nsis.include, undefined)
  assert.equal(config.nsis.runAfterFinish, false)
  assert.equal(config.nsis.deleteAppDataOnUninstall, false)
  assert.doesNotMatch(mainSource, /pending-legacy-upgrade\.json|migrateInstalledData\(/)
})

test('即使旧数据库、浏览器资料和视频都存在，新独立版仍指向自己的空目录', () => {
  const result = isolatedPaths()
  const root = join(result.state.appData, namespace)
  assert.equal(result.state.userData, root)
  assert.equal(result.state.sessionData, join(root, 'session-data'))
  assert.equal(result.paths.databasePath, join(root, 'client-data', 'data', 'ad_client.db'))
  assert.equal(result.paths.downloadsDir, join(root, 'client-data', 'downloads'))
  assert.equal(result.paths.browserProfilesDir, join(root, 'client-data', 'browser-profiles'))
  assert.equal(result.paths.databaseExists, false)
  assert.deepEqual(result.files, result.originalFiles)
  assert.ok(result.reads.every((path) => path.endsWith(join('app.asar', 'package.json'))))
  assert.ok(result.created.every((path) => path.startsWith(root)))
})

test('同一独立版更新版本号仍读取自身数据库，保留原数据且不混入旧版', () => {
  const manifest = { ...pkg, ...config.extraMetadata, version: '0.0.17' }
  const result = isolatedPaths(manifest, { ownData: true })
  assert.equal(result.paths.databasePath, result.ownDatabase)
  assert.equal(result.paths.databaseExists, true)
  assert.deepEqual(result.files, result.originalFiles)
})

test('打包元数据缺失或目录无效时拒绝启动，不回退到旧目录', () => {
  for (const value of [undefined, null, 7, '../old', 'D:/software/投广客户端',
    'touguang-client-client-data-v1', 'touguang-client-customer-data-v1']) {
    assert.throws(() => isolatedPaths({ ...pkg, ...config.extraMetadata, touguangDataNamespace: value }), /数据目录|命名空间/)
  }
})

test('开发态仍使用原开发数据，显式测试模式仍使用原隔离根目录', () => {
  const development = isolatedPaths({}, { packaged: false })
  assert.equal(development.paths.databasePath, join('D:\\software\\投广客户端', 'data', 'ad_client.db'))
  assert.deepEqual(development.reads, [])
  const root = resolve('D:/software/codex/customer-package-test')
  const isolated = isolatedPaths({}, { packaged: false, env: { TOUGUANG_CLIENT_TEST_ROOT: root } })
  assert.equal(isolated.state.userData, join(root, 'user-data'))
  assert.equal(isolated.paths.databasePath, join(root, 'client-data', 'data', 'ad_client.db'))
  assert.deepEqual(isolated.reads, [])
})

test('打包文件清单仅包含编译文件和引擎运行资源，不包含本机业务数据', () => {
  assert.deepEqual(config.files, ['out/**/*', 'package.json'])
  const engine = config.extraResources.find((item) => item.from === '../engine')
  assert.ok(engine)
  assert.ok(engine.filter.includes('*.py') && !engine.filter.includes('**/*'))
  assert.deepEqual(config.extraResources.map((item) => item.to), ['engine', 'engine/.venv', 'engine/runtime', 'engine/bin'])
  assert.ok(config.extraResources.every((item) => !/browser-profiles|downloads|client-data|ad_client\.db/.test(item.from)))
})

test('父进程遗留的数据环境变量不会把打包引擎导向旧版数据库或下载目录', () => {
  const paths = isolatedPaths().paths
  const ast = ts.createSourceFile('engine.ts', engineSource, ts.ScriptTarget.Latest, true)
  const declaration = ast.statements.find((node) => ts.isFunctionDeclaration(node) && node.name?.text === 'getPythonSpawnEnvironment')
  let args
  function visit(node) {
    if (ts.isCallExpression(node) && node.expression.getText(ast) === 'getPythonSpawnEnvironment' &&
        node.arguments[0]?.getText(ast).includes('TOUGUANG_DATA_DIR')) args = node.arguments[0].getText(ast)
    ts.forEachChild(node, visit)
  }
  visit(ast)
  assert.ok(declaration && args)
  const exports = {}
  new Function('process', 'getBundledPythonRuntimeDir', 'getClientPaths', 'exports', 'join', 'delimiter',
    compile(`${declaration.getText(ast)}\nexports.env = getPythonSpawnEnvironment(${args});`))(
    { env: { TOUGUANG_DATA_DIR: 'D:/old/data', TOUGUANG_DOWNLOADS_DIR: 'D:/old/downloads' } },
    () => undefined, () => paths, exports, join, delimiter
  )
  assert.equal(exports.env.TOUGUANG_DATA_DIR, paths.dataDir)
  assert.equal(exports.env.TOUGUANG_DOWNLOADS_DIR, paths.downloadsDir)
})

test('界面遗留的旧默认路径仍映射到本次独立版目录', () => {
  const paths = isolatedPaths().paths
  const ast = ts.createSourceFile('engine.ts', engineSource, ts.ScriptTarget.Latest, true)
  const declaration = ast.statements.find((node) => ts.isFunctionDeclaration(node) && node.name?.text === 'resolveClientArgs')
  assert.ok(declaration)
  const exports = {}
  new Function('getClientPaths', 'resolve', 'relative', 'sep', 'join', 'exports',
    compile(`${declaration.getText(ast)}\nexports.map = resolveClientArgs;`))(
    () => paths, resolve, relative, sep, join, exports
  )
  assert.deepEqual(exports.map([
    'D:\\software\\投广客户端\\data\\ad_client.db',
    'D:\\software\\投广客户端\\downloads',
    'D:\\software\\投广客户端\\downloads\\sample.mp4'
  ]), [paths.databasePath, paths.downloadsDir, join(paths.downloadsDir, 'sample.mp4')])
})
