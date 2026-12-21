import { contextBridge, ipcRenderer } from 'electron'
import { electronAPI } from '@electron-toolkit/preload'
import type { MaterialDownloadSnapshot, MaterialDownloadUpdate } from '../main/assets'
import type { CartDownloadRetryResult, CartDownloadRetryTarget } from '../main/baiying_batch'

type WebLoginPlatform = 'baiying' | 'qianchuan'
interface WebLoginCheckResult {
  state: 'logged_in' | 'login_required' | 'verification_required' | 'unknown'
  message: string
  checkedAt: string
}

interface SelectionScheduleDuePayload {
  date: string
  time: string
  triggeredAt: number
}

interface SelectionScheduleSnapshotPayload {
  enabled: boolean
  time: string
  launchAtLogin: boolean
  canLaunchAtLogin: boolean
  pendingDue: SelectionScheduleDuePayload | null
}

/**
 * 预加载脚本：渲染进程（网页）与主进程（Node）之间唯一的合法通道。
 *
 * 安全原则：渲染进程不能直接用 Node，也不能拿到原始 ipcRenderer，
 * 只能调用这里**显式暴露**的方法。每暴露一个方法就等于开一个口子，
 * 所以下面按「登录相关」和「浏览器入口」两组严格限定。
 */

// ---------------------------------------------------------------- 托管外部 Chrome 入口

/** 将渲染进程数据转换为 Electron IPC 可安全克隆的普通 JSON 数据。 */
function toPlainIpcPayload<T>(value: T): T {
  const serialized = JSON.stringify(value)
  if (serialized === undefined) {
    throw new Error('百应选品参数无法转换为跨进程数据。')
  }
  return JSON.parse(serialized) as T
}

