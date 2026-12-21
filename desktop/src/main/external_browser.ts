import { spawn, type ChildProcessWithoutNullStreams } from 'child_process'
import { randomUUID } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, readdirSync } from 'fs'
import { homedir } from 'os'
import { basename, join, resolve } from 'path'
import { createInterface } from 'readline'
import { getEngineDir, getPythonPath, getPythonSpawnEnvironment } from './engine'
import { getClientPaths, getDownloadDir } from './app-dirs'
import { captureExternalBaiyingResponse } from './probe'

const CHROME_CANDIDATES = [
  process.env['TOUGUANG_CHROME_PATH'],
  join(process.env['ProgramFiles'] ?? 'C:\\Program Files', 'Google', 'Chrome', 'Application', 'chrome.exe'),
  join(process.env['ProgramFiles(x86)'] ?? 'C:\\Program Files (x86)', 'Google', 'Chrome', 'Application', 'chrome.exe'),
  join(process.env['LOCALAPPDATA'] ?? join(homedir(), 'AppData', 'Local'), 'Google', 'Chrome', 'Application', 'chrome.exe')
].filter((value): value is string => Boolean(value))

const CDP_START_TIMEOUT_MS = 30_000
const MANAGED_START_PAGE = 'about:blank#touguang-managed-start'
const bridgeSessions = new Map<string, BridgeSession>()
const creatingSessions = new Map<string, Promise<BridgeSession>>()
const MAX_AUTOMATIC_WINDOWS = 2
// 仅计数，不授予这些窗口任何关闭权限。
const windowBudgetSlots = new Map<string, { pid?: number; target?: BrowserCloseTarget; launching?: boolean }>()
const manualWindowRequests = new Set<string>()
let windowAdmissionTail: Promise<void> = Promise.resolve()
const closingBrowserProfiles = new Map<string, { operation: Promise<boolean>; recycle?: true }>()
// 只跟踪当前客户端进程亲自启动的 Chrome；不会关闭用户手动打开的专属浏览器。
const automationLaunchedProfiles = new Set<string>()
const automationLaunchTargets = new Map<string, { target: BrowserCloseTarget; pid: number; marker: string }>()
const userOpenedProfiles = new Map<string, symbol>()
const productVideoProfiles = new Set<string>()
const accountPageOperations = new Map<string, Promise<void>>()
let accountPageOperationsDisposed = false
const deferredProductVideoClose = new Set<string>()
const completedPublishCleanup = new Map<string, {
  options: OpenManagedBrowserOptions
  task: { accountId: number; queueId: number; productId: string }
  session: BridgeSession
  launch: { target: BrowserCloseTarget; pid: number; marker: string }
}>()
// 自定义 profile 路径不能反推出业务账号，通过明确的 account-{id} profileKey 关联采集来源。
const baiyingAccountByProfilePath = new Map<string, number | null>()
let bridgeSequence = 0

interface BridgeSession {
  profilePath: string
  port: number
  child: ChildProcessWithoutNullStreams
  pending: Map<string, {
    resolve: (value: Record<string, unknown>) => void
    reject: (error: Error) => void
    onProgress?: (value: ManagedBrowserProgress) => void
    readOnlySelection?: boolean
    onSelectionCheckpoint?: (value: Record<string, unknown>) => void
  }>
  // 命令已经向客户端报超时，桥接还没有返回结果。
  timedOutCommands: Set<string>
  stoppingSelection?: boolean
  ready: boolean
  sequence: number
  stderrTail: string
}

type ManagedBrowserCommandError = Error & {
  bridgeResult?: Record<string, unknown>
}

// 只在确认旧进程退出后使用这个错误类型，作为允许重试的凭据。
class ReadOnlySelectionTimeoutAfterBridgeExit extends Error {}

interface OpenManagedBrowserOptions {
  profileKey: string
  profilePath?: string
}

interface BrowserCloseTarget {
  port: number
  browserPath: string
}

interface ProductVideoLaunch {
  marker: string
  pid?: number
}

export interface ManagedBrowserProgress {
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

export interface ManagedBrowserPageStatus {
  ok: true
  inspectable: boolean
  baiyingOpen: boolean
  creatorCenterOpen: boolean
}

export interface ManagedWebLoginResult {
  state: 'logged_in' | 'login_required' | 'verification_required' | 'unknown'
  message: string
}

function findChrome(): string {
  const executable = CHROME_CANDIDATES.find((candidate) => existsSync(candidate))
  if (!executable) {
    throw new Error('找不到 Google Chrome。请安装 Chrome，或设置 TOUGUANG_CHROME_PATH 指向 chrome.exe。')
  }
  return executable
}

function safeProfileKey(value: string): string {
  const key = value.trim().toLowerCase().replace(/[^a-z0-9_-]/g, '-')
  return key || 'general'
}

function canonicalProfilePath(value: string): string {
  return resolve(value).replace(/[\\/]+$/, '').toLowerCase()
}

function bridgeCommandError(payload: Record<string, unknown>): ManagedBrowserCommandError {
  const error = new Error(String(payload['error'] ?? '外部 Chrome 操作失败')) as ManagedBrowserCommandError
  // 保留失败结果中的结构化字段。提交前身份不明时，上层需要据此执行一次安全的新页重试；
  // 只保留 error 文本会让 auto_publisher 无法区分“未点击发布”与提交结果不明。
  error.bridgeResult = payload
  return error
}

function registerBaiyingAccount(options: OpenManagedBrowserOptions, profilePath: string): void {
  const match = /^account-(\d+)$/i.exec(options.profileKey.trim())
  const parsedId = match ? Number(match[1]) : Number.NaN
  const accountId = Number.isSafeInteger(parsedId) && parsedId > 0 ? parsedId : null
  const key = canonicalProfilePath(profilePath)
  const previous = baiyingAccountByProfilePath.get(key)
  // 若一个 profile 被不同业务账号复用，归属不再唯一，按未知处理，避免错记。
  baiyingAccountByProfilePath.set(key, previous === undefined || previous === accountId ? accountId : null)
}

function rejectDefaultChromeProfile(profilePath: string): void {
  const localAppData = process.env['LOCALAPPDATA'] ?? join(homedir(), 'AppData', 'Local')
  const defaultPath = join(localAppData, 'Google', 'Chrome', 'User Data')
  if (canonicalProfilePath(profilePath) === canonicalProfilePath(defaultPath)) {
    throw new Error('Chrome 136 及以上版本不允许对默认用户资料目录开放远程调试。请留空使用客户端专用 profile，或选择其他非默认 Chrome 资料目录。')
  }
}

function resolveProfilePath(options: OpenManagedBrowserOptions, createDefaultDirectory = true): string {
  const profilePath = options.profilePath?.trim()
    ? resolve(options.profilePath)
    : join(getClientPaths().browserProfilesDir, safeProfileKey(options.profileKey))
  rejectDefaultChromeProfile(profilePath)

  if (options.profilePath?.trim()) {
    const defaultDirectory = join(profilePath, 'Default')
    if (!existsSync(defaultDirectory)) {
      throw new Error(`所选浏览器目录内没有 Default 文件夹：${profilePath}`)
    }
  } else if (createDefaultDirectory) {
    mkdirSync(profilePath, { recursive: true })
  }
  return profilePath
}

/** 只解析并校验账号 profile，不启动 Chrome，也不创建默认 profile 目录。 */
export function validateManagedProfilePath(profileKey: string, profilePath?: string): string {
  return resolveProfilePath({ profileKey, profilePath }, false)
}

/** 连接千川等独立账号的现有托管浏览器；此处不启动浏览器或触发登录。 */
export async function existingManagedBrowserConnection(profileKey: string): Promise<{ profilePath: string; port: number } | null> {
  const profilePath = validateManagedProfilePath(profileKey)
  const port = await readActivePort(profilePath)
  return port === null ? null : { profilePath, port }
}

async function readActivePort(profilePath: string): Promise<number | null> {
  const activePortPath = join(profilePath, 'DevToolsActivePort')
  if (!existsSync(activePortPath)) return null
  try {
    const raw = readFileSync(activePortPath, 'utf-8').trim().split(/\r?\n/)[0]
    const port = Number(raw)
    if (!Number.isInteger(port) || port < 1 || port > 65535) return null
    const response = await fetch(`http://127.0.0.1:${port}/json/version`, { signal: AbortSignal.timeout(1200) })
    if (!response.ok) return null
    const payload = await response.json() as { webSocketDebuggerUrl?: unknown }
    return typeof payload.webSocketDebuggerUrl === 'string' ? port : null
  } catch {
    return null
  }
}

/** 只读检查现有 CDP profile 的标签页，不启动 Chrome，也不读取登录态。 */
export async function inspectManagedBrowserPages(options: OpenManagedBrowserOptions): Promise<ManagedBrowserPageStatus> {
  const profilePath = resolveProfilePath(options, false)
  const port = await readActivePort(profilePath)
  if (port === null) {
    return { ok: true, inspectable: false, baiyingOpen: false, creatorCenterOpen: false }
  }

  try {
    const response = await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(2_000) })
    if (!response.ok) {
      return { ok: true, inspectable: false, baiyingOpen: false, creatorCenterOpen: false }
    }
    const targets: unknown = await response.json()
    if (!Array.isArray(targets)) {
      return { ok: true, inspectable: false, baiyingOpen: false, creatorCenterOpen: false }
    }

