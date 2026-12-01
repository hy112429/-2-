import { existsSync } from 'fs'
import { cp, open, readFile, rename, writeFile } from 'fs/promises'
import { basename, dirname, join } from 'path'
import { runEngineCommand } from './engine'
import { commandManagedBrowser, existingManagedBrowserConnection, validateManagedProfilePath } from './external_browser'

export const QIANCHUAN_SHARED_PROFILE = 'qianchuan-shared'
export const QIANCHUAN_PRINCIPAL_PROFILE_PREFIX = 'qianchuan-principal-'
export const QIANCHUAN_LOGIN_URL = 'https://qianchuan.jinritemai.com/dashboard'
const LEGACY_PROFILE_MIGRATION_FILE = 'qianchuan-shared-migration.json'

interface LegacyProfileMigrationRecord {
  version: 1
  principalAccountId: number
  status: 'copying' | 'complete' | 'failed'
  updatedAt: string
}

function legacyProfileMigrationPath(sharedProfilePath: string): string {
  return join(dirname(sharedProfilePath), LEGACY_PROFILE_MIGRATION_FILE)
}

async function readLegacyProfileMigrationRecord(path: string): Promise<LegacyProfileMigrationRecord | undefined> {
  if (!existsSync(path)) return undefined
  try {
    const value = JSON.parse(await readFile(path, 'utf-8')) as Partial<LegacyProfileMigrationRecord>
    if (value.version !== 1 || !Number.isSafeInteger(value.principalAccountId) ||
        Number(value.principalAccountId) < 1 || !['copying', 'complete', 'failed'].includes(String(value.status))) {
      return undefined
    }
    return value as LegacyProfileMigrationRecord
  } catch {
    return undefined
  }
}

async function writeLegacyProfileMigrationRecord(path: string, record: LegacyProfileMigrationRecord): Promise<void> {
  await writeFile(path, JSON.stringify(record), 'utf-8')
}

/**
 * Upgrade the old shared Chrome profile to at most one bound principal. Never
 * copy a live profile or overwrite a principal profile that already exists.
 */
async function migrateLegacyQianchuanProfile(principalId: number): Promise<string | undefined> {
  const sharedProfilePath = validateManagedProfilePath(QIANCHUAN_SHARED_PROFILE)
  const targetProfileKey = qianchuanPrincipalProfileKey(principalId)
  const targetProfilePath = validateManagedProfilePath(targetProfileKey)
  const recordPath = legacyProfileMigrationPath(sharedProfilePath)
  const targetDefaultPath = join(targetProfilePath, 'Default')
  const sharedDefaultPath = join(sharedProfilePath, 'Default')
  let record = await readLegacyProfileMigrationRecord(recordPath)

  if (existsSync(recordPath) && !record) {
    return '旧版千川登录资料的迁移记录无法确认；为保护登录态，请先人工核对。'
  }
  if (record?.status === 'complete') {
    if (record.principalAccountId !== principalId) return undefined
    return existsSync(targetDefaultPath)
      ? undefined
      : '旧版千川资料已分配给当前主体，但目标资料不完整；请人工核对后再继续。'
  }
  if (record?.status === 'failed') {
    if (record.principalAccountId !== principalId) return undefined
    return `旧版千川登录资料迁移曾失败（主体 ${record.principalAccountId}）；请人工核对后再继续。`
  }
  if (record?.status === 'copying') {
    if (record.principalAccountId === principalId && existsSync(targetDefaultPath)) {
      record = { ...record, status: 'complete', updatedAt: new Date().toISOString() }
      await writeLegacyProfileMigrationRecord(recordPath, record)
      return undefined
    }
    if (record.principalAccountId !== principalId) return undefined
    return `旧版千川登录资料正在或曾为主体 ${record.principalAccountId} 迁移；为避免串号，请人工核对。`
  }
  if (!existsSync(sharedDefaultPath)) return undefined
  if (existsSync(targetProfilePath)) return undefined

  const sharedConnection = await existingManagedBrowserConnection(QIANCHUAN_SHARED_PROFILE)
  const activeMarkers = ['DevToolsActivePort', 'SingletonLock', 'SingletonCookie', 'SingletonSocket']
  if (sharedConnection || activeMarkers.some((name) => existsSync(join(sharedProfilePath, name)))) {
    return '检测到旧版千川浏览器仍运行或资料状态不明。请关闭旧版千川浏览器后重新开始，以安全迁移登录态。'
  }

  let recordHandle: Awaited<ReturnType<typeof open>>
  try { recordHandle = await open(recordPath, 'wx') }
  catch (error) {
    if (error && typeof error === 'object' && 'code' in error && error.code === 'EEXIST') {
      return '旧版千川登录资料迁移状态刚发生变化，请刷新后重试。'
    }
    throw error
  }

  const started: LegacyProfileMigrationRecord = {
    version: 1, principalAccountId: principalId, status: 'copying', updatedAt: new Date().toISOString()
  }
  try {
    await recordHandle.writeFile(JSON.stringify(started), 'utf-8')
  } finally {
    await recordHandle.close()
  }

  const stagingPath = `${targetProfilePath}.legacy-migration-${process.pid}-${Date.now()}`
  try {
    await cp(sharedProfilePath, stagingPath, {
      recursive: true,
      filter: (source) => {
        const name = basename(source)
        return name !== 'DevToolsActivePort' && !name.startsWith('Singleton')
      }
    })
    if (!existsSync(join(stagingPath, 'Default'))) throw new Error('复制后的 Chrome 资料缺少 Default 目录')
    if (existsSync(targetProfilePath)) throw new Error('目标主体资料在迁移期间出现，已停止覆盖')
    await rename(stagingPath, targetProfilePath)
    await writeLegacyProfileMigrationRecord(recordPath, {
      ...started, status: 'complete', updatedAt: new Date().toISOString()
    })
    return undefined
  } catch (error) {
    await writeLegacyProfileMigrationRecord(recordPath, {
      ...started, status: 'failed', updatedAt: new Date().toISOString()
    })
    const message = error instanceof Error ? error.message : String(error)
    return `旧版千川登录资料迁移失败，原资料已保留：${message}`
  }
}

