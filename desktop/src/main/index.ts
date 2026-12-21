import { app, shell, BrowserWindow, dialog, ipcMain, protocol, screen } from 'electron'
import { execFile } from 'node:child_process'
import { existsSync, readFileSync, statSync } from 'node:fs'
import { join } from 'path'
import { promisify } from 'node:util'
import { electronApp, optimizer, is } from '@electron-toolkit/utils'
import { registerLoginIpc, disposeLogin } from './login'
import { getEngineDir, getPythonPath, getPythonSpawnEnvironment, registerEngineIpc, disposeEngine, runEngineCommand } from './engine'
import { getClientPaths, getDownloadDir, getIsolatedTestRoot, registerAppDirsIpc } from './app-dirs'
import { registerAssetsIpc } from './assets'
import { registerBaiyingBatchIpc, disposeBaiyingBatch, startCartVideoDownloadScheduler } from './baiying_batch'
import { registerToutiaoBatchIpc, disposeToutiaoBatch } from './toutiao_batch'
import { registerAccountLoginIpc, disposeAccountLogin } from './account_login'
import { disposeExternalBrowserBridges } from './external_browser'
import { registerWatermarkIpc, registerFrameProtocol } from './watermark'
import { getAutoPublisherProgress, runAutoPublisherNow, runImmediatePublishNow, runManualRetryPublishNow, startAutoPublisher, disposeAutoPublisher } from './auto_publisher'
import { disposeSelectionCooldown, registerSelectionCooldownIpc } from './selection_cooldown'
import { disposeQianchuanUploadScheduler, registerQianchuanUploadIpc, startQianchuanUploadScheduler } from './qianchuan_upload'
import { disposeQianchuanPlanScheduler, registerQianchuanPlanIpc, startQianchuanPlanScheduler } from './qianchuan_plan'
import { registerQianchuanViolationIpc } from './qianchuan_violations'
import { registerPublishArtifactsIpc } from './publish_artifacts'
import { registerProductListIpc } from './product_list'
import { registerQianchuanApiIpc, disposeQianchuanApi } from './qianchuan_api'
import { disposePostPublishReconcileScheduler, registerPostPublishQianchuanMaterialIpc, startPostPublishReconcileScheduler } from './post_publish_qianchuan_material'
import { disposeSelectionScheduleScheduler, registerSelectionScheduleIpc, startSelectionScheduleScheduler } from './selection_scheduler'
import { registerCenterMachineOnStartup } from './center_client_bootstrap'

// 安装版使用构建配置中的独立数据命名空间；开发态只有显式设置测试根目录时才隔离 userData。
const isolatedTestRoot = getIsolatedTestRoot()
if (isolatedTestRoot) {
  const isolatedUserData = join(isolatedTestRoot, 'user-data')
  app.setPath('userData', isolatedUserData)
  app.setPath('sessionData', join(isolatedUserData, 'session-data'))
} else if (app.isPackaged) {
  const metadata = JSON.parse(readFileSync(join(app.getAppPath(), 'package.json'), 'utf8')) as {
    touguangDataNamespace?: unknown
  }
  const appDataName = metadata.touguangDataNamespace
  if (typeof appDataName !== 'string' || appDataName.length > 128 ||
      !/^touguang-client-customer-[a-z0-9-]+-data-v[1-9]\d*$/.test(appDataName)) {
    throw new Error('安装包缺少有效的独立数据目录命名空间，请使用仓库打包入口重新打包。')
  }
  const isolatedUserData = join(app.getPath('appData'), appDataName)
  app.setPath('userData', isolatedUserData)
  app.setPath('sessionData', join(isolatedUserData, 'session-data'))
}

// ---- 窗口基础参数（需求 3）----
const WINDOW_TITLE = '投广管理客户端'
const WINDOW_WIDTH = 1280

// 自定义协议必须在 app ready 之前声明（去水印帧图 frame://）
protocol.registerSchemesAsPrivileged([
  { scheme: 'frame', privileges: { standard: true, secure: true, supportFetchAPI: false } }
])
const WINDOW_HEIGHT = 800

// 阻止多个客户端实例同时恢复同一个本地批次。
const hasSingleInstanceLock = app.requestSingleInstanceLock()
if (!hasSingleInstanceLock) {
  app.quit()
} else {
  app.on('second-instance', () => {
    const mainWindow = BrowserWindow.getAllWindows().find((window) => !window.isDestroyed())
    if (!mainWindow) return
    if (mainWindow.isMinimized()) mainWindow.restore()
    if (!mainWindow.isVisible()) mainWindow.show()
    mainWindow.focus()
  })
}