    let baiyingOpen = false
    let creatorCenterOpen = false
    for (const target of targets) {
      if (!target || typeof target !== 'object') continue
      const item = target as { type?: unknown; url?: unknown }
      if (item.type !== 'page' || typeof item.url !== 'string') continue
      let hostname = ''
      try {
        hostname = new URL(item.url).hostname.toLowerCase()
      } catch {
        continue
      }
      if (hostname === 'buyin.jinritemai.com' || hostname === 'buyin.douyinec.com') baiyingOpen = true
      if (hostname === 'creator.douyin.com') creatorCenterOpen = true
      if (baiyingOpen && creatorCenterOpen) break
    }
    return { ok: true, inspectable: true, baiyingOpen, creatorCenterOpen }
  } catch {
    return { ok: true, inspectable: false, baiyingOpen: false, creatorCenterOpen: false }
  }
}

async function waitForActivePort(profilePath: string): Promise<number> {
  const startedAt = Date.now()
  while (Date.now() - startedAt < CDP_START_TIMEOUT_MS) {
    const port = await readActivePort(profilePath)
    if (port !== null) return port
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 250))
  }
  throw new Error(
    `Chrome 未开放 CDP 端口。若所选 profile 正被普通 Chrome 窗口使用，请先关闭使用该 profile 的 Chrome，再重试；也可留空创建客户端专用 profile。目录：${profilePath}`
  )
}

async function waitForBrowserClosed(profilePath: string, timeoutMs = 6_000, target?: BrowserCloseTarget): Promise<boolean> {
  const startedAt = Date.now()
  while (Date.now() - startedAt < timeoutMs) {
    if (target ? await probeBrowserCloseTarget(profilePath, target) === null : await readActivePort(profilePath) === null) return true
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 250))
  }
  return false
}

async function launchChrome(profilePath: string, productVideoLaunch?: ProductVideoLaunch): Promise<number> {
  const key = canonicalProfilePath(profilePath)
  const existing = await readActivePort(profilePath)
  if (existing !== null) { rememberWindowForBudget(profilePath); return existing }
  if (!manualWindowRequests.has(key)) {
    const previous = windowAdmissionTail
    let release!: () => void
    windowAdmissionTail = new Promise<void>((resolvePromise) => { release = resolvePromise })
    await previous
    try {
      let reported = false
      while (true) {
        if (accountPageOperationsDisposed) throw new Error('客户端正在退出，已取消等待开窗')
        const port = await readActivePort(profilePath)
        if (port !== null) { rememberWindowForBudget(profilePath); return port }
        await refreshWindowBudget()
        if (!windowBudgetSlots.has(key) && windowBudgetSlots.size < MAX_AUTOMATIC_WINDOWS) break
        if (!reported) {
          console.info(`[浏览器额度] ${basename(profilePath)} 等待空闲窗口；上限2个，不关闭保护页`)
          reported = true
        }
        await recycleIdleAutomationBrowsers()
        await new Promise<void>((resolvePromise) => setTimeout(resolvePromise, 1_000))
      }
      windowBudgetSlots.set(key, { launching: true })
    } finally { release() }
  }
  try { return await launchChromeWithinBudget(profilePath, productVideoLaunch) }
  catch (error) {
    const slot = windowBudgetSlots.get(key)
    if (slot?.launching && !slot.pid && !slot.target) windowBudgetSlots.delete(key)
    throw error
  }
}

function rememberWindowForBudget(profilePath: string): void {
  const key = canonicalProfilePath(profilePath)
  try {
    const target = readBrowserCloseTarget(profilePath)
    windowBudgetSlots.set(key, { ...windowBudgetSlots.get(key), ...(target ? { target } : {}), launching: false })
  } catch {
    // 调试身份不明也占额度；登记不产生任何整窗关闭权限。
    windowBudgetSlots.set(key, { ...windowBudgetSlots.get(key), launching: false })
  }
}

async function refreshWindowBudget(): Promise<void> {
  const root = getClientPaths().browserProfilesDir
  try {
    for (const entry of readdirSync(root, { withFileTypes: true })) {
      if (entry.isDirectory() && /^(?:account-|qianchuan)/.test(entry.name)) {
        const path = join(root, entry.name)
        const key = canonicalProfilePath(path)
        if (windowBudgetSlots.has(key)) continue
        try {
          const target = readBrowserCloseTarget(path)
          if (target && await probeBrowserCloseTarget(path, target) !== null) rememberWindowForBudget(path)
        } catch {
          // 老窗口 CDP 暂时不响应也占额度，不能把超时当成空闲名额。
          rememberWindowForBudget(path)
        }
      }
    }
  } catch { /* 目录尚未创建时，继续核对已登记的自定义路径。 */ }
  for (const [path, slot] of windowBudgetSlots) {
    if (slot.launching) continue
    let pidAlive = false
    if (slot.pid) {
      try { process.kill(slot.pid, 0); pidAlive = true }
      catch (error) { pidAlive = (error as NodeJS.ErrnoException).code !== 'ESRCH' }
    }
    if (pidAlive) continue
    try {
      if (slot.target && await probeBrowserCloseTarget(path, slot.target) === null) windowBudgetSlots.delete(path)
    } catch { /* 超时或身份不明不能视为窗口已关闭，继续占额度。 */ }
  }
}

async function launchChromeWithinBudget(profilePath: string, productVideoLaunch?: ProductVideoLaunch): Promise<number> {
  const profileKey = canonicalProfilePath(profilePath)
  const activePort = await readActivePort(profilePath)
  if (activePort !== null) { rememberWindowForBudget(profilePath); return activePort }

  const chrome = findChrome()
  const child = spawn(chrome, [
    `--user-data-dir=${profilePath}`,
    '--remote-debugging-address=127.0.0.1',
    '--remote-debugging-port=0',
    '--remote-allow-origins=*',
    '--no-first-run',
    '--no-default-browser-check',
    productVideoLaunch?.marker ?? MANAGED_START_PAGE
  ], { detached: true, stdio: 'ignore', windowsHide: false })
  windowBudgetSlots.set(profileKey, { pid: child.pid, launching: true })
  child.on('error', () => { if (!child.pid) windowBudgetSlots.delete(profileKey) })
  if (productVideoLaunch) productVideoLaunch.pid = child.pid
  child.unref()
  let port: number
  try { port = await waitForActivePort(profilePath) }
  finally {
    const slot = windowBudgetSlots.get(profileKey)
    if (slot) slot.launching = false
  }
  rememberWindowForBudget(profilePath)
  // 只保存本次启动的明确 Chrome 调试身份；后续借用时再用桥接核对实际进程。
  automationLaunchTargets.delete(profileKey)
  try {
    const target = readBrowserCloseTarget(profilePath)
    if (child.pid && target?.port === port) {
      automationLaunchTargets.set(profileKey, { target, pid: child.pid, marker: productVideoLaunch?.marker ?? MANAGED_START_PAGE })
    }
  } catch {
    // 启动仍按原逻辑继续，缺少进程凭据时不扩展下载窗回收权限。
  }
  if (!productVideoLaunch) automationLaunchedProfiles.add(profileKey)
  return port
}

function parseBridgeLine(line: string, session: BridgeSession, readyResolve: (value: BridgeSession) => void, readyReject: (error: Error) => void): void {
  let payload: Record<string, unknown>
  try {
    payload = JSON.parse(line) as Record<string, unknown>
  } catch {
    return
  }

  if (payload['type'] === 'ready') {
    session.ready = true
    readyResolve(session)
    return
  }
  if (payload['type'] === 'fatal') {
    const error = new Error(String(payload['error'] ?? 'Playwright CDP 桥接启动失败'))
    session.ready = false
    if (!session.stoppingSelection && bridgeSessions.get(canonicalProfilePath(session.profilePath)) === session) {
      bridgeSessions.delete(canonicalProfilePath(session.profilePath))
    }
    readyReject(error)
    if (!session.stoppingSelection) {
      for (const pending of session.pending.values()) pending.reject(error)
      session.pending.clear()
    }
    return
  }
  if (payload['type'] === 'baiying-response') {
    const url = payload['url']
    const body = payload['body']
    if (typeof url === 'string' && typeof body === 'string') {
      captureExternalBaiyingResponse(url, body, baiyingAccountByProfilePath.get(canonicalProfilePath(session.profilePath)) ?? null)
    }
    return
  }
  if (payload['type'] === 'selection-checkpoint') {
    session.pending.get(String(payload['id'] ?? ''))?.onSelectionCheckpoint?.(payload)
    return
  }
  if (payload['type'] === 'progress') {
    const id = String(payload['id'] ?? '')
    const pending = session.pending.get(id)
    if (!pending?.onProgress) return
    const percent = Number(payload['percent'])
    const index = Number(payload['index'])
    const total = Number(payload['total'])
    pending.onProgress({
      stage: String(payload['stage'] ?? '处理中'),
      ...(typeof payload['message'] === 'string' ? { message: payload['message'] } : {}),
      ...(Number.isInteger(index) ? { index } : {}),
      ...(Number.isInteger(total) ? { total } : {}),
      ...(Number.isFinite(percent) ? { percent: Math.max(0, Math.min(100, percent)) } : {}),
      ...(typeof payload['unit'] === 'string' ? { unit: payload['unit'] } : {}),
      indeterminate: payload['indeterminate'] === true || !Number.isFinite(percent),
      ...(typeof payload['productId'] === 'string' ? { productId: payload['productId'] } : {}),
      ...(typeof payload['productTitle'] === 'string' ? { productTitle: payload['productTitle'] } : {})
    })
    return
  }
  if (payload['type'] === 'result') {
    const id = String(payload['id'] ?? '')
    session.timedOutCommands.delete(id)
    const pending = session.pending.get(id)
    if (!pending) return
    session.pending.delete(id)
    if (
      payload['ok'] === true ||
      (payload['ok'] === false && payload['submissionAttempted'] === false &&
        payload['classification'] === 'CREATOR_SPOKEN_EFFICACY_REVIEW') ||
      (payload['isolated'] === true && [
        'PUBLISH_VERIFY_OTHER_ROW_ISOLATED',
        'CREATOR_COVER_REQUIRED_ISOLATED'
      ].includes(String(payload['classification'] ?? '')))
    ) pending.resolve(payload)
    else pending.reject(bridgeCommandError(payload))
  }
}