const browser = {
  /** 登录目标清单（抖音主站 / 巨量百应） */
  getTargets: (): Promise<Array<{ id: string; name: string; url: string }>> =>
    ipcRenderer.invoke('login:getTargets'),

  /** 使用客户端托管的外部 Chrome profile 打开登录页，并通过 CDP 接入页面 */
  open: (
    targetId: string,
    options?: { profileKey?: string; profilePath?: string }
  ): Promise<{ ok: boolean; url: string; external: boolean; profilePath?: string; port?: number; title?: string; error?: string }> =>
    ipcRenderer.invoke('browser:open', targetId, options),

  /** 只读读取当前百应选品广场中真实显示的筛选项与动态选项。 */
  inspectBaiyingSelection: (options: { profileKey: string; profilePath?: string; includeCategoryTree?: boolean }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('browser:inspectBaiyingSelection', options),

  /** 复用账号专属外部 Chrome profile，只读核验百应和创作者中心登录态。 */
  checkAccountLogins: (params: { accountId: number; profilePath?: string; closeAfterAutomation?: boolean; publishOnly?: boolean }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('browser:checkAccountLogins', toPlainIpcPayload(params)),

  /** 只读读取账号专属 Chrome 中百应与创作者中心页面是否已打开；不会启动浏览器或检查登录态。 */
  inspectAccountPages: (params: { accountId: number; profilePath?: string }): Promise<{
    ok: boolean
    inspectable: boolean
    baiyingOpen: boolean
    creatorCenterOpen: boolean
  }> => ipcRenderer.invoke('browser:inspectAccountPages', toPlainIpcPayload(params)),

  /** 关闭当前账号的客户端专属 Chrome 窗口，保留 profile 与登录态。 */
  closeAccount: (params: { accountId: number; profilePath?: string }): Promise<{ ok: boolean; closed: boolean; preservedForDownload?: boolean }> =>
    ipcRenderer.invoke('browser:closeAccount', toPlainIpcPayload(params)),

  /** 只解析 profile 并校验自定义目录含 Default，不会启动 Chrome。 */
  validateProfilePath: (options: { profileKey: string; profilePath?: string }): Promise<{ ok: boolean; path?: string; error?: string }> =>
    ipcRenderer.invoke('browser:validateProfilePath', options),

  recoverHistoricalCart: (params: {
    batchId: string
    accountId: number
    productId: string
    mode: 'confirm' | 'detail'
    downloadPath?: string
    settings?: Record<string, unknown>
  }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('browser:recoverHistoricalCart', toPlainIpcPayload(params)),

  /** 按已保存设置在当前账号的百应选品广场执行一次选品。 */
  runBaiyingSelection: (params: {
    profileKey: string
    profilePath?: string
    settings: Record<string, unknown>
    accountId: number
    accountKey?: string
    downloadPath: string
    selectedIndexes?: number[]
    candidateSnapshot?: unknown[]
    allowCandidateFallback?: boolean
    recoverExistingCart?: boolean
    refreshCandidatesById?: boolean
    analyzeBeforeCart?: boolean
    maxSelectedProducts?: number
    stopAfterCart?: boolean
    previewOnly?: boolean
    closeAfterAutomation?: boolean
  }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('browser:runBaiyingSelection', toPlainIpcPayload(params)),

  /** 选品登记快照；配置共享服务后以服务器为准。 */
  getSelectionRegistrySnapshot: (accountKey: string, candidates: Array<{ productId: string; leafCategoryId: string }>): Promise<{
    usedProductIds: string[]
    accountUsedCategoryIds: string[]
    categoryUsage: Record<string, number>
    mode: 'local' | 'server'
  }> => ipcRenderer.invoke('selection-registry:snapshot', accountKey, toPlainIpcPayload(candidates)),

  /** 一次检查整批多账号候选的选品登记。 */
  getSelectionRegistryBatchSnapshot: (entries: Array<{
    accountKey: string
    candidates: Array<{ productId: string; leafCategoryId: string }>
  }>): Promise<Record<string, {
    usedProductIds: string[]
    accountUsedCategoryIds: string[]
    categoryUsage: Record<string, number>
    mode: 'local' | 'server'
  }>> => ipcRenderer.invoke('selection-registry:snapshot-batch', toPlainIpcPayload(entries)),

  /** 订阅百应选品的实时阶段、类目和商品处理进度。 */
  onSelectionProgress: (cb: (progress: SelectionProgressPayload) => void): (() => void) =>
    subscribe('browser:selectionProgress', cb),

  /** 在指定账号的托管 Chrome 中准备作品；autoPublish 仅用于已启用的全自动队列。 */
  prepareDouyinPublish: (params: {
    accountId: number
    profilePath?: string
    productId: string
    productName: string
    productUrl: string
    videoPath: string
    description: string
    queueId?: number
    autoPublish?: boolean
  }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('browser:prepareDouyinPublish', toPlainIpcPayload(params)),

  /** 提交本账号已经上传并核对过的视频，不重新上传或关联商品。 */
  submitDouyinPublish: (params: {
    accountId: number
    queueId: number
    profilePath?: string
    productId: string
    productName: string
    productUrl: string
    videoPath: string
    description: string
  }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('browser:submitDouyinPublish', toPlainIpcPayload(params)),

  /** 订阅手动发布准备过程中的实时阶段。 */
  onPublishProgress: (cb: (progress: PublishProgressPayload) => void): (() => void) =>
    subscribe('browser:publishProgress', cb),

  /** 在指定账号专属 profile 中打开创作者中心上传页，不上传或发布。 */
  openDouyinCreator: (params: { accountId: number; profilePath?: string }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('browser:openDouyinCreator', toPlainIpcPayload(params)),

  /** 关闭视图（**不会**清登录态，cookie 仍保留） */
  close: (): Promise<{ ok: boolean }> => ipcRenderer.invoke('browser:close'),

  /**
   * 上报视图位置。
   * WebContentsView 是覆盖在页面之上的独立图层，位置只能由渲染进程测出来告诉主进程。
   */
  setBounds: (rect: { x: number; y: number; width: number; height: number }): void => {
    ipcRenderer.send('browser:setBounds', rect)
  },

  goBack: (): Promise<{ ok: boolean }> => ipcRenderer.invoke('browser:goBack'),
  goForward: (): Promise<{ ok: boolean }> => ipcRenderer.invoke('browser:goForward'),
  reload: (): Promise<{ ok: boolean }> => ipcRenderer.invoke('browser:reload'),
  getState: (): Promise<BrowserViewState> => ipcRenderer.invoke('browser:getState'),

  /** 订阅视图状态变化，返回取消订阅函数 */
  onStateChanged: (cb: (s: BrowserViewState) => void): (() => void) =>
    subscribe('browser:stateChanged', cb),

  /** 主进程要求重新上报位置（窗口尺寸变化时触发） */
  onNeedBounds: (cb: () => void): (() => void) => subscribe('browser:needBounds', cb),

  /** 页面加载失败 */
  onLoadFailed: (cb: (e: { code: number; desc: string; url: string }) => void): (() => void) =>
    subscribe('browser:loadFailed', cb)
}

// ---------------------------------------------------------------- 登录态

const login = {
  /** 查询登录状态。返回值**只含 cookie 名字，不含值** */
  check: (): Promise<LoginState> => ipcRenderer.invoke('login:check'),

  /** 登出：清掉抖音/百应相关 cookie */
  clear: (): Promise<{ ok: boolean }> => ipcRenderer.invoke('login:clear'),

  /**
   * 导出登录态给 Python 引擎用。
   * ⚠️ 返回值含 cookie 明文，只在内存里流转，不要写日志或存文件。
   */
  exportForEngine: (targetId: string): Promise<EngineSession> =>
    ipcRenderer.invoke('login:exportForEngine', targetId),

  onStateChanged: (cb: (s: LoginState) => void): (() => void) =>
    subscribe('login:stateChanged', cb)
}

// ---------------------------------------------------------------- Python 引擎（T-11）

/**
 * 引擎子进程控制。进度/终态以事件流 engine:event 回传：
 *   run() 立刻拿到 {taskId}；期间 onEvent 会收到带同一 taskId 的进度事件；
 *   收尾事件 type 为 result（成功）或 error（失败/取消）。
 */
const engine = {
  /** 测试连通性：跑 engine/ping.py，返回结构化结论 */
  ping: (): Promise<EnginePingResult> => ipcRenderer.invoke('engine:ping'),

  /** 启动一个引擎任务，立刻返回 {taskId}；进度与终态走 onEvent */
  run: (params: EngineRunParams): Promise<EngineRunReply> =>
    ipcRenderer.invoke('engine:run', params),

  /** 取消任务（Windows 上按进程树强杀） */
  cancel: (taskId: string): Promise<{ ok: boolean; alreadyEnded?: boolean }> =>
    ipcRenderer.invoke('engine:cancel', taskId),

  /** 订阅引擎事件流，返回取消订阅函数 */
  onEvent: (cb: (e: EngineEventPayload) => void): (() => void) =>
    subscribe('engine:event', cb)
}

// ---------------------------------------------------------------- 本地设置（下载目录）

/** 应用本地设置：下载目录的读取与选择 */
const dir = {
  /** 当前下载目录（未设置时返回默认值） */
  getDownloadDir: (): Promise<string> => ipcRenderer.invoke('dir:getDownloadDir'),
  /** 下载目录改变时通知所有窗口 */
  onDownloadDirChanged: (cb: (path: string) => void): (() => void) =>
    subscribe('app:downloadDirChanged', cb),

  /** 选择本地 MP4 视频文件；取消返回 null */
  choosePublishVideoFile: (): Promise<string | null> => ipcRenderer.invoke('dir:choosePublishVideoFile'),

  /** 弹出系统目录选择器；返回新目录，取消返回 null */
  chooseDownloadDir: (): Promise<string | null> => ipcRenderer.invoke('dir:chooseDownloadDir'),
  chooseAccountDownloadDir: (): Promise<string | null> => ipcRenderer.invoke('selection:chooseDownloadDir'),
  chooseProfileDir: (): Promise<string | null> => ipcRenderer.invoke('selection:chooseProfileDir'),
  validateProfileDir: (path: string): Promise<{ ok: boolean; path?: string; error?: string }> =>
    ipcRenderer.invoke('selection:validateProfileDir', path),
  canonicalizePath: (path: string): Promise<{ ok: boolean; path?: string; error?: string }> =>
    ipcRenderer.invoke('selection:canonicalizePath', path)
}

/** 冷却 deadline 由 Electron 主进程计时，避免后台渲染进程节流漏掉自动续选。 */
const selectionCooldown = {
  schedule: (params: { batchId: string; deadline: number }): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke('selection-cooldown:schedule', params),
  acknowledge: (params: { batchId: string; deadline: number; resumeQueued?: boolean }): Promise<{ ok: boolean; matched: boolean }> =>
    ipcRenderer.invoke('selection-cooldown:ack', params),
  trace: (params: { batchId?: string; stage: string; details?: Record<string, unknown> }): Promise<{ ok: boolean }> =>
    ipcRenderer.invoke('selection-cooldown:trace', params),
  cancel: (): Promise<{ ok: boolean }> => ipcRenderer.invoke('selection-cooldown:cancel'),
  onExpired: (cb: (event: { batchId: string; deadline: number; sendCount: number }) => void): (() => void) =>
    subscribe('selection-cooldown:expired', cb)
}

/** 每日选品计划仅负责按本地时间通知 renderer；实际选品仍走现有账号与登录预检。 */
const selectionSchedule = {
  get: (): Promise<SelectionScheduleSnapshotPayload> => ipcRenderer.invoke('selection-schedule:get'),
  save: (params: { enabled: boolean; time: string; launchAtLogin: boolean }): Promise<{
    ok: boolean
    schedule?: SelectionScheduleSnapshotPayload
    error?: string
  }> => ipcRenderer.invoke('selection-schedule:save', toPlainIpcPayload(params)),
  acknowledge: (date: string, outcome?: string): Promise<{ ok: boolean; matched: boolean }> =>
    ipcRenderer.invoke('selection-schedule:ack', date, outcome),
  trace: (params: { date: string; stage: string; attempt?: number; delayMs?: number }): Promise<{ ok: boolean }> =>
    ipcRenderer.invoke('selection-schedule:trace', toPlainIpcPayload(params)),
  onDue: (cb: (event: SelectionScheduleDuePayload) => void): (() => void) =>
    subscribe('selection-schedule:due', cb)
}

/** 当前运行版本的数据目录（安装版与开发态隔离）。 */
const appPaths = {
  get: (): Promise<{
    rootDir: string
    dataDir: string
    databasePath: string
    databaseExists: boolean
    downloadsDir: string
    browserProfilesDir: string
  }> => ipcRenderer.invoke('app:getPaths'),
  initialize: (): Promise<void> => ipcRenderer.invoke('app:initialize')
}

// ---------------------------------------------------------------- 素材库辅助（缩略图 / 打开文件夹）

/** 素材库本地辅助：缩略图 base64、打开所在文件夹 */
const assets = {
  /** 读缩略图文件 → dataURL（JPEG）；失败返回 null */
  getThumb: (filePath: string): Promise<string | null> =>
    ipcRenderer.invoke('assets:getThumb', filePath),

  /** 打开素材所在文件夹并选中文件 */
  openFolder: (filePath: string): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke('assets:openFolder', filePath),
  downloadSnapshot: (): Promise<MaterialDownloadSnapshot> => ipcRenderer.invoke('assets:downloadSnapshot'),
  retryCartDownloads: (targets: CartDownloadRetryTarget[]): Promise<{ ok: boolean; items: CartDownloadRetryResult[]; error?: string }> =>
    ipcRenderer.invoke('assets:retryCartDownloads', targets),
  onDownloadProgress: (cb: (update: MaterialDownloadUpdate) => void): (() => void) =>
    subscribe('assets:downloadProgress', cb)
}

// ---------------------------------------------------------------- 百应批量抓取（T-15）

/** 百应批量抓取：按商品ID列表驱动登录视图逐页抓取缓存 */
const baiying = {
  clipboardProductId: (): Promise<{ ok: boolean; productId?: string; error?: string }> =>
    ipcRenderer.invoke('baiying:clipboardProductId'),

  /** 读取或保存该账号的同款带货作品下载额度，至少 10 条。 */
  promotionQuota: (params: { accountId: number; limit?: number }): Promise<{ ok: boolean; quota?: number; error?: string }> =>
    ipcRenderer.invoke('baiying:promotionQuota', params),

  /** 在已登录百应的商品「带货内容」中读取完整视频地址。 */
  promotionVideos: (params: { productId: string }): Promise<{
    ok: boolean
    diagnosticId?: string
    accountId?: number
    accountName?: string
    accountSource?: string
    downloadPath?: string
    commodityId?: string
    cacheWarning?: string
    available?: number
    limit?: number
    videos?: Array<{ videoId: string; url: string; title: string; author: string; duration?: number; publishTime?: number; shareUrl?: string }>
    error?: string
  }> => ipcRenderer.invoke('baiying:promotionVideos', params),

  /** 返回启用账号及每个账号已保存的专属百应 Chrome profile 路径。 */
  batchAccounts: (): Promise<{ ok?: boolean; accounts?: Array<{ id: number; name: string; profilePath?: string; downloadPath?: string }>; error?: string }> =>
    ipcRenderer.invoke('baiying:batchAccounts'),

  /** 启动批量抓取，立刻返回 {taskId}；进度与终态走 onBatchEvent */
  batchStart: (params: {
    productIds: string[]
    accountId: number
    intervalMs?: number
  }): Promise<BaiyingBatchStartReply> => ipcRenderer.invoke('baiying:batchStart', params),

  /** 停止批量抓取（当前商品完成后结束） */
  batchCancel: (taskId: string): Promise<{ ok: boolean; alreadyEnded?: boolean }> =>
    ipcRenderer.invoke('baiying:batchCancel', taskId),

  /** 订阅批量抓取事件流，返回取消订阅函数 */
  onBatchEvent: (cb: (e: BaiyingBatchEvent) => void): (() => void) =>
    subscribe('baiying:event', cb)
}

// ---------------------------------------------------------------- 头条页面批量解析（Step 10）

/** 头条批量解析：内置浏览器逐页打开头条链接，探针捕获 vod 直链 */
const toutiao = {
  /** 启动批量解析，立刻返回 {taskId}；进度与终态走 onBatchEvent */
  batchStart: (params: { links: string[]; intervalMs?: number }): Promise<BaiyingBatchStartReply> =>
    ipcRenderer.invoke('toutiao:batchStart', params),

  /** 停止批量解析（当前链接完成后结束） */
  batchCancel: (taskId: string): Promise<{ ok: boolean; alreadyEnded?: boolean }> =>
    ipcRenderer.invoke('toutiao:batchCancel', taskId),

  /** 订阅批量解析事件流，返回取消订阅函数 */
  onBatchEvent: (cb: (e: ToutiaoBatchEvent) => void): (() => void) => subscribe('toutiao:event', cb)
}

// ---------------------------------------------------------------- 账号级登录态（Step 11）

/**
 * 账号级登录态：每抖音账号独立 Chromium 分区（persist:acct-{id}），
 * 切换即换分区天然不串号；safeStorage 加密备份；指纹隔离。
 */
const account = {
  /** 在该账号专属托管 Chrome profile 打开抖音登录页 */
  openBrowser: (accountId: number, profilePath?: string): Promise<{ ok: boolean; url: string; external?: boolean; profilePath?: string; port?: number; error?: string }> =>
    ipcRenderer.invoke('account:openBrowser', { accountId, profilePath }),

  /** 关闭浏览器视图（登录态保留） */
  closeBrowser: (): Promise<{ ok: boolean }> => ipcRenderer.invoke('account:closeBrowser'),

  /** 打开精选页（巨量百应选品广场，SRS FR-G4-01） */
  openJingxuan: (accountId: number, profilePath?: string): Promise<{ ok: boolean; url: string; external?: boolean; profilePath?: string; port?: number; error?: string }> =>
    ipcRenderer.invoke('account:openJingxuan', { accountId, profilePath }),
  openUrl: (accountId: number, url: string, profilePath?: string): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke('account:openUrl', { accountId, url, profilePath }),

  /** 拉取账号公开信息（昵称/粉丝数/作品数，写库由渲染进程调引擎完成） */
  pullInfo: (params: { accountId: number; douyinId: string }): Promise<AccountUserInfo | { error: string } | null> =>
    ipcRenderer.invoke('account:pullInfo', params),

  /** 查询该账号登录态（只含 cookie 名，不含值） */
  checkLogin: (accountId: number): Promise<AccountLoginState> =>
    ipcRenderer.invoke('account:checkLogin', accountId),

  checkWebLogin: (platform: WebLoginPlatform, id: number): Promise<WebLoginCheckResult> =>
    ipcRenderer.invoke('account:checkWebLogin', { platform, id }),

  /** 导出登录态给 Python 引擎（明文仅内存流转，不落盘） */
  exportForEngine: (accountId: number): Promise<AccountEngineSession> =>
    ipcRenderer.invoke('account:exportForEngine', accountId),

  /** 清除该账号登录态（含加密备份） */
  clearLogin: (accountId: number): Promise<{ ok: boolean }> =>
    ipcRenderer.invoke('account:clearLogin', accountId),

  /** 打开该账号素材文件夹 */
  openMaterialFolder: (accountName: string): Promise<{ ok: boolean; error?: string }> =>
    ipcRenderer.invoke('account:openMaterialFolder', accountName),

  /** 上报浏览器视图位置（WebContentsView 是覆盖图层，位置由渲染进程测出） */
  setBounds: (rect: BoundsRect): void => {
    ipcRenderer.send('account:setBounds', rect)
  },

  getState: (): Promise<AccountViewState> => ipcRenderer.invoke('account:getState'),
  onStateChanged: (cb: (s: AccountViewState) => void): (() => void) =>
    subscribe('account:stateChanged', cb),
  onLoginStateChanged: (cb: (s: AccountLoginState) => void): (() => void) =>
    subscribe('account:loginStateChanged', cb),
  onNeedBounds: (cb: () => void): (() => void) => subscribe('account:needBounds', cb),
  onLoadFailed: (cb: (e: { code: number; desc: string; url: string }) => void): (() => void) =>
    subscribe('account:loadFailed', cb)
}

interface QianchuanExecutionTarget {
  accountId: number
  accountName: string
  qianchuanAccountId: number
  principalAccountId: number
  advertiserId: string
}

/** 千川账户登录态：独立分区（persist:qc-{id}），与抖音账号分区互不共用（A-12 多开隔离） */
const qianchuan = {
  executionTargets: (): Promise<QianchuanExecutionTarget[]> => ipcRenderer.invoke('qianchuan:execution-scope:get'),
  saveExecutionTargets: (targets: QianchuanExecutionTarget[]): Promise<QianchuanExecutionTarget[]> =>
    ipcRenderer.invoke('qianchuan:execution-scope:save', toPlainIpcPayload(targets)),
  apiStatus: (): Promise<{ configured: boolean; authorized: boolean; appId: string; advertiserIds: string[]; callback: string; expiresAt: number | null; authorizationRevision: number; authorizationPending: boolean }> => ipcRenderer.invoke('qianchuan:api:status'),
  apiConfigure: (params: { appId: string; secret: string }): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:api:configure', toPlainIpcPayload(params)),
  apiAuthorize: (url: string): Promise<{ ok: boolean; callback: string; profilePath: string }> => ipcRenderer.invoke('qianchuan:api:authorize', url),
  apiVideos: (params: { advertiserId: string; productId: string; awemeId: string; cursor?: string }): Promise<{ videos: Array<{ videoId: string; awemeItemId: string; title: string; url: string; duration: number | null }>; hasMore: boolean; cursor: string; totalReturned: number }> => ipcRenderer.invoke('qianchuan:api:videos', toPlainIpcPayload(params)),
  apiAccounts: (): Promise<{ accounts: Array<{ id: string; name: string; source: string }>; identities: Array<{ id: string; type: string; name: string }>; warnings: string[]; requiresQianchuanAuthorization: boolean }> => ipcRenderer.invoke('qianchuan:api:accounts'),
  apiAwemes: (advertiserId: string): Promise<Array<{ id: string; name: string }>> => ipcRenderer.invoke('qianchuan:api:awemes', advertiserId),
  apiVerifyVideo: (path: string): Promise<{ ok: boolean; path: string; bytes?: number; reason?: string }> => ipcRenderer.invoke('qianchuan:api:verifyVideo', path),
  /** 打开千川登录页；可提供绑定的抖音账号以复用百应使用的 Chrome profile */
  openLogin: (accountId: number, workflow?: { advertiserId: string; principalAccountId: number; tabId?: string }): Promise<{
    ok: boolean; url: string; external?: boolean; profilePath?: string; port?: number
    workflowTabId?: string; loginRequired?: boolean; error?: string
  }> =>
    ipcRenderer.invoke('qianchuan:openLogin', accountId, workflow),

  /** 直接打开主体自己的千川登录资料，不要求先绑定百应账号或广告主。 */
  openPrincipalLogin: (principalId: number): Promise<{
    ok: boolean; url: string; external?: boolean; profilePath?: string; port?: number; error?: string
  }> => ipcRenderer.invoke('qianchuan:openPrincipalLogin', principalId),

  checkLogin: (qcId: number): Promise<AccountLoginState> =>
    ipcRenderer.invoke('qianchuan:checkLogin', qcId),

  exportForEngine: (qcId: number): Promise<AccountEngineSession> =>
    ipcRenderer.invoke('qianchuan:exportForEngine', qcId),

  clearLogin: (qcId: number): Promise<{ ok: boolean }> =>
    ipcRenderer.invoke('qianchuan:clearLogin', qcId),

  /** Step 17 上传队列：所有可写操作由主进程校验并落库。 */
  uploadTargets: (): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:upload:targets'),
  eligibleAssets: (accountId: number, allRows = false): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:eligibleAssets', accountId, allRows),
  uploadJobs: (accountId?: number, allRows = false): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:jobs', accountId, allRows),
  materialRecords: (params: { accountId: number; productId: string }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:materialRecords', params),
  refreshMaterialStatus: (jobId: number): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:refreshMaterialStatus', jobId),
  enqueueUpload: (params: { accountId: number; assetIds: number[]; qianchuanAccountId: number }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:enqueue', params),
  runUpload: (jobId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:upload:run', jobId),
  runUploadBatch: (jobIds: number[]): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:runBatch', jobIds),
  retrySafeUpload: (jobId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:upload:retrySafe', jobId),
  reviewUploadAbsent: (params: { id: number; note: string }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:reviewAbsent', params),
  reviewUploadPresent: (params: { id: number; remoteMaterialId: string }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:reviewPresent', params),
  quotaConfig: (accountId?: number): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:quotaConfig', accountId),
  retryConfig: (): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:upload:retryConfig'),
  setRetryConfig: (enabled: boolean): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:upload:setRetryConfig', enabled),
  setQuotaConfig: (params: { accountId: number; perProductVideos: number; perAccountProducts: number; perAccountVideos: number }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:upload:setQuotaConfig', params),
  postPublishSettings: (): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:postPublish:settings'),
  setPostPublishEnabled: (enabled: boolean): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:postPublish:setEnabled', enabled),
  postPublishRuns: (allRows = false): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:postPublish:runs', allRows),
  checkPostPublishTargets: (
    queueIds: number[], target: { accountId: number; qianchuanAccountId: number; principalAccountId: number; advertiserId: string }
  ): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:postPublish:checkTargets', queueIds, target),
  retryPostPublishRun: (
    queueId: number, target?: { accountId: number; qianchuanAccountId: number; principalAccountId: number; advertiserId: string }
  ): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:postPublish:retry', queueId, target),
  planSettings: (qcId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:plan:settings', qcId),
  saveSupplementSettings: (qcId: number, enabled: boolean): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:saveSupplementSettings', qcId, enabled),
  savePlanSettings: (params: {
    qianchuanAccountId: number; dailyBudgetYuan: number; videoSource: string; enabled: boolean; longRunning: boolean; smartCoupon: boolean; aigcEnabled: boolean
    strategyKey?: string; activateStrategy?: boolean; roiOverride?: number | string
    deliveryStartDate?: string; deliveryEndDate?: string; homeVisibility?: string
  }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:saveSettings', toPlainIpcPayload(params)),
  applyBatchPlanSettings: (params: {
    targets: Array<{ accountId: number; qianchuanAccountId: number; principalAccountId: number; advertiserId: string }>
    dailyBudgetYuan: number; videoSource: string; longRunning: boolean; smartCoupon: boolean; aigcEnabled: boolean
    strategyKey: string; roiOverride: number | string; reviewBeforePublish: boolean
    deliveryStartDate: string; deliveryEndDate: string; homeVisibility: string
  }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:applyBatchSettings', toPlainIpcPayload(params)),
  planJobs: (params?: { qianchuanAccountId?: number; accountId?: number; status?: string; offset?: number; limit?: number; allRows?: boolean; includeSupplementProgress?: boolean }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:jobs', toPlainIpcPayload(params)),
  planLogs: (params?: { id?: number; qianchuanAccountId?: number; accountId?: number; status?: string; startDate?: string; endDate?: string; offset?: number; limit?: number; productLogs?: boolean; publishQueueId?: number; keyword?: string; stage?: 'douyin' | 'download' | 'upload' | 'plan' }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:logs', toPlainIpcPayload(params)),
  planCandidates: (params: { accountId: number; qianchuanAccountId: number; beforePublishQueueId?: number }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:candidates', toPlainIpcPayload(params)),
  createManualPlan: (params: { publishQueueId: number; qianchuanAccountId: number }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:createManual', toPlainIpcPayload(params)),
  planScheduleContext: (params: { publishQueueId: number; qianchuanAccountId: number }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:scheduleContext', toPlainIpcPayload(params)),
  savePlanSchedule: (params: { publishQueueId: number; qianchuanAccountId: number; scheduledAt: string; confirmationJson: string }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:saveSchedule', toPlainIpcPayload(params)),
  cancelPlanSchedule: (jobId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:plan:cancelSchedule', jobId),
  planSupplements: (): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:plan:supplements'),
  runPlan: (jobId: number, expectedDailyBudgetYuan: number, strategyJson: string,
    scope: 'single' | 'batch' = 'single'): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:run', jobId, expectedDailyBudgetYuan, strategyJson, scope),
  retryBlockedPlan: (jobId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:plan:retryBlocked', jobId),
  resolvePlan: (params: { id: number; present: boolean; note: string; remotePlanId?: string }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:plan:resolve', toPlainIpcPayload(params)),
  scanViolations: (target: { accountId: number; qianchuanAccountId: number; principalAccountId: number; advertiserId: string }): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:violations:scan', toPlainIpcPayload(target)),
  prepareViolationDeletion: (params: { target: { accountId: number; qianchuanAccountId: number; principalAccountId: number; advertiserId: string }; ids: string[] }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:violations:prepare', toPlainIpcPayload(params)),
  violationBatch: (batchId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:violations:batch', batchId),
  violationHistory: (qcId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:violations:history', qcId),
  exportViolationManifest: (batchId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('qianchuan:violations:export', batchId),
  executeViolationDeletion: (params: { batchId: number; count: number; confirmation: string }): Promise<Record<string, unknown>> =>
    ipcRenderer.invoke('qianchuan:violations:execute', toPlainIpcPayload(params)),
  onViolationProgress: (cb: (event: { batchId: number; completed: number; total: number; status?: string; reason?: string }) => void): (() => void) =>
    subscribe('qianchuan:violations:progress', cb)
}

/** 去水印辅助：抽视频帧 + 暂存用户框选的水印模板 */
const watermark = {
  /** 抽视频首帧 → PNG dataURL（供界面框选水印） */
  getFrame: (videoPath: string): Promise<{ ok: boolean; dataUrl?: string; error?: string }> =>
    ipcRenderer.invoke('watermark:getFrame', videoPath),

  /** 抽视频 N 个时间点的帧（半自动标注水印轨迹用） */
  getFrames: (
    videoPath: string,
    n: number
  ): Promise<{ ok: boolean; frames?: WmFrame[]; error?: string }> =>
    ipcRenderer.invoke('watermark:getFrames', videoPath, n),

  /** 把框选区域 dataURL 存为临时模板 PNG，返回路径（供 remove_watermark.py --template） */
  saveTemplate: (dataUrl: string): Promise<{ ok: boolean; path?: string; error?: string }> =>
    ipcRenderer.invoke('watermark:saveTemplate', dataUrl)
}

/** 去水印辅助用的一帧（时间/帧号/分辨率/dataURL） */
export interface WmFrame {
  t: number
  frame: number
  w: number
  h: number
  dataUrl: string
}

// ---------------------------------------------------------------- 工具

function subscribe<T>(channel: string, cb: (payload: T) => void): () => void {
  const listener = (_event: unknown, payload: T): void => cb(payload)
  ipcRenderer.on(channel, listener)
  return () => {
    ipcRenderer.removeListener(channel, listener)
  }
}

const api = {
  appInfo: {
    name: '投广管理客户端',
    getVersion: (): Promise<string> => ipcRenderer.invoke('app:getVersion')
  },
  appPaths,
  taskCleanup: {
    preview: () => ipcRenderer.invoke('app:taskCleanupPreview'),
    schedule: () => ipcRenderer.invoke('app:scheduleTaskCleanup'),
    openFolder: (target: 'downloads' | 'backups') => ipcRenderer.invoke('app:openTaskCleanupFolder', target)
  },
  browser,
  selectionCooldown,
  selectionSchedule,
  publish: {
    getProgress: (): Promise<PublishProgressPayload> => ipcRenderer.invoke('publish:autoProgress:get'),
    runNow: (queueId: number): Promise<PublishProgressPayload> => ipcRenderer.invoke('publish:autoRun', queueId),
    runImmediately: (queueId: number): Promise<PublishProgressPayload> => ipcRenderer.invoke('publish:runImmediately', queueId),
    retryManually: (queueId: number, options: { confirmedNotSubmitted?: boolean; confirmedNoDraft?: boolean } = {}): Promise<PublishProgressPayload> =>
      ipcRenderer.invoke('publish:retryManually', queueId, toPlainIpcPayload(options)),
    markPublished: (queueId: number): Promise<Record<string, unknown>> => ipcRenderer.invoke('publish:markPublished', queueId),
    notifyPostPublish: (queueId: number, platformStatus: string): Promise<Record<string, unknown>> =>
      ipcRenderer.invoke('publish:postPublish:notify', { queueId, platformStatus }),
    exportReceipts: (): Promise<{ ok: boolean; cancelled?: boolean; path?: string; count?: number; error?: string }> =>
      ipcRenderer.invoke('publish:exportReceipts'),
    openScreenshot: (path: string): Promise<{ ok: boolean; error?: string }> =>
      ipcRenderer.invoke('publish:openScreenshot', path),
    onProgress: (cb: (progress: PublishProgressPayload) => void): (() => void) =>
      subscribe('publish:autoProgress', cb)
  },
  productList: {
    list: (params: { accountId?: number | null; status?: string; query?: string; limit?: number; offset?: number }): Promise<{
      ok: boolean
      rows: Array<{ accountId: number; accountName: string; productId: string; title: string; commodityId: string; sourceUrl: string; coverUrl: string; sku: string; categoryLabels: string[]; status: string; failureReason: string; batchId: string; candidateSnapshot: Record<string, unknown>; selectedAt: string; updatedAt: string }>
      total: number
      limit: number
      offset: number
      accounts: Array<{ id: number; name: string }>
    }> => ipcRenderer.invoke('product-list:list', toPlainIpcPayload(params)),
    update: (params: { accountId: number; productId: string; title: string; sku?: string; categoryLabels?: string[] }): Promise<{ ok: boolean }> =>
      ipcRenderer.invoke('product-list:update', toPlainIpcPayload(params)),
    delete: (params: { accountId: number; productId: string }): Promise<{ ok: boolean }> =>
      ipcRenderer.invoke('product-list:delete', toPlainIpcPayload(params)),
    cartOutcome: (params: { accountId: number; productId: string; status: 'cart_added' | 'selection_failed' | 'needs_review'; reason?: string }): Promise<{ ok: boolean; status?: string }> =>
      ipcRenderer.invoke('product-list:cartOutcome', toPlainIpcPayload(params))
  },
  login,
  engine,
  dir,
  assets,
  baiying,
  toutiao,
  account,
  qianchuan,
  watermark
}

// ---------------------------------------------------------------- 类型（供 index.d.ts 复用）

export interface BrowserViewState {
  open: boolean
  targetId?: string
  url?: string
  title?: string
  loading?: boolean
  canGoBack?: boolean
  canGoForward?: boolean
}

export interface TargetLoginState {
  id: string
  name: string
  loggedIn: boolean
  matchedCookies: string[]
  cookieCount: number
  cookieNames: string[]
}

export interface LoginState {
  encryptionAvailable: boolean
  encryptionBackend: string
  targets: TargetLoginState[]
  /** 凭证加密备份的状态（只含元信息，不含 cookie 值） */
  credentialBackup: CredentialBackupMeta
  checkedAt: string
}

/** 凭证加密备份的可见元信息（B+ / T-16） */
export interface CredentialBackupMeta {
  exists: boolean
  updatedAt?: string
  cookieCount?: number
  error?: string
}

export interface EngineSession {
  cookieHeader: string
  userAgent: string
  cookieCount: number
  cookieNames: string[]
  targetId: string
  exportedAt: string
}

/** 视图位置矩形（CSS 像素） */
export interface BoundsRect {
  x: number
  y: number
  width: number
  height: number
}

/** 账号级会话主体：抖音账号（acct）或千川账户（qc），分区互不共用 */
export interface AccountSubject {
  kind: 'acct' | 'qc'
  id: number
  name: string
}

/** 账号级登录态（只含 cookie 名，不含值） */
export interface AccountLoginState {
  kind: 'acct' | 'qc'
  id: number
  loggedIn: boolean
  matchedCookies: string[]
  cookieCount: number
  cookieNames: string[]
  backupExists: boolean
  backupError?: string
  checkedAt: string
}

/** 账号级浏览器视图状态 */
export interface AccountViewState {
  open: boolean
  subject?: AccountSubject
  url?: string
  title?: string
  loading?: boolean
  canGoBack?: boolean
  canGoForward?: boolean
}

/** 「拉取信息」返回的账号公开信息 */
export interface AccountUserInfo {
  nickname: string
  followerCount: number
  awemeCount: number
}

/** 账号级导出给 Python 引擎的会话（cookieHeader 为明文，仅内存流转） */
export interface AccountEngineSession {
  cookieHeader: string
  userAgent: string
  cookieCount: number
  cookieNames: string[]
  subject: AccountSubject
  exportedAt: string
}

/** 引擎事件（主进程 → 渲染进程，engine:event） */
export interface EngineEventPayload {
  /** 所属任务 ID，与 run() 返回的 taskId 对应 */
  taskId: string
  type: 'stage' | 'log' | 'error' | 'result' | 'task'
  stage?: string
  percent?: number
  level?: 'info' | 'error'
  message?: string
  data?: unknown
  /** 队列任务事件（download_queue.py）：tid = 队列任务 ID */
  tid?: string
  /** 队列任务状态：pending / running / retrying / success / failed / skipped */
  status?: string
  /** 队列任务重试次数 */
  attempts?: number
  /** 队列任务落盘路径（success / skipped 时携带） */
  file_path?: string
}

/** 百应选品过程实时进度（账号/类目/商品维度）。 */
export interface SelectionProgressPayload {
  accountId: number
  stage: string
  message?: string
  index?: number
  total?: number
  percent?: number
  unit?: string
  indeterminate?: boolean
  productId?: string
  productTitle?: string
}

/** 自动发布或手动上传准备的队列进度。 */
export interface PublishProgressPayload {
  state: 'idle' | 'running' | 'succeeded' | 'warning' | 'failed'
  accountId?: number
  queueId?: number
  productName?: string
  stage: string
  message?: string
  percent?: number
  indeterminate?: boolean
  updatedAt?: string
  error?: string
  classification?: string
  canConfirmNoDraft?: boolean
}

/** engine:run 入参 */
export interface EngineRunParams {
  script: string
  args?: string[]
  /** 给引擎的 JSON（如登录态），走 stdin，不落盘 */
  stdinJson?: unknown
  productDownloadDiagnosticId?: string
}

/** engine:run 返回值：立刻返回 taskId；终态走事件流 */
export interface EngineRunReply {
  taskId?: string
  ok?: boolean
  error?: string
}

/** engine:ping 返回值 */
export interface EnginePingResult {
  ok: boolean
  python?: string
  platform?: string
  requests?: string
  engine_dir?: string
  error?: string
}

/** baiying:batchStart 返回值 */
export interface BaiyingBatchStartReply {
  ok?: boolean
  taskId?: string
  error?: string
}

/** 批量抓取事件（主进程 → 渲染进程，baiying:event） */
export interface BaiyingBatchEvent {
  taskId: string
  type: 'stage' | 'product' | 'result' | 'error'
  /** stage：当前处理序号（0 起） */
  index?: number
  /** stage/result：总数 */
  total?: number
  /** stage：整体进度百分比 */
  percent?: number
  /** stage/product：当前商品 ID */
  productId?: string
  /** product：成功 / 失败 */
  status?: 'success' | 'failed'
  /** 人类可读说明 */
  message?: string
  /** result：成功 / 失败数 */
  success?: number
  failed?: number
  /** result：是否被用户取消 */
  canceled?: boolean
}

/** 头条批量解析事件（主进程 → 渲染进程，toutiao:event） */
export interface ToutiaoBatchEvent {
  taskId: string
  type: 'stage' | 'item' | 'result' | 'error'
  /** stage/item：当前序号（0 起） */
  index?: number
  /** stage/result：总数 */
  total?: number
  /** stage：整体进度百分比 */
  percent?: number
  /** stage/item：当前链接 */
  input?: string
  /** item：成功 / 失败 */
  status?: 'success' | 'failed'
  /** 人类可读说明 */
  message?: string
  /** result：成功 / 失败数 */
  success?: number
  failed?: number
  /** result：捕获到的直链列表 [{input, ok, vod_url, error}] */
  items?: Array<{ input: string; ok: boolean; vod_url: string | null; error: string | null }>
  /** result：是否被用户取消 */
  canceled?: boolean
}

// contextIsolated 为 true 时用 contextBridge 安全注入；否则直接挂 window（兜底）
if (process.contextIsolated) {
  try {
    contextBridge.exposeInMainWorld('electron', electronAPI)
    contextBridge.exposeInMainWorld('api', api)
  } catch (error) {
    console.error(error)
  }
} else {
  // @ts-ignore 类型声明见 index.d.ts
  window.electron = electronAPI
  // @ts-ignore 类型声明见 index.d.ts
  window.api = api
}