/** 创建主窗口 */
function createWindow(): void {
  // 在 1366×768 等常见屏幕上，固定 1280×800 会让非最大化窗口超出工作区，
  // 用户看到的就是底部按钮和状态栏被截断。按当前工作区夹出安全尺寸，
  // 仍保留足够宽度给主导航和内容区。
  const workArea = screen.getPrimaryDisplay().workAreaSize
  const width = Math.min(WINDOW_WIDTH, Math.max(960, workArea.width - 40))
  const height = Math.min(WINDOW_HEIGHT, Math.max(600, workArea.height - 40))
  const mainWindow = new BrowserWindow({
    width,
    height,
    // 最小尺寸：比默认尺寸小一圈，保证布局不被压塌
    minWidth: Math.min(1024, width),
    minHeight: Math.min(640, height),
    center: true,
    title: WINDOW_TITLE,
    // show: false + ready-to-show 再显示：避免先闪一个白屏再出现内容
    show: false,
    // 隐藏 Windows 原生菜单栏（Alt 才会露出）。
    // 需求里的「顶部菜单」是我们自己在页面里画的，不是原生菜单。
    autoHideMenuBar: true,
    webPreferences: {
      // 预加载脚本：渲染进程和主进程之间唯一的合法通道
      preload: join(__dirname, '../preload/index.js'),
      // sandbox: false 是为了让预加载脚本能用 Node API。
      // 安全性靠 contextIsolation（默认开启）+ 只暴露白名单接口来保证。
      sandbox: false
    }
  })

  // 页面里的 <title> 不允许覆盖窗口标题，锁死为「投广管理客户端」
  mainWindow.on('page-title-updated', (event) => {
    event.preventDefault()
  })

  mainWindow.on('ready-to-show', () => {
    mainWindow.show()
  })

  // 页面里 target="_blank" 的链接一律交给系统浏览器，避免在客户端里再开一个窗口
  mainWindow.webContents.setWindowOpenHandler((details) => {
    shell.openExternal(details.url)
    return { action: 'deny' }
  })

  // 开发时加载 Vite 开发服务器（有热更新）；打包后加载构建产物
  if (is.dev && process.env['ELECTRON_RENDERER_URL']) {
    mainWindow.loadURL(process.env['ELECTRON_RENDERER_URL'])
  } else {
    mainWindow.loadFile(join(__dirname, '../renderer/index.html'))
  }
}

async function ensureDatabaseSchema(): Promise<void> {
  const paths = getClientPaths()
  const outcome = await runEngineCommand('db.py', ['--db', paths.databasePath, 'init'])
  if (!outcome.ok) {
    throw new Error(outcome.error ?? '本地数据库初始化失败')
  }
}

let clientInitialized = false
let clientInitialization: Promise<void> | undefined
const pendingStartupSchedulers = new Set([
  startAutoPublisher, startQianchuanUploadScheduler, startQianchuanPlanScheduler,
  startCartVideoDownloadScheduler, startPostPublishReconcileScheduler, startSelectionScheduleScheduler
])

async function initializeClient(): Promise<void> {
  if (clientInitialized) return
  if (!clientInitialization) {
    clientInitialization = (async () => {
      await ensureDatabaseSchema()
      if (!isolatedTestRoot) {
        for (const start of pendingStartupSchedulers) {
          start()
          pendingStartupSchedulers.delete(start)
        }
      }
      clientInitialized = true
    })().finally(() => { clientInitialization = undefined })
  }
  return clientInitialization
}

async function runClientMaintenance(args: string[], failureMessage: string): Promise<Record<string, unknown>> {
  const run = await promisify(execFile)(getPythonPath(),
    [join(getEngineDir(), 'client_upgrade.py'), '--user-data', app.getPath('userData'), ...args], {
      windowsHide: true,
      env: getPythonSpawnEnvironment()
    }).catch((error: unknown) => {
      const output = (error as { stdout?: string } | undefined)?.stdout
      if (output) {
        const result = JSON.parse(output) as { error?: string }
        throw new Error(result.error ?? failureMessage)
      }
      throw error
    })
  const result = JSON.parse(run.stdout) as Record<string, unknown>
  if (result.ok !== true) throw new Error(typeof result.error === 'string' ? result.error : failureMessage)
  return result
}

async function runLocalTaskCleanup(action: 'preview' | 'schedule' | 'apply'): Promise<Record<string, unknown>> {
  return runClientMaintenance(['--cleanup', action, '--db', getClientPaths().databasePath], '本地清理执行失败')
}

function registerLocalTaskCleanupIpc(): void {
  let requesting = false
  ipcMain.handle('app:taskCleanupPreview', async () => {
    const last = join(app.getPath('userData'), 'last-task-cleanup.json')
    const summary = await runLocalTaskCleanup('preview')
    return {
      ...summary, canApply: app.isPackaged || Boolean(isolatedTestRoot),
      lastCleanup: existsSync(last) ? JSON.parse(readFileSync(last, 'utf8')) : null
    }
  })
  ipcMain.handle('app:openTaskCleanupFolder', async (_event, target: 'downloads' | 'backups') => {
    const path = target === 'downloads' ? getDownloadDir()
      : target === 'backups' ? join(getClientPaths().rootDir, 'task-cleanup-backups') : ''
    if (!path || !statSync(path, { throwIfNoEntry: false })?.isDirectory()) throw new Error('该目录还没有创建')
    const error = await shell.openPath(path)
    if (error) throw new Error(error)
  })
  ipcMain.handle('app:scheduleTaskCleanup', async () => {
    if (requesting || (!app.isPackaged && !isolatedTestRoot)) throw new Error('当前客户端不可执行清理')
    requesting = true
    try {
      const { response } = await dialog.showMessageBox({
        type: 'warning', title: '清理本地旧任务', message: '确认重启并清理本地旧任务？',
        detail: '请先结束正在运行的任务。重启后先备份再清理，保留登录资料和已发布商品。每日选品、自动发布及千川自动任务开关会关闭，之后可重新开启。',
        buttons: ['取消', '备份并重启清理'], defaultId: 0, cancelId: 0, noLink: true
      })
      if (response !== 1) return { scheduled: false }
      if (getAutoPublisherProgress().state === 'running') throw new Error('抖音发布正在运行，请等发布结束后再清理')
      await runLocalTaskCleanup('schedule')
      app.relaunch()
      setImmediate(() => app.quit())
      return { scheduled: true }
    } finally {
      requesting = false
    }
  })
}