async function startBridge(profilePath: string, port: number): Promise<BridgeSession> {
  const scriptPath = join(getEngineDir(), 'browser_cdp.py')
  if (!existsSync(scriptPath)) throw new Error(`CDP 桥接脚本不存在：${scriptPath}`)
  rememberWindowForBudget(profilePath)
  const child = spawn(getPythonPath(), [scriptPath, 'watch', '--profile', profilePath], {
    cwd: getEngineDir(),
    windowsHide: true,
    stdio: 'pipe',
    env: getPythonSpawnEnvironment({
      TOUGUANG_DATA_DIR: getClientPaths().dataDir,
      TOUGUANG_DOWNLOADS_DIR: getClientPaths().downloadsDir
    })
  })
  const session: BridgeSession = {
    profilePath,
    port,
    child,
    pending: new Map(),
    timedOutCommands: new Set(),
    ready: false,
    sequence: 0,
    stderrTail: ''
  }
  let readySettled = false
  let readyResolve!: (value: BridgeSession) => void
  let readyReject!: (error: Error) => void
  const readyPromise = new Promise<BridgeSession>((resolvePromise, rejectPromise) => {
    readyResolve = (value) => { readySettled = true; resolvePromise(value) }
    readyReject = (error) => { readySettled = true; rejectPromise(error) }
  })
  const readyTimer = setTimeout(() => readyReject(new Error('连接 Chrome CDP 超时，请确认 profile 目录可用。')), 20_000)
  createInterface({ input: child.stdout }).on('line', (line) => {
    parseBridgeLine(line, session, readyResolve, readyReject)
  })
  child.stderr.on('data', (chunk: Buffer) => {
    session.stderrTail = `${session.stderrTail}${chunk.toString('utf-8')}`.slice(-3000)
  })
  child.on('error', (error) => {
    if (!readySettled) readyReject(new Error(`无法启动 Playwright 桥接进程：${error.message}`))
  })
  child.on('exit', (code) => {
    const finish = (): void => {
      const error = new Error(`Playwright 桥接已退出（${code ?? '未知退出码'}）${session.stderrTail ? `：${session.stderrTail.trim().slice(-500)}` : ''}`)
      if (!readySettled) readyReject(error)
      for (const pending of session.pending.values()) pending.reject(error)
      session.pending.clear()
      if (bridgeSessions.get(canonicalProfilePath(profilePath)) === session) {
        bridgeSessions.delete(canonicalProfilePath(profilePath))
      }
    }
    if (session.stoppingSelection) child.once('close', finish)
    else finish()
  })
  try {
    return await readyPromise
  } catch (error) {
    // CDP 握手超时或失败时，不能把失效的桥接进程留在后台占用 profile。
    terminateBridgeProcessTree(child)
    throw error
  } finally {
    clearTimeout(readyTimer)
  }
}

function isCdpConnectionRefusedError(error: unknown): boolean {
  const message = (error instanceof Error ? error.message : String(error)).toLowerCase()
  return message.includes('econnrefused') && message.includes('127.0.0.1')
}

async function createSession(profilePath: string, productVideoLaunch?: ProductVideoLaunch): Promise<BridgeSession> {
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const port = await launchChrome(profilePath, productVideoLaunch)
    try {
      return await startBridge(profilePath, port)
    } catch (error) {
      if (attempt > 0 || !isCdpConnectionRefusedError(error)) throw error
      // Chrome 启动期间 DevToolsActivePort 可能刚可读、但调试端口尚未稳定；
      // 仅对明确的本机连接拒绝重建一次桥接，不重放任何业务操作。
      await new Promise((resolvePromise) => setTimeout(resolvePromise, 400))
    }
  }
  throw new Error('Chrome CDP 连接未能建立，请从客户端重新打开账号浏览器。')
}

function retireSession(profilePath: string, session: BridgeSession): void {
  const key = canonicalProfilePath(profilePath)
  session.ready = false
  if (completedPublishCleanup.get(key)?.session === session) completedPublishCleanup.delete(key)
  if (bridgeSessions.get(key) === session) bridgeSessions.delete(key)
  try {
    session.child.stdin.end()
  } catch {
    try {
      session.child.kill()
    } catch {
      /* 桥接进程已经退出。 */
    }
  }
}

function isBrowserDisconnectedError(error: unknown): boolean {
  const message = (error instanceof Error ? error.message : String(error)).toLowerCase()
  return [
    'target page, context or browser has been closed',
    'target closed',
    'browser has been closed',
    'browser closed',
    'browser disconnected',
    'connection closed',
    'cdp session closed',
    'playwright 桥接已退出'
  ].some((marker) => message.includes(marker))
}

/** 只在候选快照能按商品 ID 恢复时，才允许断线后重跑有副作用的选品命令。 */
export function prepareManagedBrowserRetry(
  action: string,
  data: Record<string, unknown>
): Record<string, unknown> | null {
  if (action === 'prepare-douyin-publish' || action === 'submit-douyin-publish') return null
  if (action !== 'run-selection' || data['previewOnly'] === true) return data
  const candidates = data['candidateSnapshot']
  const indexes = data['selectedIndexes']
  if (!Array.isArray(candidates) || !Array.isArray(indexes) || indexes.length === 0) return null
  const selectedIndexes = indexes.filter((value): value is number => Number.isInteger(value) && value >= 0)
  if (selectedIndexes.length !== indexes.length) return null
  const candidateIds = new Set(candidates.flatMap((candidate) =>
    candidate && typeof candidate === 'object' && Number.isInteger(candidate['cardIndex']) &&
      typeof candidate['productId'] === 'string' && candidate['productId']
      ? [candidate['cardIndex'] as number]
      : []
  ))
  if (!selectedIndexes.every((index) => candidateIds.has(index))) return null
  // browser_cdp.py 收到此标记后会重应用筛选、按商品 ID 重新取候选并映射卡片，
  // 再检查百应当前加车状态，避免使用过期 cardIndex 或重复点击加车。
  return { ...data, refreshCandidatesById: true }
}

/** Windows 上结束桥接 Python 及其子进程；托管 Chrome 是独立进程，不会被连带关闭。 */
export function bridgeProcessTreeTermination(
  platform: string,
  pid: number | undefined
): { command: string; args: string[] } | null {
  if (platform !== 'win32' || !pid || !Number.isInteger(pid) || pid < 1) return null
  return { command: 'taskkill', args: ['/pid', String(pid), '/T', '/F'] }
}

function terminateBridgeProcessTree(child: ChildProcessWithoutNullStreams): void {
  if (child.exitCode !== null) return
  const termination = bridgeProcessTreeTermination(process.platform, child.pid)
  if (!termination) {
    child.kill('SIGTERM')
    return
  }
  const killer = spawn(termination.command, termination.args, { windowsHide: true, stdio: 'ignore' })
  killer.on('error', () => {
    try {
      child.kill('SIGTERM')
    } catch {
      /* 进程已退出。 */
    }
  })
  killer.unref()
}

function stopTimedOutSelectionBridge(session: BridgeSession): Promise<boolean> {
  session.stoppingSelection = true
  return new Promise((resolvePromise) => {
    const onClose = (): void => {
      clearTimeout(timer)
      resolvePromise(true)
    }
    const timer = setTimeout(() => {
      session.child.removeListener('close', onClose)
      resolvePromise(false)
    }, 10_000)
    // close also waits for stdout, including checkpoints written before the bridge exited.
    session.child.once('close', onClose)
    terminateBridgeProcessTree(session.child)
  })
}