export function qianchuanPrincipalProfileKey(principalId: number): string {
  if (!Number.isSafeInteger(principalId) || principalId < 1) throw new Error('主体千川账号 ID 无效')
  return `${QIANCHUAN_PRINCIPAL_PROFILE_PREFIX}${principalId}`
}

interface WorkbenchPreparation {
  connection?: { profilePath: string; port: number }
  reason?: string
  manualActionRequired?: boolean
  loginRequired?: boolean
  workflowTabId?: string
}

export async function existingSharedQianchuanBrowser(): Promise<{ profilePath: string; port: number } | null> {
  return existingManagedBrowserConnection(QIANCHUAN_SHARED_PROFILE)
}

export async function existingQianchuanPrincipalBrowser(principalId: number): Promise<{ profilePath: string; port: number } | null> {
  return existingManagedBrowserConnection(qianchuanPrincipalProfileKey(principalId))
}

/** 调用方持有千川浏览器锁。进计划或交接文件前，先从实际页面回读目标广告主。 */
export async function prepareQianchuanWorkbench(
  qcId: number, principalId: number, advertiserId: string, allowOpen = true, workflowTabId?: string
): Promise<WorkbenchPreparation> {
  if (!/^\d{8,20}$/.test(advertiserId)) {
    return { reason: '请先绑定有效的千川广告主 ID', manualActionRequired: true }
  }
  let profileKey: string
  try { profileKey = qianchuanPrincipalProfileKey(principalId) }
  catch (error) { return { reason: error instanceof Error ? error.message : String(error), manualActionRequired: true } }
  if (allowOpen && workflowTabId === '') {
    try {
      const migrationError = await migrateLegacyQianchuanProfile(principalId)
      if (migrationError) return { reason: migrationError, manualActionRequired: true }
    } catch (error) {
      return { reason: `检查旧版千川登录资料失败：${error instanceof Error ? error.message : String(error)}`,
        manualActionRequired: true }
    }
  }
  let connection = await existingQianchuanPrincipalBrowser(principalId)
  let reuseOpenedLogin = false
  if (!connection && workflowTabId) return { reason: '本轮千川窗口已关闭，请重新开始本轮' }
  if (!connection && allowOpen && (workflowTabId === '' ||
    existsSync(join(validateManagedProfilePath(profileKey), 'Default')))) {
    try {
      const opened = await commandManagedBrowser('open', { url: QIANCHUAN_LOGIN_URL }, { profileKey })
      if (opened['ok'] !== true) throw new Error(String(opened['error'] || '浏览器未确认打开'))
      connection = await existingQianchuanPrincipalBrowser(principalId)
      reuseOpenedLogin = workflowTabId === ''
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      return { reason: `主体千川专属浏览器暂时打不开：${message}` }
    }
  }
  if (!connection) {
    return { reason: '请在该主体千川账号的专属浏览器完成登录', manualActionRequired: true, loginRequired: true }
  }
  const outcome = await runEngineCommand('qianchuan_browser.py', [
    'prepare-upload', '--profile-path', connection.profilePath, '--cdp-port', String(connection.port),
    '--qianchuan-account-id', String(qcId), '--principal-account-id', String(principalId), '--advertiser-id', advertiserId,
    ...(workflowTabId === undefined ? [] : ['--workflow-tab-id', workflowTabId]),
    ...(reuseOpenedLogin ? ['--reuse-opened-login'] : [])
  ])
  const result = outcome.result as Record<string, unknown> | undefined
  const tabId = typeof result?.['workflowTabId'] === 'string' ? result['workflowTabId'] : undefined
  if (outcome.ok && result?.['status'] === 'ready') return { connection, workflowTabId: tabId }
  const reason = String(result?.['reason'] || outcome.error || '主体千川浏览器的目标工作台尚未就绪')
  return { reason, manualActionRequired: result?.['manualActionRequired'] === true, workflowTabId: tabId,
    loginRequired: /登录态失效|请登录|登录表单|完成验证|验证码/.test(reason) }
}