app.whenReady().then(async () => {
  if (!hasSingleInstanceLock) return
  // 让 Windows 任务栏正确识别本应用（通知、任务栏分组都依赖它）
  electronApp.setAppUserModelId('com.touguang.client')

  if (existsSync(join(app.getPath('userData'), 'pending-task-cleanup.json'))) {
    try {
      await runLocalTaskCleanup('apply')
    } catch (error) {
      dialog.showErrorBox('本地清理未完成', `${error instanceof Error ? error.message : String(error)}\n备份和清理计划已保留，下次启动继续。`)
      app.quit()
      return
    }
  }
  registerLocalTaskCleanupIpc()

  // 注册系统浏览器登录入口，以及客户端缓存态查询 / 导出给 Python 引擎
  // 必须在 whenReady 之后，因为里面要用到 session 和 safeStorage
  registerLoginIpc()
  registerSelectionCooldownIpc()
  registerSelectionScheduleIpc()
  ipcMain.handle('app:getVersion', () => app.getVersion())
  ipcMain.handle('publish:autoProgress:get', () => getAutoPublisherProgress())
  ipcMain.handle('publish:autoRun', (_event, queueId: number) => runAutoPublisherNow(queueId))
  ipcMain.handle('publish:runImmediately', (_event, queueId: number) => runImmediatePublishNow(queueId))
  ipcMain.handle('publish:retryManually', (_event, queueId: number, options: { confirmedNotSubmitted?: boolean; confirmedNoDraft?: boolean }) =>
    runManualRetryPublishNow(queueId, options))

  // 注册 Python 引擎 IPC（子进程拉起 / 进度转发 / 取消）
  registerEngineIpc()
  registerQianchuanUploadIpc()
  registerQianchuanPlanIpc()
  registerQianchuanApiIpc()
  registerPostPublishQianchuanMaterialIpc()
  registerQianchuanViolationIpc()
  registerPublishArtifactsIpc()
  registerProductListIpc()

  // 注册应用本地设置 IPC（下载目录选择与持久化）
  registerAppDirsIpc()

  // 注册素材库辅助 IPC（缩略图读取 / 打开所在文件夹）
  registerAssetsIpc()

  // 注册百应批量抓取 IPC（T-15：按商品ID列表驱动登录视图逐页抓取）
  registerBaiyingBatchIpc()

  // 注册头条页面批量解析 IPC（Step 10：内置浏览器逐页打开头条链接，探针捕获 vod 直链）
  registerToutiaoBatchIpc()

  // 注册账号级登录态 IPC（Step 11：一账号一分区 + 千川多开隔离 + 指纹 + 加密备份）
  registerAccountLoginIpc()

  // 注册去水印辅助 IPC（抽帧 + 暂存模板）
  registerWatermarkIpc()
  // 注册 frame:// 协议（渲染进程加载去水印帧图）
  registerFrameProtocol()

  // 主进程和界面重试共用初始化结果；就绪前不启动原有业务调度器。
  ipcMain.handle('app:initialize', initializeClient)
  try {
    await initializeClient()
  } catch (error) {
    console.error('[启动] 本机初始化失败，等待界面重试：', error)
  }

  // 开发时保留 F12 开发者工具、Ctrl+R 刷新等快捷键；生产环境自动禁用
  app.on('browser-window-created', (_, window) => {
    optimizer.watchWindowShortcuts(window)
  })

  createWindow()
  void registerCenterMachineOnStartup()

  // macOS 习惯：点 Dock 图标且没有窗口时重新创建一个
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow()
  })
})

// 退出前释放内置浏览器视图 + 杀掉所有引擎子进程 + 停掉批量抓取
app.on('before-quit', () => {
  disposeAutoPublisher()
  disposeQianchuanUploadScheduler()
  disposeQianchuanPlanScheduler()
  disposePostPublishReconcileScheduler()
  disposeQianchuanApi()
  disposeSelectionCooldown()
  disposeSelectionScheduleScheduler()
  disposeLogin()
  disposeExternalBrowserBridges()
  disposeEngine()
  disposeBaiyingBatch()
  disposeToutiaoBatch()
  disposeAccountLogin()
})

// Windows / Linux：关掉所有窗口就退出应用（macOS 不是这样）
app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit()
  }
})