async function getSession(
  profilePath: string, existingTarget?: BrowserCloseTarget, productVideoLaunch?: ProductVideoLaunch
): Promise<BridgeSession> {
  const key = canonicalProfilePath(profilePath)
  const recycle = closingBrowserProfiles.get(key)
  if (recycle?.recycle) {
    await recycle.operation.catch(() => undefined)
    return getSession(profilePath, existingTarget, productVideoLaunch)
  }
  if (closingBrowserProfiles.has(key)) throw new Error('该账号的专属浏览器正在关闭，请稍后再使用。')
  const existing = bridgeSessions.get(key)
  if (existing?.stoppingSelection) throw new Error('仍在等待超时的选品桥接退出，暂不使用该浏览器。')
  if (existing && existing.ready && existing.child.exitCode === null) {
    const activePort = await readActivePort(profilePath)
    if (closingBrowserProfiles.get(key)?.recycle) return getSession(profilePath, existingTarget, productVideoLaunch)
    if (closingBrowserProfiles.has(key)) throw new Error('该账号的专属浏览器正在关闭，请稍后再使用。')
    if (existing.stoppingSelection) throw new Error('仍在等待超时的选品桥接退出，暂不使用该浏览器。')
    if (activePort === existing.port) return existing
    // Chrome 被人工关闭后，桥接进程可能仍存活，但其中的 BrowserContext 已失效。
    retireSession(profilePath, existing)
  }
  let creation = creatingSessions.get(key)
  if (!creation) {
    creation = existingTarget ? startBridge(profilePath, existingTarget.port) : createSession(profilePath, productVideoLaunch)
    creatingSessions.set(key, creation)
  }
  try {
    const session = await creation
    bridgeSessions.set(key, session)
    return session
  } finally {
    if (creatingSessions.get(key) === creation) creatingSessions.delete(key)
  }
}

async function sendManagedCommand(
  profilePath: string,
  action: string,
  data: Record<string, unknown> = {},
  onProgress?: (progress: ManagedBrowserProgress) => void
): Promise<{ session: BridgeSession; result: Record<string, unknown> }> {
  let lastError: unknown
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const session = await getSession(profilePath)
    try {
      const result = await sendBridgeCommand(session, action, data, onProgress)
      return { session, result }
    } catch (error) {
      lastError = error
      if (error instanceof ReadOnlySelectionTimeoutAfterBridgeExit) {
        if (attempt > 0) throw error
        console.warn(error.message)
        onProgress?.({ stage: '重连只读采集', message: '旧桥接已退出，按本轮原条件重试一次。', indeterminate: true })
        continue
      }
      const disconnected = isBrowserDisconnectedError(error)
      if (!disconnected) throw error
      // 断线后桥接上下文已不可信；先释放旧连接，避免后续命令继续复用失效会话。
      retireSession(profilePath, session)
      const retryData = prepareManagedBrowserRetry(action, data)
      if (!retryData) {
        if (action === 'prepare-douyin-publish') {
          throw new Error(
            `抖音创作者中心上传准备期间 Chrome/CDP 连接中断；为避免重复上传或重复创建草稿，本次未自动重放。` +
            `请检查创作者中心当前页面后再处理。原始错误：${error instanceof Error ? error.message : String(error)}`
          )
        }
        if (action === 'submit-douyin-publish') {
          throw new Error(
            `抖音最终发布期间 Chrome/CDP 连接中断，发布结果不确定；为避免重复发布，本次未自动重放。` +
            `请检查创作者中心后再处理。原始错误：${error instanceof Error ? error.message : String(error)}`
          )
        }
        throw new Error(
          `百应执行期间 Chrome/CDP 连接中断，且没有完整候选商品 ID 检查点，无法安全自动恢复；` +
          `为避免重复加车，本次未重放。当前批次检查点已保留。原始错误：${error instanceof Error ? error.message : String(error)}`
        )
      }
      if (attempt > 0) {
        if (action === 'run-selection' && data['previewOnly'] !== true) {
          throw new Error(
            `百应已按商品 ID 自动恢复一次，但 Chrome/CDP 再次中断；为避免重复加车，已停止继续重放并保留当前批次。` +
            `原始错误：${error instanceof Error ? error.message : String(error)}`
          )
        }
        throw error
      }
      data = retryData
      // 只读命令与带商品 ID 检查点的选品任务可安全重连；后者强制刷新并按 ID 恢复。
    }
  }
  throw lastError instanceof Error ? lastError : new Error(String(lastError))
}

function sendBridgeCommand(
  session: BridgeSession,
  action: string,
  data: Record<string, unknown> = {},
  onProgress?: (progress: ManagedBrowserProgress) => void,
  closingOperation?: Promise<boolean>
): Promise<Record<string, unknown>> {
  if (session.stoppingSelection) return Promise.reject(new Error('仍在等待超时的选品桥接退出，暂不使用该浏览器。'))
  const closing = closingBrowserProfiles.get(canonicalProfilePath(session.profilePath))
  if (closing && (action !== 'close-browser' || closing.operation !== closingOperation)) {
    return Promise.reject(new Error('该账号的专属浏览器正在关闭，请稍后再使用。'))
  }
  const id = `cdp-${++bridgeSequence}`
  const settings = data['settings'] as Record<string, unknown> | undefined
  const readOnlySelection = action === 'run-selection' && data['previewOnly'] === true
  // 只读采集超时需要结束旧桥接。采集期间不让其他命令共用该桥接。
  if ((readOnlySelection && (session.pending.size > 0 || session.timedOutCommands.size > 0)) ||
      [...session.pending.values()].some((pending) => pending.readOnlySelection)) {
    return Promise.reject(new Error('账号浏览器正在执行其他任务，暂未发送新命令。'))
  }
  const poolSelection = action === 'run-selection' && data['previewOnly'] !== true &&
    data['recoverExistingCart'] !== true && settings?._poolConsumerOnly === true && settings?._visibleSourcesOnly === true
  const selectedIndexes = new Set(poolSelection && Array.isArray(data['selectedIndexes']) ? data['selectedIndexes'] : [])
  const selectedProducts = new Map<string, Record<string, unknown>>()
  if (poolSelection && Array.isArray(data['candidateSnapshot'])) {
    for (const row of data['candidateSnapshot']) {
      if (row && typeof row === 'object' && selectedIndexes.has(row.cardIndex) && typeof row.productId === 'string') {
        selectedProducts.set(row.productId, row)
      }
    }
  }
  return new Promise((resolvePromise, rejectPromise) => {
    const timeoutMs = action === 'run-selection' || action === 'prepare-douyin-publish' || action === 'submit-douyin-publish' || (action === 'inspect-selection' && data['includeCategoryTree'] === true)
      ? 10 * 60_000
      : action === 'inspect-product-video-browser' ? 1_500 : 60_000
    const started = new Set<string>()
    const attempted = new Set<string>()
    const results = new Map<string, Record<string, unknown>>()
    let checkpointReady = false
    let stopping = false
    const commandStartedAt = Date.now()
    let phaseStartedAt = commandStartedAt
    let currentPhase = '等待桥接开始采集'
    let loginPhase = '等待桥接执行登录检查'
    const completedPhases: string[] = []
    const formatPhase = (phase: string, startedAt: number, endedAt: number): string =>
      `${phase} ${Math.max(0, Math.round((endedAt - startedAt) / 1000))} 秒`
    const reportReadOnlyProgress = (progress: ManagedBrowserProgress): void => {
      if (stopping) return
      // 仅保存引擎阶段名和数值，不落盘页面地址、商品或原始响应。
      const stage = progress.stage.replace(/\s+/g, ' ').trim().slice(0, 48)
      if (stage && stage !== currentPhase) {
        const now = Date.now()
        completedPhases.push(formatPhase(currentPhase, phaseStartedAt, now))
        if (completedPhases.length > 5) completedPhases.shift()
        currentPhase = stage
        phaseStartedAt = now
      }
      onProgress?.(progress)
    }
    let timer: ReturnType<typeof setTimeout>
    const renewTimeout = (duration: number): void => {
      if (stopping) return
      clearTimeout(timer)
      timer = setTimeout(onTimeout, duration)
    }
    const onTimeout = (): void => {
      const error = new Error(`Chrome 操作超时（${action}）${action === 'check-account-logins' ? `；最后阶段：${loginPhase}` : ''}`)
      if (readOnlySelection) {
        stopping = true
        const now = Date.now()
        const current = formatPhase(currentPhase, phaseStartedAt, now)
        const history = completedPhases.length ? `；此前阶段：${completedPhases.join('、')}` : ''
        const detail = `百应只读采集超时（共 ${Math.round((now - commandStartedAt) / 1000)} 秒）；最后阶段：${current}${history}`
        void stopTimedOutSelectionBridge(session).then((stopped) => {
          if (!stopped) {
            rejectPromise(new Error(`${detail}；尚未确认旧桥接退出，已停止向该桥接发送请求。`))
            return
          }
          rejectPromise(new ReadOnlySelectionTimeoutAfterBridgeExit(`${detail}；旧桥接已退出。`))
        }, rejectPromise)
        return
      }
      if (!poolSelection) {
        session.pending.delete(id)
        session.timedOutCommands.add(id)
        rejectPromise(error)
        return
      }
      // Keep the command pending until it exits. A second command on the same bridge may have side effects.
      if (session.pending.size !== 1) {
        rejectPromise(new Error(`${error.message}；浏览器还有其他请求，尚未确认选品已停止`))
        return
      }
      stopping = true
      void stopTimedOutSelectionBridge(session).then((stopped) => {
        if (!stopped || !checkpointReady) {
          rejectPromise(new Error(`${error.message}；${stopped ? '桥接已退出，缺少逐商品检查点' : '尚未确认选品桥接退出'}`))
          return
        }
        const untouched: string[] = []
        for (const [productId, row] of selectedProducts) {
          if (results.has(productId)) continue
          if (attempted.has(productId) || row.cartAttempted === true) {
            results.set(productId, {
              productId, commodityId: row.commodityId, title: row.title,
              cartAdded: false, cartAttempted: true,
              status: '加车操作超时；当前商品结果未确认，已保留占用。'
            })
          } else {
            untouched.push(productId)
          }
        }
        resolvePromise({
          ok: true, poolConsumerTimedOut: true, completed: [...results.values()],
          preCartUntouchedProductIds: untouched, analysisAttemptedCount: started.size
        })
      }, rejectPromise)
    }
    timer = setTimeout(onTimeout, timeoutMs)
    session.pending.set(id, {
      resolve: (value) => {
        clearTimeout(timer)
        if (!stopping) resolvePromise(value)
      },
      reject: (error) => {
        clearTimeout(timer)
        if (!stopping) rejectPromise(error)
      },
      readOnlySelection,
      onProgress: action === 'check-account-logins' ? (progress) => {
        loginPhase = progress.stage.replace(/\s+/g, ' ').trim().slice(0, 48)
        console.info(`[登录预检] ${basename(session.profilePath)} ${loginPhase}`)
        onProgress?.(progress)
      } : readOnlySelection ? reportReadOnlyProgress : onProgress,
      onSelectionCheckpoint: poolSelection ? (payload) => {
        if (payload['phase'] === 'ready') {
          checkpointReady = true
          return
        }
        const productId = payload['productId']
        if (!checkpointReady || typeof productId !== 'string' || !selectedProducts.has(productId)) return
        if (payload['phase'] === 'started' && !started.has(productId)) {
          started.add(productId)
          // The direct detail path has separate navigation and response limits.
          renewTimeout(2 * 60_000)
        } else if (payload['phase'] === 'attempting' && !attempted.has(productId)) {
          attempted.add(productId)
          renewTimeout(timeoutMs)
        } else if (payload['phase'] === 'confirmed' || payload['phase'] === 'finished') {
          const item = payload['item'] as Record<string, unknown> | undefined
          if (item?.productId === productId && (results.get(productId)?.cartAdded !== true || item.cartAdded === true)) {
            const cartAttempted = attempted.has(productId)
            results.set(productId, cartAttempted ? { ...item, cartAttempted: true } : item)
            if (item.cartAdded === true) {
              onProgress?.({ stage: '加车回读已确认', productId,
                message: `商品 ${productId} 已在当前账号选品车回读确认` })
            }
          }
          if (payload['phase'] === 'finished') renewTimeout(60_000)
        }
      } : undefined
    })
    try {
      session.child.stdin.write(`${JSON.stringify({ id, action, ...data })}\n`)
    } catch (error) {
      clearTimeout(timer)
      session.pending.delete(id)
      rejectPromise(new Error(`无法向 Chrome 桥接发送命令：${String(error)}`))
    }
  })
}

