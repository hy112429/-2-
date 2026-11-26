import { existsSync } from 'fs'
import { join } from 'path'
import { runEngineCommand } from './engine'
import { commandManagedBrowser, existingManagedBrowserConnection, validateManagedProfilePath } from './external_browser'

export const QIANCHUAN_SHARED_PROFILE = 'qianchuan-shared'
export const QIANCHUAN_LOGIN_URL = 'https://qianchuan.jinritemai.com/dashboard'

interface WorkbenchPreparation {
  connection?: { profilePath: string; port: number }
  reason?: string
  manualActionRequired?: boolean
  loginRequired?: boolean
}

export async function existingSharedQianchuanBrowser(): Promise<{ profilePath: string; port: number } | null> {
  return existingManagedBrowserConnection(QIANCHUAN_SHARED_PROFILE)
}

/** 调用方持有千川浏览器锁。进计划或交接文件前，先从实际页面回读目标广告主。 */
export async function prepareSharedQianchuanWorkbench(
  qcId: number, advertiserId: string, allowOpen = true
): Promise<WorkbenchPreparation> {
  if (!/^\d{8,20}$/.test(advertiserId)) {
    return { reason: '请先绑定有效的千川广告主 ID', manualActionRequired: true }
  }
  let connection = await existingSharedQianchuanBrowser()
  if (!connection && allowOpen && existsSync(join(validateManagedProfilePath(QIANCHUAN_SHARED_PROFILE), 'Default'))) {
    try {
      const opened = await commandManagedBrowser('open', { url: QIANCHUAN_LOGIN_URL }, { profileKey: QIANCHUAN_SHARED_PROFILE })
      if (opened['ok'] !== true) throw new Error(String(opened['error'] || '浏览器未确认打开'))
      connection = await existingSharedQianchuanBrowser()
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      return { reason: `共享千川浏览器暂时打不开：${message}` }
    }
  }
  if (!connection) {
    return { reason: '请在账号管理打开共享千川浏览器并完成一次登录', manualActionRequired: true, loginRequired: true }
  }
  const outcome = await runEngineCommand('qianchuan_browser.py', [
    'prepare-upload', '--profile-path', connection.profilePath, '--cdp-port', String(connection.port),
    '--qianchuan-account-id', String(qcId), '--advertiser-id', advertiserId
  ])
  const result = outcome.result as Record<string, unknown> | undefined
  if (outcome.ok && result?.['status'] === 'ready') return { connection }
  const reason = String(result?.['reason'] || outcome.error || '共享千川浏览器的目标工作台尚未就绪')
  return { reason, manualActionRequired: result?.['manualActionRequired'] === true,
    loginRequired: /登录态失效|请登录|登录表单|完成验证|验证码/.test(reason) }
}