/** 向指定托管 Chrome profile 发送白名单百应页面命令。 */
export async function commandManagedBrowser(
  action: 'open' | 'inspect-selection' | 'run-selection' | 'check-account-logins' | 'prepare-douyin-publish' | 'submit-douyin-publish' | 'open-douyin-creator',
  data: Record<string, unknown>,
  options: OpenManagedBrowserOptions,
  onProgress?: (progress: ManagedBrowserProgress) => void
): Promise<Record<string, unknown>> {
  const profilePath = resolveProfilePath(options)
  registerBaiyingAccount(options, profilePath)
  if (action === 'check-account-logins') {
    return withAccountPageOperation(profilePath, async () => {
      const { result } = await sendManagedCommand(profilePath, action, data, onProgress)
      return result
    })
  }
  try {
    const command = action === 'prepare-douyin-publish' || action === 'submit-douyin-publish'
      ? { ...data, localDownloadDir: getDownloadDir() }
      : data
    const { result } = await sendManagedCommand(profilePath, action, command, onProgress)
    return result
  } catch (error) {
    const bridgeResult = error && typeof error === 'object' &&
      'bridgeResult' in error && error.bridgeResult && typeof error.bridgeResult === 'object'
      ? error.bridgeResult as Record<string, unknown>
      : null
    const retryReason = String(bridgeResult?.retryReason ?? '')
    const safeFreshPageRetry = action === 'submit-douyin-publish' &&
      bridgeResult?.ok === false &&
      bridgeResult?.retryOnFreshPage === true &&
      bridgeResult?.submissionAttempted === false &&
      ['CREATOR_VIDEO_IDENTITY_UNKNOWN', 'CREATOR_POST_MISSING', 'CREATOR_LAYOUT_BLOCKED'].includes(retryReason)
    if (safeFreshPageRetry && bridgeResult) {
      return { ...bridgeResult }
    }
    throw error
  }
}

function readBrowserCloseTarget(profilePath: string): BrowserCloseTarget | null {
  let content: string
  try {
    content = readFileSync(join(profilePath, 'DevToolsActivePort'), 'utf-8')
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null
    throw error
  }
  const [rawPort, browserPath] = content.trim().split(/\r?\n/)
  const port = Number(rawPort)
  if (!Number.isInteger(port) || port < 1 || port > 65535 || !/^\/devtools\/browser\/[\da-f-]+$/i.test(browserPath ?? '')) {
    throw new Error('无法核对账号浏览器的调试记录，已保留当前窗口。')
  }
  return { port, browserPath }
}

async function probeBrowserCloseTarget(profilePath: string, target: BrowserCloseTarget): Promise<string | null> {
  const response = await fetch(`http://127.0.0.1:${target.port}/json/version`, {
    signal: AbortSignal.timeout(1200)
  }).catch((error: unknown) => {
    // 端口明确停止监听表示旧会话已退出。超时或异常响应时仍需核查。
    if (error instanceof Error && (error.cause as NodeJS.ErrnoException | undefined)?.code === 'ECONNREFUSED') return null
    throw error
  })
  const current = readBrowserCloseTarget(profilePath)
  if (current && (target.port !== current.port || target.browserPath !== current.browserPath)) {
    throw new Error('账号浏览器会话已变化，无法确认原窗口已关闭。')
  }
  if (response === null) return null
  if (!response.ok) throw new Error(`账号浏览器调试端口返回 HTTP ${response.status}，无法确认关闭结果。`)
  const payload = await response.json() as { webSocketDebuggerUrl?: unknown }
  const socketUrl = `ws://127.0.0.1:${target.port}${target.browserPath}`
  if (!current || payload.webSocketDebuggerUrl !== socketUrl) {
    throw new Error('账号浏览器会话已变化，无法确认原窗口已关闭。')
  }
  return socketUrl
}

function requestBrowserClose(socketUrl: string): Promise<void> {
  return new Promise((resolvePromise, rejectPromise) => {
    const socket = new WebSocket(socketUrl)
    let sent = false
    let settled = false
    const timeout = setTimeout(() => finish(new Error('等待 Chrome 关闭命令回执超时。')), 2500)
    function finish(error?: Error): void {
      if (settled) return
      settled = true
      clearTimeout(timeout)
      if (socket.readyState < WebSocket.CLOSING) socket.close()
      if (error) rejectPromise(error)
      else resolvePromise()
    }
    socket.addEventListener('open', () => {
      try {
        socket.send(JSON.stringify({ id: 1, method: 'Browser.close' }))
        sent = true
      } catch (error) {
        finish(error instanceof Error ? error : new Error(String(error)))
      }
    }, { once: true })
    socket.addEventListener('message', (event) => {
      if (typeof event.data !== 'string') return
      try {
        const reply = JSON.parse(event.data) as { id?: number; error?: unknown }
        if (reply?.id === 1) finish(reply.error ? new Error('Chrome 拒绝了关闭命令。') : undefined)
      } catch {
        // 继续等待本次关闭命令的回执。
      }
    })
    socket.addEventListener('close', () => finish(sent ? undefined : new Error('Chrome 调试连接在关闭命令发送前断开。')), { once: true })
    socket.addEventListener('error', () => finish(new Error('Chrome 调试连接失败。')), { once: true })
  })
}

async function closeBrowserWithRetry(profilePath: string, target: BrowserCloseTarget): Promise<void> {
  let lastError: unknown
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      const socketUrl = await probeBrowserCloseTarget(profilePath, target)
      if (socketUrl === null) return
      await requestBrowserClose(socketUrl)
      const deadline = Date.now() + 6_000
      while (Date.now() < deadline) {
        if (await probeBrowserCloseTarget(profilePath, target) === null) return
        await new Promise((resolvePromise) => setTimeout(resolvePromise, 250))
      }
      lastError = new Error('Chrome 收到关闭命令后仍保持运行。')
    } catch (error) {
      lastError = error
    }
  }
  if (await probeBrowserCloseTarget(profilePath, target).catch(() => undefined) === null) return
  throw new Error(`重试后仍未确认账号浏览器关闭：${lastError instanceof Error ? lastError.message : String(lastError)}`)
}

/** 在已核对的浏览器会话上请求正常关闭，无需创建新的 Playwright 桥接。 */
async function closeManagedBrowserProfile(
  options: OpenManagedBrowserOptions,
  allowClientOpenedProfile: boolean
): Promise<boolean | 'download_active'> {
  const profilePath = resolveProfilePath(options, false)
  const key = canonicalProfilePath(profilePath)
  if (productVideoProfiles.has(key)) {
    if (allowClientOpenedProfile) {
      if (!deferredProductVideoClose.has(key)) {
        console.info(`[浏览器回收] ${options.profileKey} 正在查询商品视频，暂时保留窗口`)
      }
      deferredProductVideoClose.add(key)
    }
    return 'download_active'
  }
  if (!allowClientOpenedProfile && (!automationLaunchedProfiles.has(key) || userOpenedProfiles.has(key))) return false
  const closing = closingBrowserProfiles.get(key)
  if (closing) return closing.operation
  const existing = bridgeSessions.get(key)
  if (creatingSessions.has(key) || existing?.pending.size || existing?.stoppingSelection) {
    throw new Error('账号浏览器仍有执行中的操作，暂不关闭。')
  }

  const target = readBrowserCloseTarget(profilePath)
  const operation = (async () => {
    if (target) await closeBrowserWithRetry(profilePath, target)
    automationLaunchedProfiles.delete(key)
    automationLaunchTargets.delete(key)
    userOpenedProfiles.delete(key)
    if (existing) retireSession(profilePath, existing)
    return true
  })()
  closingBrowserProfiles.set(key, { operation })
  try {
    return await operation
  } finally {
    closingBrowserProfiles.delete(key)
  }
}

/** 只关闭客户端管理的账号专属 Chrome；保留 profile、Cookie 和登录态。 */
export async function closeManagedAccountBrowser(options: OpenManagedBrowserOptions): Promise<boolean | 'download_active'> {
  return closeManagedBrowserProfile(options, true)
}

/** 仅关闭本客户端自动启动的 Chrome；供单次自动化命令做轻量清理。 */
export async function closeAutomationLaunchedBrowser(options: OpenManagedBrowserOptions): Promise<boolean> {
  return await closeManagedBrowserProfile(options, false) === true
}

async function recycleCollectorWindow(session: BridgeSession): Promise<boolean> {
  const profilePath = session.profilePath
  const key = canonicalProfilePath(profilePath)
  if (!automationLaunchedProfiles.has(key) || userOpenedProfiles.has(key) || productVideoProfiles.has(key) ||
      creatingSessions.has(key) || closingBrowserProfiles.has(key) || bridgeSessions.get(key) !== session ||
      !session.ready || session.pending.size || session.timedOutCommands.size || session.stoppingSelection) return false

  const operation = (async () => {
    const result = await sendBridgeCommand(session, 'close-browser', { onlyLaunchPage: true })
    if (result['browserClosed'] !== true) return false
    if (!await waitForBrowserClosed(profilePath)) throw new Error('Chrome 收到关闭命令后仍保持连接')
    automationLaunchedProfiles.delete(key)
    automationLaunchTargets.delete(key)
    retireSession(profilePath, session)
    return true
  })()
  closingBrowserProfiles.set(key, { operation, recycle: true })
  try {
    return await operation
  } finally {
    closingBrowserProfiles.delete(key)
  }
}

/** 批次/下载结束后回收：仅关本客户端自动启动且已空闲的账号浏览器；用户打开、登录/验证码页、选品进行中与千川窗口不关。 */
export async function recycleIdleAutomationBrowsers(): Promise<{ closed: number; skipped: number; failed: number }> {
  let closed = 0
  let skipped = 0
  let failed = 0
  for (const profilePath of [...automationLaunchedProfiles]) {
    const session = bridgeSessions.get(canonicalProfilePath(profilePath))
    try {
      if (session && await recycleCollectorWindow(session)) {
        closed += 1
      } else {
        skipped += 1
      }
    } catch (error) {
      failed += 1
      console.warn('[浏览器回收] 空闲账号窗口回收失败：' + (error instanceof Error ? error.message : String(error)))
    }
  }
  return { closed, skipped, failed }
}

/** 回执已落盘后申请收尾；不重新启动浏览器或为旧窗口扩大归属权限。 */
export async function recycleCompletedPublishBrowser(
  options: OpenManagedBrowserOptions,
  task: { accountId: number; queueId: number; productId: string }
): Promise<boolean> {
  try {
    if (options.profileKey !== `account-${task.accountId}` || !Number.isInteger(task.queueId) ||
        task.queueId < 1 || [38, 39].includes(task.queueId)) return false
    const key = canonicalProfilePath(resolveProfilePath(options, false))
    const session = bridgeSessions.get(key)
    const launch = automationLaunchTargets.get(key)
    if (!session || !launch || !automationLaunchedProfiles.has(key) || userOpenedProfiles.has(key)) return false
    completedPublishCleanup.set(key, { options: { ...options }, task: { ...task }, session, launch })
    return await retryCompletedPublishCleanup(key)
  } catch (error) {
    console.warn(`[发布回收] ${options.profileKey} 已保留：${error instanceof Error ? error.message : String(error)}`)
    return false
  }
}

async function retryCompletedPublishCleanup(key: string): Promise<boolean> {
  const request = completedPublishCleanup.get(key)
  if (!request) return false
  const { session, launch, options, task } = request
  const owned = (): boolean => bridgeSessions.get(key) === session &&
    automationLaunchTargets.get(key) === launch && automationLaunchedProfiles.has(key) &&
    !userOpenedProfiles.has(key)
  const busy = (): boolean => productVideoProfiles.has(key) || creatingSessions.has(key) ||
    !session.ready || session.pending.size > 0 || session.timedOutCommands.size > 0 || Boolean(session.stoppingSelection)
  if (!owned()) { completedPublishCleanup.delete(key); return false }
  if (busy() || closingBrowserProfiles.has(key)) return false
  const operation: Promise<boolean> = Promise.resolve().then(async () => {
    const current = readBrowserCloseTarget(session.profilePath)
    if (!owned() || busy() || !current || current.port !== launch.target.port ||
        current.browserPath !== launch.target.browserPath || session.port !== current.port) return false
    if (await probeBrowserCloseTarget(session.profilePath, launch.target) === null) return false
    if (!owned() || busy()) return false
    const result = await sendBridgeCommand(session, 'close-browser', {
      completedPublish: task, databasePath: getClientPaths().databasePath, browserProcessId: launch.pid
    }, undefined, operation)
    if (result['browserClosed'] !== true) {
      if (result['pageClosed'] === true) completedPublishCleanup.delete(key)
      console.info(`[发布回收] ${options.profileKey} 保留窗口：${String(result['reason'] ?? '未确认可回收')}`)
      return false
    }
    if (!await waitForBrowserClosed(session.profilePath, 6_000, launch.target)) throw new Error('原账号浏览器尚未确认退出')
    automationLaunchedProfiles.delete(key)
    automationLaunchTargets.delete(key)
    retireSession(session.profilePath, session)
    console.info(`[发布回收] ${options.profileKey} 已确认退出；队列 #${task.queueId}`)
    return true
  })
  closingBrowserProfiles.set(key, { operation })
  try {
    return await operation
  } catch (error) {
    console.warn(`[发布回收] ${options.profileKey} 已保留：${error instanceof Error ? error.message : String(error)}`)
    return false
  } finally {
    if (closingBrowserProfiles.get(key)?.operation === operation) closingBrowserProfiles.delete(key)
  }
}

/** 后台采集只借用 Chrome 连接；本次启动且用户未手动打开时，采集结束后回收（含 chrome://newtab/）。 */
export async function withManagedCollectorBrowser<T>(
  options: OpenManagedBrowserOptions, work: () => Promise<T>
): Promise<T> {
  const profilePath = resolveProfilePath(options, false)
  if (await readActivePort(profilePath) !== null) return work()

  const key = canonicalProfilePath(profilePath)
  if (!existsSync(join(profilePath, 'Default')) && !existsSync(join(profilePath, 'Local State'))) {
    throw new Error('还没有该账号的百应浏览器资料，请先从账号管理登录')
  }
  const launchedForCollector = !creatingSessions.has(key) && !userOpenedProfiles.has(key)
  const session = await getSession(profilePath)
  try {
    return await work()
  } finally {
    if (launchedForCollector) {
      try {
        await recycleCollectorWindow(session)
      } catch (error) {
        console.warn(`[百应素材] 采集浏览器回收失败：${error instanceof Error ? error.message : String(error)}`)
      }
    }
  }
}

export class ProductVideoBrowserExitError extends Error {
  constructor(message: string, readonly reason = 'exit_unconfirmed') {
    super(message)
  }
}

function productVideoBrowserIsBusy(key: string): boolean {
  const session = bridgeSessions.get(key)
  return creatingSessions.has(key) || closingBrowserProfiles.has(key) ||
    Boolean(session && (session.pending.size || session.timedOutCommands.size || session.stoppingSelection))
}

/** 只串行同账号登录检查和素材网页采集；文件下载不持有此锁。 */
async function withAccountPageOperation<T>(profilePath: string, work: () => Promise<T>): Promise<T> {
  if (accountPageOperationsDisposed) throw new Error('客户端正在退出，不再启动账号页面操作')
  const key = canonicalProfilePath(profilePath)
  const previous = accountPageOperations.get(key)
  let release!: () => void
  const current = new Promise<void>((resolvePromise) => { release = resolvePromise })
  accountPageOperations.set(key, current)
  try {
    if (previous) {
      console.info(`[账号浏览器] ${basename(profilePath)} 等待同账号页面操作结束`)
      await previous
    }
    // 外层已报告超时不代表引擎停止；等迟到回执、桥接退出或会话被替换后才发送下一条。
    let waitingReported = false
    while (true) {
      if (accountPageOperationsDisposed) throw new Error('客户端正在退出，已取消等待中的账号页面操作')
      const session = bridgeSessions.get(key)
      if (!session || session.child.exitCode !== null ||
          (!session.timedOutCommands.size && !session.stoppingSelection)) break
      if (!waitingReported) {
        console.info(`[账号浏览器] ${basename(profilePath)} 等待旧超时命令结束，尚未发送新命令`)
        waitingReported = true
      }
      await new Promise<void>((resolvePromise) => setTimeout(resolvePromise, 100))
    }
    return await work()
  } finally {
    release()
    if (accountPageOperations.get(key) === current) accountPageOperations.delete(key)
  }
}

async function waitForProductVideoBrowserExit(profilePath: string, target: BrowserCloseTarget, pid: number): Promise<void> {
  const deadline = Date.now() + 6_000
  while (Date.now() < deadline) {
    if (await probeBrowserCloseTarget(profilePath, target) === null) {
      try {
        process.kill(pid, 0) // 只探测进程是否还存在。
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code === 'ESRCH') return
        throw error
      }
    }
    await new Promise((resolvePromise) => setTimeout(resolvePromise, 250))
  }
  throw new Error('尚未确认原 Chrome 进程退出')
}

/** 两条商品视频查询共用整窗回收；自动下载仍可只读借用受保护的既有窗口。 */
export async function withProductVideoBrowser<T>(
  options: OpenManagedBrowserOptions, work: () => Promise<T>,
  report: (result: 'closed' | 'preserved' | 'unconfirmed', reason?: string, detail?: string) => void,
  mode: 'id' | 'cart' = 'id',
  recycleTarget?: BrowserCloseTarget
): Promise<T> {
  return withAccountPageOperation(resolveProfilePath(options, false), () =>
    runProductVideoBrowser(options, work, report, mode, recycleTarget))
}

async function runProductVideoBrowser<T>(
  options: OpenManagedBrowserOptions, work: () => Promise<T>,
  report: (result: 'closed' | 'preserved' | 'unconfirmed', reason?: string, detail?: string) => void,
  mode: 'id' | 'cart', recycleTarget?: BrowserCloseTarget
): Promise<T> {
  const profilePath = resolveProfilePath(options, false)
  const key = canonicalProfilePath(profilePath)
  if (!/^account-\d+$/.test(options.profileKey) || /^qianchuan(?:-|$)/i.test(basename(profilePath))) {
    throw new Error('该浏览器不是商品 ID 下载可使用的百应账号窗口')
  }
  if (productVideoProfiles.has(key)) {
    report('preserved', 'busy')
    throw new Error('该账号浏览器正在执行选品或其他任务，已保留')
  }
  productVideoProfiles.add(key)
  let busyBorrowTarget: BrowserCloseTarget | undefined
  try {
    if (productVideoBrowserIsBusy(key)) {
      report('preserved', 'busy')
      if (mode === 'cart' && !closingBrowserProfiles.has(key)) {
        const activePort = await readActivePort(profilePath)
        if (activePort !== null) {
          try {
            const candidate = readBrowserCloseTarget(profilePath)
            if (candidate?.port === activePort) busyBorrowTarget = candidate
          } catch {
            // 借用查询沿用原逻辑，未取得会话凭据则不做延后回收。
          }
          return await work()
        }
      }
      throw new Error('该账号浏览器正在执行选品或其他任务，已保留')
    }
    if (!existsSync(join(profilePath, 'Default')) && !existsSync(join(profilePath, 'Local State'))) {
      throw new Error('还没有该账号的百应浏览器资料，请先从账号管理登录')
    }
    const manualOpening = userOpenedProfiles.get(key)
    let session: BridgeSession
    let target: BrowserCloseTarget
    let ownership: Record<string, unknown>
    let launch: ProductVideoLaunch | undefined
    let borrowedAutomation: { target: BrowserCloseTarget; pid: number; marker: string } | undefined
    const accountId = Number(options.profileKey.slice('account-'.length))
    const accountCheck = { accountId, databasePath: getClientPaths().databasePath }
    try {
      const prior = readBrowserCloseTarget(profilePath)
      const borrowed = prior && await probeBrowserCloseTarget(profilePath, prior) !== null ? prior : undefined
      if (recycleTarget && (!borrowed || borrowed.port !== recycleTarget.port ||
          borrowed.browserPath !== recycleTarget.browserPath || userOpenedProfiles.has(key))) {
        report('preserved', 'process_mismatch')
        return await work()
      }
      if (productVideoBrowserIsBusy(key)) throw new Error('账号浏览器在核对期间开始执行其他任务')
      if (borrowed && !userOpenedProfiles.has(key)) {
        const recorded = automationLaunchTargets.get(key)
        if (recorded && (recorded.target.port !== borrowed.port || recorded.target.browserPath !== borrowed.browserPath)) {
          report('preserved', 'process_mismatch')
          throw new ProductVideoBrowserExitError('历史自动启动的 Chrome 调试身份已变化，已保留', 'process_mismatch')
        }
        if (recorded) {
          borrowedAutomation = recorded
        }
      }
      if (recycleTarget && !borrowedAutomation) {
        report('preserved', 'unknown')
        return await work()
      }
      if (!borrowed) {
        if (userOpenedProfiles.get(key) !== manualOpening) throw new Error('用户刚打开了账号浏览器，已保留')
        launch = { marker: `about:blank#touguang-product-video-${randomUUID()}` }
      }
      session = await getSession(profilePath, borrowed, launch)
      const current = readBrowserCloseTarget(profilePath)
      if (!current || current.port !== session.port || (borrowed && current.browserPath !== borrowed.browserPath)) {
        throw new Error('无法确认原浏览器会话')
      }
      target = current
      if (launch && (!launch.pid || !Number.isSafeInteger(launch.pid) || launch.pid <= 0)) {
        throw new Error('未取得本次启动的 Chrome 进程编号')
      }
      let attempts = 0
      do {
        if (await probeBrowserCloseTarget(profilePath, target) === null || bridgeSessions.get(key) !== session) {
          throw new Error('核对期间 Chrome 调试会话已退出或更换')
        }
        if (productVideoBrowserIsBusy(key) || (launch && userOpenedProfiles.get(key) !== manualOpening)) {
          throw new Error('核对期间账号浏览器已由用户或其他任务使用')
        }
        ownership = await sendBridgeCommand(session, 'inspect-product-video-browser',
          { ...accountCheck, ...(launch ? { startupMarker: launch.marker, expectedPid: launch.pid }
            : borrowedAutomation ? { knownAutomationMarker: borrowedAutomation.marker, knownAutomationPid: borrowedAutomation.pid } : {}) })
        attempts += 1
        if (!launch || ownership['reason'] !== 'startup_pending' || attempts === 4) break
        await new Promise((resolvePromise) => setTimeout(resolvePromise, 250))
      } while (true)
      if (await probeBrowserCloseTarget(profilePath, target) === null || bridgeSessions.get(key) !== session ||
          productVideoBrowserIsBusy(key) || (launch && userOpenedProfiles.get(key) !== manualOpening)) {
        throw new Error('归属返回后无法确认仍是原 Chrome 会话或原使用方')
      }
    } catch (error) {
      if (error instanceof ProductVideoBrowserExitError) {
        if (mode === 'cart' && error.reason === 'process_mismatch') return await work()
        throw error
      }
      throw new ProductVideoBrowserExitError(
        `无法确认商品 ID 下载浏览器的归属或退出：${error instanceof Error ? error.message : String(error)}`,
        'ownership_unconfirmed'
      )
    }
    const reason = ownership['reason']
    if (reason === 'protected_platform' || reason === 'login_preflight' || reason === 'busy') {
      report('preserved', reason)
      if (mode === 'cart') {
        if (reason === 'busy') busyBorrowTarget = target
        return await work()
      }
      if (launch) throw new ProductVideoBrowserExitError('本次启动出现受保护页面，已保留并停止', reason)
      throw new Error('该窗口用于千川、发布或登录预检，已保留')
    }
    const lease = ownership['lease']
    const pid = ownership['browserProcessId']
    if (!launch && userOpenedProfiles.has(key)) {
      report('preserved', 'user_opened')
      return await work()
    }
    if (reason === 'startup_pending' || reason === 'unknown' || reason === 'process_mismatch') {
      report('preserved', reason)
      if (mode === 'cart' && (reason === 'unknown' || reason === 'startup_pending' || (!launch && reason === 'process_mismatch'))) return await work()
      const message = reason === 'startup_pending' ? '短时复查后仍未看到唯一的本次启动页'
        : reason === 'process_mismatch' ? '调试会话与本次启动的 Chrome 进程不一致'
          : '无法确认账号浏览器页面归属'
      throw new ProductVideoBrowserExitError(`${message}，已保留并停止`, reason)
    }
    if (!launch && !borrowedAutomation) {
      report('preserved', 'unknown')
      return await work()
    }
    if (typeof lease !== 'string' || typeof pid !== 'number' || !Number.isSafeInteger(pid) || pid <= 0) {
      throw new ProductVideoBrowserExitError('未取得商品 ID 下载窗口的归属和进程编号', 'ownership_unconfirmed')
    }
    if (launch && pid !== launch.pid) {
      report('preserved', 'process_mismatch')
      throw new ProductVideoBrowserExitError('调试会话与本次启动的 Chrome 进程不一致，已保留并停止', 'process_mismatch')
    }
    if (borrowedAutomation && pid !== borrowedAutomation.pid) {
      report('preserved', 'process_mismatch')
      throw new ProductVideoBrowserExitError('调试会话与历史自动启动的 Chrome 进程不一致，已保留并停止', 'process_mismatch')
    }
    if (launch && manualOpening) userOpenedProfiles.delete(key)
    try {
      return await work()
    } finally {
      try {
        if (userOpenedProfiles.has(key) || productVideoBrowserIsBusy(key)) throw new Error('原窗口现由用户或其他任务使用，已保留')
        const connected = await probeBrowserCloseTarget(profilePath, target)
        if (userOpenedProfiles.has(key) || productVideoBrowserIsBusy(key)) throw new Error('原窗口现由用户或其他任务使用，已保留')
        if (connected !== null && bridgeSessions.get(key) !== session) throw new Error('原浏览器桥接已更换，已保留')
        const operation = (async () => {
          if (connected !== null) {
            // Chrome 正常关闭时桥接也可能先断开，以原进程退出为准。
            const closed = await sendBridgeCommand(session, 'close-product-video-browser', { lease }).catch(() => null)
            if (closed && closed['browserClosed'] !== true) {
              throw new Error(`窗口出现受保护或归属不明的页面，已保留：${String(closed['reason'] ?? 'unknown')}`)
            }
          }
          await waitForProductVideoBrowserExit(profilePath, target, pid)
          automationLaunchedProfiles.delete(key)
          automationLaunchTargets.delete(key)
          retireSession(profilePath, session)
          return true
        })()
        closingBrowserProfiles.set(key, { operation, recycle: true })
        try {
          await operation
          report('closed')
        } finally {
          closingBrowserProfiles.delete(key)
        }
      } catch (error) {
        report('unconfirmed', 'exit_unconfirmed', error instanceof Error ? error.message : String(error))
      }
    }
  } finally {
    const deferred = deferredProductVideoClose.delete(key)
    productVideoProfiles.delete(key)
    if (deferred && busyBorrowTarget && !recycleTarget && !productVideoBrowserIsBusy(key) && !userOpenedProfiles.has(key)) {
      // 仅重查本次借用的原会话；沿用下载的账户、页面、进程归属及退出核验，不重新启动 Chrome。
      try {
        // 已持有原账号的页面锁，延后回收不能再次排到自己后面。
        await runProductVideoBrowser(options, async () => undefined, report, 'cart', busyBorrowTarget)
      } catch (error) {
        report('unconfirmed', 'exit_unconfirmed', error instanceof Error ? error.message : String(error))
      }
    }
    await retryCompletedPublishCleanup(key)
  }
}

export async function checkManagedWebLogin(
  platform: 'baiying' | 'qianchuan',
  options: OpenManagedBrowserOptions
): Promise<ManagedWebLoginResult> {
  const browserBusy = (): boolean => creatingSessions.size > 0 ||
    [...bridgeSessions.values()].some((session) => session.pending.size > 0 || session.stoppingSelection)
  let temporaryBrowser = false
  try {
    const profilePath = resolveProfilePath(options, false)
    if (!existsSync(join(profilePath, 'Default')) && !existsSync(join(profilePath, 'Local State'))) {
      return { state: 'unknown', message: '还没有该账号的 Chrome 登录资料，请先从账号管理打开并登录。' }
    }
    const port = await readActivePort(profilePath)
    if (browserBusy()) return { state: 'unknown', message: '账号浏览器正在处理任务，请稍后检测。' }
    temporaryBrowser = port === null
    const session = await getSession(profilePath)
    temporaryBrowser ||= session.port !== port
    if (browserBusy()) return { state: 'unknown', message: '账号浏览器正在处理任务，请稍后检测。' }

    const result = await sendBridgeCommand(session, 'check-web-login', { platform })
    const state = result['state']
    const message = result['message']
    if (typeof message === 'string' &&
        (state === 'logged_in' || state === 'login_required' || state === 'verification_required' || state === 'unknown')) {
      return { state, message }
    }
    return { state: 'unknown', message: '未收到有效的网页登录检测结果，请重试。' }
  } catch (error) {
    const timedOut = error instanceof Error && /超时/.test(error.message)
    return {
      state: 'unknown',
      message: timedOut ? '网页登录检测超时，请稍后重试。' : '无法使用该账号的 Chrome 登录资料，请检查浏览器或网络。'
    }
  } finally {
    if (temporaryBrowser) await closeAutomationLaunchedBrowser(options).catch(() => false)
  }
}

export async function openManagedBrowser(
  url: string,
  options: OpenManagedBrowserOptions
): Promise<{ ok: boolean; url: string; external: true; profilePath?: string; port?: number; title?: string; error?: string }> {
  let manualKey: string | undefined
  try {
    const profilePath = resolveProfilePath(options)
    manualKey = canonicalProfilePath(profilePath)
    manualWindowRequests.add(manualKey)
    registerBaiyingAccount(options, profilePath)
    userOpenedProfiles.set(canonicalProfilePath(profilePath), Symbol())
    const { session, result } = await sendManagedCommand(profilePath, 'open', { url })
    return {
      ok: true,
      external: true,
      url: typeof result['url'] === 'string' ? result['url'] : url,
      title: typeof result['title'] === 'string' ? result['title'] : undefined,
      profilePath,
      port: session.port
    }
  } catch (error) {
    return { ok: false, external: true, url, error: error instanceof Error ? error.message : String(error) }
  } finally { if (manualKey) manualWindowRequests.delete(manualKey) }
}

export async function openAccountUrl(url: string, options: OpenManagedBrowserOptions): Promise<void> {
  const profilePath = resolveProfilePath(options)
  registerBaiyingAccount(options, profilePath)
  userOpenedProfiles.set(canonicalProfilePath(profilePath), Symbol())
  const key = canonicalProfilePath(profilePath)
  manualWindowRequests.add(key)
  try {
    const session = await getSession(profilePath)
    await sendBridgeCommand(session, 'open-account-url', { url })
  } finally { manualWindowRequests.delete(key) }
}

/** 在客户端专属、持久的 Chrome 用户资料中新开 OAuth 窗口。 */
export function openQianchuanOAuthInPersistentProfile(url: string): Promise<{ ok: boolean; url: string; profilePath: string }> {
  const parsed = new URL(url)
  if (parsed.protocol !== 'https:' || !['open.oceanengine.com', 'ad.oceanengine.com', 'qianchuan.jinritemai.com'].includes(parsed.hostname)) {
    throw new Error('只允许在 Google Chrome 中打开巨量引擎或千川开放平台 HTTPS 页面。')
  }
  const chrome = findChrome()
  const profilePath = join(getClientPaths().browserProfilesDir, 'qianchuan-product-query-auth')
  mkdirSync(profilePath, { recursive: true })
  return new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(chrome, [`--user-data-dir=${profilePath}`, '--profile-directory=Default', '--new-window', url], {
      detached: true,
      stdio: 'ignore',
      windowsHide: false
    })
    child.once('error', rejectPromise)
    child.once('spawn', () => {
      child.unref()
      resolvePromise({ ok: true, url, profilePath })
    })
  })
}

/** 应用退出时仅关闭 Playwright 连接；外部 Chrome 与其登录 profile 保持打开。 */
export function disposeExternalBrowserBridges(): void {
  accountPageOperationsDisposed = true
  for (const session of bridgeSessions.values()) {
    try {
      session.child.stdin.write(`${JSON.stringify({ action: 'stop' })}\n`)
      session.child.stdin.end()
    } catch {
      /* 即使管道已关闭，也继续终止桥接进程树。 */
    }
    terminateBridgeProcessTree(session.child)
  }
  bridgeSessions.clear()
  creatingSessions.clear()
  automationLaunchedProfiles.clear()
  automationLaunchTargets.clear()
  userOpenedProfiles.clear()
  deferredProductVideoClose.clear()
  completedPublishCleanup.clear()
}
