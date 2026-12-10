import { ipcMain } from 'electron'
import { mkdirSync } from 'fs'
import { join } from 'path'
import { getClientPaths } from './app-dirs'
import { runEngineCommand } from './engine'
import { existingQianchuanPrincipalBrowser, prepareQianchuanWorkbench } from './qianchuan_browser_session'
import { releaseQianchuanAccount, reserveQianchuanAccount } from './qianchuan_account_lock'

type Json = Record<string, unknown>

const browserWaitingReasons = new Map<number, string>()
const activeJobs = new Set<number>()
const sessionUploadJobIds = new Set<number>()
const pendingJobs = new Set<number>()
const manualUploadsWaitingForBrowser = new Set<number>()
const activePrincipalAccounts = new Set<number>()
const preflightPrincipalAccounts = new Set<number>()
const schedulerBlockedPrincipalAccounts = new Set<number>()
let activeCount = 0
let schedulerTimer: ReturnType<typeof setInterval> | null = null
let schedulerRunning = false
let statusTimer: ReturnType<typeof setInterval> | null = null
let statusRunning = false
const statusRetryAt = new Map<number, number>()
let uploadScanAfterId = 0
let statusNewScanAfterId = 0
let statusRecheckScanAfterId = 0

function positiveId(value: unknown, label: string): number {
  const id = Number(value)
  if (!Number.isSafeInteger(id) || id < 1) throw new Error(`${label}无效`)
  return id
}

function asObject(value: unknown): Json {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Json : {}
}

function stringValue(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

async function queueCommand(command: string, args: string[] = [], allowDeferred = false): Promise<Json> {
  if (command === 'eligible-assets' || command === 'enqueue') {
    // 旧库首次进入千川页时先执行素材库的幂等字段迁移，避免要求先手工打开素材库。
    const migration = await runEngineCommand('asset_library.py', ['--db', getClientPaths().databasePath, 'accounts'])
    if (!migration.ok || asObject(migration.result)['ok'] === false) {
      throw new Error(migration.error ?? '素材库字段迁移失败，请检查本地数据库')
    }
  }
  const outcome = await runEngineCommand('qianchuan_upload.py', [
    '--db', getClientPaths().databasePath,
    command,
    ...args
  ])
  if (!outcome.ok) throw new Error(outcome.error ?? `${command} 执行失败`)
  const result = asObject(outcome.result)
  if (result['ok'] === false && !(allowDeferred && (result['deferred'] === true || result['rejected'] === true))) {
    throw new Error(stringValue(result['error']) || `${command} 执行失败`)
  }
  return result
}

/** 发布后编排复用 Step17 的资格、额度与入队命令；不直接驱动千川浏览器上传器。 */
export async function getPostPublishUploadTargets(): Promise<Json> {
  return queueCommand('targets')
}

export async function getPostPublishQuotaRemaining(accountId: number, productId: string): Promise<Json> {
  return queueCommand('product-quota-remaining', [
    '--account-id', String(positiveId(accountId, '抖音账号 ID')),
    '--product-id', String(productId)
  ])
}

export async function getPostPublishProductProgress(accountId: number, productId: string, qcId: number): Promise<Json> {
  return queueCommand('product-progress', [
    '--account-id', String(positiveId(accountId, '抖音账号 ID')),
    '--product-id', String(productId),
    '--qianchuan-account-id', String(positiveId(qcId, '千川账户 ID'))
  ])
}

export async function signalQianchuanReplacementCandidates(): Promise<void> {
  await queueCommand('signal-replacement-candidates')
}

export async function getPostPublishEligibleAssets(accountId: number): Promise<Json> {
  return queueCommand('eligible-assets', [
    '--account-id', String(positiveId(accountId, '抖音账号 ID')),
    '--limit', '1000'
  ])
}

export async function enqueuePostPublishAssets(
  accountId: number, productId: string, qianchuanAccountId: number,
  principalAccountId: number, advertiserId: string, assetIds: number[]
): Promise<Json> {
  // 最后一次资格读取必须紧贴 Step17 enqueue；engine enqueue 仍会在事务内再次验证来源、发布态与配额。
  const eligible = await getPostPublishEligibleAssets(accountId)
  const rows = Array.isArray(eligible['rows']) ? eligible['rows'] as Json[] : []
  const requested = new Set(assetIds.map((value) => positiveId(value, '素材 ID')))
  const matching = rows.filter((row) =>
    row['sourceType'] === 'web_download' && Number(row['accountId']) === accountId &&
    String(row['productId'] ?? '') === productId && requested.has(Number(row['assetId'])))
  const allowed = matching.filter((row) => row['eligible'] === true)
  const watermarkRejections = new Map(matching.filter((row) => row['reasonCode'] === 'moving_watermark')
    .map((row) => [Number(row['assetId']), {
      assetId: Number(row['assetId']), code: 'moving_watermark', reason: stringValue(row['reason'])
    }]))
  const allowedIds = [...new Set(allowed.map((row) => positiveId(row['assetId'], '素材 ID')))]
  if (!allowedIds.length) {
    return { ok: true, acceptedCount: 0, rejectedCount: assetIds.length,
      jobs: [], rejected: assetIds.map((assetId) => watermarkRejections.get(assetId) ??
        { assetId, reason: '入队前复核时已不满足 Step17 eligible 资格' }) }
  }
  const queued = await queueCommand('enqueue', [
    '--account-id', String(positiveId(accountId, '抖音账号 ID')),
    '--asset-ids', allowedIds.join(','),
    '--qianchuan-account-id', String(positiveId(qianchuanAccountId, '千川账户 ID')),
    '--principal-account-id', String(positiveId(principalAccountId, '主体千川账号 ID')),
    '--advertiser-id', advertiserId
  ])
  activateQueuedUploads(queued)
  if (!watermarkRejections.size) return queued
  const rejected = [...(Array.isArray(queued['rejected']) ? queued['rejected'] : []), ...watermarkRejections.values()]
  return { ...queued, rejected, rejectedCount: rejected.length }
}

export function isQianchuanUploadActiveInSession(id: number): boolean {
  return sessionUploadJobIds.has(id)
}

function activateQueuedUploads(result: Json): void {
  const jobs = Array.isArray(result['jobs']) ? result['jobs'].map(asObject) : []
  for (const job of jobs) sessionUploadJobIds.add(jobIdFrom(job['id']))
  void schedulerTick()
}

function jobIdFrom(value: unknown): number {
  return positiveId(value, '上传任务 ID')
}

async function readJob(id: number): Promise<Json> {
  const response = await queueCommand('job', ['--id', String(id)])
  const job = asObject(response['job'])
  if (!Object.keys(job).length) throw new Error(`上传任务 ${id} 不存在`)
  return job
}

function resumeVerifiedAccountUploads(principalAccountId: number): void {
  schedulerBlockedPrincipalAccounts.delete(principalAccountId)
  void schedulerTick()
}

function numericField(row: Json, camel: string, snake: string): number {
  return positiveId(row[camel] ?? row[snake], camel)
}

async function waitForUploadBrowser(id: number, principalId: number, qcId: number, reason: string,
  manualActionRequired = false, loginRequired = false): Promise<Json> {
  if (browserWaitingReasons.get(principalId) !== reason) {
    browserWaitingReasons.set(principalId, reason)
    console.warn(`[千川上传] 主体 ${principalId} 等待广告主 ${qcId} 工作台：${reason}`)
    try {
      await queueCommand('event', ['--id', String(id), '--stage', 'browser_preflight',
        '--outcome', 'waiting', '--reason', reason])
    } catch (error) {
      console.warn(`[千川上传] 任务 #${id} 等待记录写入失败：${String(error)}`)
    }
  }
  return { ok: false, status: 'deferred', stage: 'browser_preflight', error: reason,
    manualActionRequired, loginRequired }
}

async function saveUploadResult(id: number, verificationName: string, browser: Json,
  connection?: { profilePath: string; port: number }): Promise<Json> {
  const stage = stringValue(browser['stage']) || 'verification'
  const diagnostic = stringValue(browser['diagnosticPath'])
  if (diagnostic) {
    try {
      await queueCommand('event', [
        '--id', String(id), '--stage', stage, '--outcome', stringValue(browser['status']) || 'unknown',
        '--reason', `浏览器诊断文件：${diagnostic}`
      ])
    } catch { /* 诊断事件失败不改变上传结果。 */ }
  }
  if (browser['transferFailureSaved'] === true) {
    const job = await readJob(id)
    if (job['verificationName'] !== verificationName || job['status'] !== browser['status'] ||
        job['stage'] !== 'upload_transfer' || job['submitAttempted'] || job['remoteMaterialId'] ||
        !['queued', 'failed'].includes(stringValue(job['status']))) {
      throw new Error('明确失败素材的重试记录与当前任务不一致')
    }
    const retryAt = stringValue(job['nextRetryAt'])
    const reason = stringValue(job['reason']) || '素材上传失败'
    return { ok: false, status: retryAt ? 'retry_wait' : 'failed', stage: 'upload_transfer', jobId: id, job,
      error: retryAt ? `${reason}，将在 ${retryAt.replace('T', ' ')} 从上传流程重新执行` : reason }
  }
  const remoteId = stringValue(browser['remoteMaterialId'] ?? browser['remote_material_id'])
  if (browser['status'] === 'succeeded' && remoteId) {
    const completed = await queueCommand('complete', [
      '--id', String(id), '--remote-material-id', remoteId, '--verification-name', verificationName,
      ...(browser['verificationNameApplied'] === true ? [] : ['--keep-material-name'])
    ])
    return { ok: true, status: 'succeeded', stage, jobId: id, job: completed['job'], remoteMaterialId: remoteId }
  }
  const reason = stringValue(browser['reason']) || '千川未返回可确认的素材标识'
  const screenshot = stringValue(browser['screenshotPath'])
  const failArgs = ['--id', String(id), '--reason', reason, '--stage', stage]
  if (screenshot) failArgs.push('--screenshot-path', screenshot)
  if (browser['submitAttempted'] === true || browser['status'] === 'needs_review') failArgs.push('--submit-attempted')
  if (browser['manualActionRequired'] === true) failArgs.push('--manual-action-required')
  const failed = await queueCommand('fail', failArgs)
  const job = asObject(failed['job'])
  if (connection && browser['verificationNameApplied'] === true && job['status'] === 'needs_review' &&
      ['submit', 'verify'].includes(stage)) {
    try {
      const checked = await runEngineCommand('qianchuan_material_status.py', [
        '--db', getClientPaths().databasePath, '--job-id', String(id), '--recover-upload',
        '--profile-path', connection.profilePath, '--cdp-port', String(connection.port),
        '--advertiser-id', stringValue(job['advertiserId']), '--principal-account-id', String(job['principalAccountId'])
      ])
      const receipt = asObject(checked.result)
      if (checked.ok && receipt['confirmed'] === true && receipt['jobId'] === id) {
        const confirmed = await readJob(id)
        if (confirmed['status'] === 'succeeded' && confirmed['verificationName'] === verificationName &&
            confirmed['remoteMaterialId'] === receipt['remoteMaterialId']) {
          return { ok: true, status: 'succeeded', stage: 'verify', jobId: id, job: confirmed,
            remoteMaterialId: confirmed['remoteMaterialId'] }
        }
      }
    } catch (error) {
      console.warn(`[千川上传] 任务 #${id} 回执仍待核查：${String(error)}`)
    }
  }
  return {
    ok: false, status: job['status'] ?? browser['status'] ?? 'failed',
    stage, jobId: id, manualActionRequired: browser['manualActionRequired'] === true,
    error: reason, screenshotPath: screenshot, job: failed['job']
  }
}

async function saveInterruptedUpload(id: number, verificationName: string, reason: string): Promise<Json> {
  try {
    // 队列根据已提交的交接检查点决定待核查或交接前失败。
    return await saveUploadResult(id, verificationName, { reason, stage: 'orchestration', submitAttempted: true })
  } catch {
    // 任务可能已完成，或暂时无法写入。数据库恢复逻辑会处理仍为 uploading 的记录。
    return { ok: false, status: 'needs_review', stage: 'orchestration', jobId: id, error: reason }
  }
}

async function releaseUploadTaskPages(connection: { profilePath: string; port: number },
  qcId: number, principalId: number, target?: { accountId: number; productId: string; advertiserId: string }): Promise<Json> {
  const outcome = await runEngineCommand('qianchuan_browser.py', [
    'release-upload-pages', '--profile-path', connection.profilePath, '--cdp-port', String(connection.port),
    '--qianchuan-account-id', String(qcId), '--principal-account-id', String(principalId),
    '--checkpoint-db', getClientPaths().databasePath,
    ...(target ? ['--account-id', String(target.accountId), '--product-id', target.productId,
      '--advertiser-id', target.advertiserId] : [])
  ])
  const result = asObject(outcome.result)
  if (!outcome.ok || result['ok'] !== true) {
    throw new Error(stringValue(result['reason']) || outcome.error || '暂不能核对先前的千川上传标签')
  }
  return result
}

function rejectedUpload(job: Json): Json {
  return {
    ok: false, status: 'rejected_quality', jobId: job['id'], job,
    stage: job['stage'], error: stringValue(job['reason']) || '素材未通过本地质量检查'
  }
}

async function runUploadGroupCore(ids: number[], manualBatch: boolean, scheduled = false): Promise<Json> {
  const id = ids[0]
  if (ids.some((jobId) => activeJobs.has(jobId))) return { ok: false, status: 'deferred', error: '其中有素材正在上传' }
  const first = await readJob(id)
  if (first['status'] !== 'queued') return { ok: false, error: `任务当前状态为 ${String(first['status'])}，不能重复上传` }
  const nextRetryAt = stringValue(first['nextRetryAt'])
  if (nextRetryAt && nextRetryAt > new Date().toLocaleString('sv-SE').replace(' ', 'T')) {
    return { ok: false, status: 'retry_wait', error: `任务等待自动重试，预计 ${nextRetryAt}`, job: first }
  }
  const qcId = numericField(first, 'qianchuanAccountId', 'qianchuan_account_id')
  const savedPrincipalId = Number(first['principalAccountId'] ?? first['principal_account_id'])
  const principalId = Number.isSafeInteger(savedPrincipalId) && savedPrincipalId > 0 ? savedPrincipalId : 0
  const advertiserId = stringValue(first['advertiserId'] ?? first['advertiser_id'])
  if (principalId < 1 || !/^\d{8,20}$/.test(advertiserId)) {
    const blocked = ids.length === 1
      ? await queueCommand('claim', ['--id', String(id)])
      : await queueCommand('claim-batch', ['--ids', ids.join(',')])
    return { ok: false, status: 'needs_review', error: stringValue(blocked['error']) || '历史任务缺少主体与广告主快照，需人工确认', blocked }
  }
  if (preflightPrincipalAccounts.has(principalId) || activePrincipalAccounts.has(principalId) || !reserveQianchuanAccount(principalId)) {
    return { ok: false, status: 'deferred', error: '千川浏览器正在执行其他任务' }
  }
  preflightPrincipalAccounts.add(principalId)
  let claimed: Json[] = []
  let rejected: Json[] = []
  let active = false
  try {
    const accountId = numericField(first, 'accountId', 'account_id')
    const productId = stringValue(first['productId'] ?? first['product_id'])
    const config = await queueCommand('quota-config', ['--account-id', String(accountId)])
    const limits = asObject(config['limits'])
    if (activeCount >= Number(limits['maxConcurrentUploads'] ?? 1)) {
      return { ok: false, status: 'deferred', error: '当前上传并发已满' }
    }
    const specs = await queueCommand('preflight-video-specs', ['--ids', ids.join(',')])
    const checkedFiles = asObject(specs['checkedFiles'])
    rejected = (Array.isArray(specs['rejectedJobs']) ? specs['rejectedJobs'].map(asObject) : []).map(rejectedUpload)
    const uploadIds = ids.filter((jobId) => Object.hasOwn(checkedFiles, String(jobId)))
    const resolvedIds = [...uploadIds, ...rejected.map((item) => jobIdFrom(item['jobId']))]
    if (resolvedIds.length !== ids.length || new Set(resolvedIds).size !== ids.length ||
        resolvedIds.some((jobId) => !ids.includes(jobId))) {
      throw new Error('本批千川上传任务的规格检查结果不完整')
    }
    if (!uploadIds.length) return { ...rejected[0], items: rejected }
    const firstUploadId = uploadIds[0]
    const fillToTen = ids.length === 10
    const diagnosticsDir = join(getClientPaths().dataDir, 'diagnostics', 'qianchuan-upload')
    let parkedUploadPages = 0
    const dueReplacementIds = async (): Promise<number[]> => {
      const available = await queueCommand('jobs', ['--status', 'queued', '--due-only', '--limit', '500',
        '--account-id', String(accountId), '--product-id', productId, '--qianchuan-account-id', String(qcId)])
      const candidates = Array.isArray(available['rows']) ? available['rows'].map(asObject) : []
      return candidates.filter((job) =>
        Number(job['principalAccountId']) === principalId && job['advertiserId'] === advertiserId &&
        !job['submitAttempted'] && !job['remoteMaterialId'] &&
        (manualBatch || scheduled || sessionUploadJobIds.has(jobIdFrom(job['id'])))
      ).map((job) => jobIdFrom(job['id'])).filter((jobId) => !ids.includes(jobId))
    }
    const replacementIds = fillToTen ? await dueReplacementIds() : []
    const activate = (): void => {
      if (active) return
      ids.forEach((jobId) => activeJobs.add(jobId))
      activePrincipalAccounts.add(principalId)
      preflightPrincipalAccounts.delete(principalId)
      activeCount += 1
      active = true
    }
    const handleParkedPanel = async (connection: { profilePath: string; port: number }): Promise<Json> => {
      const candidates = fillToTen ? replacementIds : await dueReplacementIds()
      activate()
      const outcome = await runEngineCommand('qianchuan_browser.py', [
        'batch-upload', '--resume-saved-panel', '--fill-to-ten', '--prepared-workbench',
        '--cdp-port', String(connection.port), '--profile-path', connection.profilePath,
        '--qianchuan-account-id', String(qcId), '--advertiser-id', advertiserId,
        '--principal-account-id', String(principalId), '--account-id', String(accountId),
        '--checkpoint-db', getClientPaths().databasePath, '--product-id', productId,
        '--diagnostics-dir', diagnosticsDir, '--batch-assets-json', JSON.stringify([
          { jobId: firstUploadId, filePath: stringValue(first['filePath']), materialName: '' }
        ]),
        '--replacement-ids-json', JSON.stringify([...new Set([...uploadIds, ...candidates])].slice(0, 500))
      ])
      if (!outcome.ok) throw new Error(outcome.error ?? '千川原面板续传进程异常结束')
      const browser = asObject(outcome.result)
      const replies = Array.isArray(browser['items']) ? browser['items'].map(asObject) : []
      if (!replies.length) {
        return waitForUploadBrowser(firstUploadId, principalId, qcId,
          stringValue(browser['reason']) || '本商品先前的上传仍待核查。')
      }
      if (new Set(replies.map((item) => jobIdFrom(item['jobId']))).size !== replies.length) {
        throw new Error('千川原面板返回重复的素材结果')
      }
      const results: Json[] = []
      for (const item of replies) {
        const jobId = jobIdFrom(item['jobId'])
        const job = await readJob(jobId)
        const materialName = stringValue(job['verificationName'])
        if (job['accountId'] !== accountId || job['productId'] !== productId ||
            job['qianchuanAccountId'] !== qcId || job['principalAccountId'] !== principalId ||
            job['advertiserId'] !== advertiserId || item['assetName'] !== materialName ||
            !/^TG-[0-9a-f]{24}$/.test(materialName) ||
            (!['uploading', 'rejected_quality'].includes(stringValue(job['status'])) &&
             !(item['transferFailureSaved'] === true && ['queued', 'failed'].includes(stringValue(job['status']))))) {
          throw new Error('原面板素材任务与本轮目标或核验记录不一致')
        }
        if (item['status'] === 'rejected_quality' && job['status'] === 'rejected_quality') {
          results.push(rejectedUpload(job))
          continue
        }
        try {
          results.push(await saveUploadResult(jobId, materialName, {
            ...item, diagnosticPath: browser['diagnosticPath'], screenshotPath: browser['screenshotPath']
          }, connection))
        } catch (error) {
          results.push(await saveInterruptedUpload(jobId, materialName, String(error)))
        }
      }
      if (browser['uploadTaskParked'] === true) {
        try {
          await releaseUploadTaskPages(connection, qcId, principalId)
        } catch (error) {
          console.warn('[千川上传] 原面板结果已保存，稍后核对任务标签：' + String(error))
        }
      }
      browserWaitingReasons.delete(principalId)
      const successes = results.filter(item => item['status'] === 'succeeded')
      const issue = results.find(item => ['needs_review', 'retry_wait', 'failed'].includes(stringValue(item['status'])))
      return {
        ...issue, ok: successes.length > 0, items: [...results, ...rejected],
        status: successes.length === 10 ? 'succeeded' : successes.length ? 'partial' : (issue?.['status'] ?? 'needs_review'),
        stage: browser['stage'], remoteMaterialId: successes[successes.length - 1]?.['remoteMaterialId']
      }
    }
    const checkParkedPanel = async (connection: { profilePath: string; port: number }): Promise<Json | undefined> => {
      const cleanup = await releaseUploadTaskPages(connection, qcId, principalId, { accountId, productId, advertiserId })
      if (Number(cleanup['active']) > 0) {
        if (manualBatch) for (const jobId of uploadIds) {
          manualUploadsWaitingForBrowser.add(jobId)
          sessionUploadJobIds.add(jobId)
        }
        return waitForUploadBrowser(firstUploadId, principalId, qcId, '旧千川页面仍在传输，等待上传结束后继续。')
      }
      for (const jobId of uploadIds) manualUploadsWaitingForBrowser.delete(jobId)
      parkedUploadPages = Number(cleanup['parked']) || 0
      if (cleanup['targetUploadPending'] === true) {
        if (manualBatch) return handleParkedPanel(connection)
        return waitForUploadBrowser(firstUploadId, principalId, qcId, '本商品先前的上传仍待核查，请先核对上传回执。')
      }
      if (cleanup['canStartFresh'] === true) return undefined
      return waitForUploadBrowser(firstUploadId, principalId, qcId, '暂不能确认先前的千川上传页已停止传输。')
    }
    // 先看旧任务页，避免上一批仍在交接文件时切换同一主体的广告主。
    const existing = await existingQianchuanPrincipalBrowser(principalId)
    if (existing) {
      const resumed = await checkParkedPanel(existing)
      if (resumed) return resumed
    }
    const readiness = await prepareQianchuanWorkbench(qcId, principalId, advertiserId)
    if (!readiness.connection) {
      return waitForUploadBrowser(firstUploadId, principalId, qcId, readiness.reason || '目标千川工作台尚未就绪',
        readiness.manualActionRequired, readiness.loginRequired)
    }
    if (!existing || existing.port !== readiness.connection.port) {
      const resumed = await checkParkedPanel(readiness.connection)
      if (resumed) return resumed
    }
    browserWaitingReasons.delete(principalId)

    activate()
    const claimArgs = ['--track-handoff', '--checked-files', JSON.stringify(checkedFiles)]
    const response = uploadIds.length === 1
      ? await queueCommand('claim', ['--id', String(firstUploadId), ...claimArgs], true)
      : await queueCommand('claim-batch', ['--ids', uploadIds.join(','), ...claimArgs], true)
    if (Array.isArray(response['rejectedJobs'])) {
      rejected.push(...response['rejectedJobs'].map(asObject).map(rejectedUpload))
    } else if (response['rejected'] === true && response['job']) {
      rejected.push(rejectedUpload(asObject(response['job'])))
    }
    if (response['deferred'] === true) return { ok: false, status: 'deferred', error: response['error'], job: response['job'] }
    if (response['rejected'] === true) {
      return { ok: false, status: 'rejected_quality', error: response['error'], job: response['job'], items: rejected }
    }
    claimed = uploadIds.length === 1 ? [asObject(response['job'])]
      : Array.isArray(response['jobs']) ? response['jobs'].map(asObject) : []
    for (const job of claimed) sessionUploadJobIds.add(jobIdFrom(job['id']))
    const assets = claimed.map((job) => ({
      jobId: jobIdFrom(job['id']),
      filePath: stringValue(job['filePath'] ?? job['file_path']),
      materialName: stringValue(job['verificationName'])
    }))
    if (!assets.length || new Set(assets.map((asset) => asset.jobId)).size !== assets.length ||
      claimed.some((job, index) =>
        !uploadIds.includes(assets[index].jobId) || !assets[index].filePath ||
        !/^TG-[0-9a-f]{24}$/.test(assets[index].materialName) ||
        numericField(job, 'qianchuanAccountId', 'qianchuan_account_id') !== qcId ||
        numericField(job, 'principalAccountId', 'principal_account_id') !== principalId ||
        stringValue(job['advertiserId'] ?? job['advertiser_id']) !== advertiserId ||
        numericField(job, 'accountId', 'account_id') !== accountId ||
        stringValue(job['productId'] ?? job['product_id']) !== productId)) {
      throw new Error('上传任务、归属或核验标识在领取后发生变化')
    }
    mkdirSync(diagnosticsDir, { recursive: true })
    const { profilePath, port } = readiness.connection
    const browserOutcome = await runEngineCommand('qianchuan_browser.py', [
      'batch-upload', '--prepared-workbench',
      '--cdp-port', String(port), '--profile-path', profilePath,
      '--qianchuan-account-id', String(qcId), '--advertiser-id', advertiserId,
      '--principal-account-id', String(principalId),
      '--checkpoint-db', getClientPaths().databasePath, '--account-id', String(accountId),
      '--product-id', productId, '--diagnostics-dir', diagnosticsDir,
      '--min-delay-ms', String(limits['minStepDelayMs'] ?? 800),
      '--max-delay-ms', String(limits['maxStepDelayMs'] ?? 2000),
      ...(fillToTen ? ['--fill-to-ten', '--replacement-ids-json', JSON.stringify(replacementIds)] : []),
      '--batch-assets-json', JSON.stringify(assets)
    ])
    if (!browserOutcome.ok) throw new Error(browserOutcome.error ?? '浏览器上传进程异常结束')
    const browser = asObject(browserOutcome.result)
    const replies = Array.isArray(browser['items']) ? browser['items'].map(asObject) : []
    if (fillToTen) {
      for (const jobId of new Set(replies.map((item) => jobIdFrom(item['jobId'])))) {
        if (assets.some((asset) => asset.jobId === jobId)) continue
        if (!replacementIds.includes(jobId)) throw new Error('千川返回了本轮授权范围以外的替补素材')
        const job = await readJob(jobId)
        const materialName = stringValue(job['verificationName'])
        if (job['accountId'] !== accountId || job['productId'] !== productId ||
            job['qianchuanAccountId'] !== qcId || job['principalAccountId'] !== principalId ||
            job['advertiserId'] !== advertiserId || !/^TG-[0-9a-f]{24}$/.test(materialName) ||
            (!['uploading', 'rejected_quality'].includes(stringValue(job['status'])) &&
             !(replies.some(item => item['jobId'] === jobId && item['transferFailureSaved'] === true) &&
               ['queued', 'failed'].includes(stringValue(job['status']))))) {
          throw new Error('替补素材任务与本轮商品、广告主或核验记录不一致')
        }
        assets.push({ jobId, filePath: stringValue(job['filePath']), materialName })
        sessionUploadJobIds.add(jobId)
      }
    }
    const results: Json[] = []
    for (const { jobId, materialName } of assets) {
      const matches = replies.filter((item) => item['jobId'] === jobId && item['assetName'] === materialName)
      const item: Json = matches.length === 1 ? {
        ...matches[0], diagnosticPath: browser['diagnosticPath'], screenshotPath: browser['screenshotPath']
      } : { reason: '批量上传未返回该文件的唯一结果', stage: 'verification', submitAttempted: true }
      try {
        if (item['status'] === 'rejected_quality') {
          const job = await readJob(jobId)
          if (job['status'] !== 'rejected_quality' || job['verificationName'] !== materialName) {
            throw new Error('千川拒绝项的本地检查点不一致')
          }
          results.push(rejectedUpload(job))
          continue
        }
        results.push(await saveUploadResult(jobId, materialName, item, readiness.connection))
      } catch (error) {
        results.push(await saveInterruptedUpload(jobId, materialName, String(error)))
      }
    }
    if (browser['uploadTaskParked'] === true) {
      try {
        const cleanup = await releaseUploadTaskPages(readiness.connection, qcId, principalId)
        if (Number(cleanup['released']) > 0 && Number(cleanup['waiting']) === 0 && !Number(cleanup['active'])) {
          // 上传结果仍由队列回执决定。静止页面已归档时，调度后续素材无需等用户关页。
          for (const item of results) {
            if (item['stage'] === 'upload_wait' || item['stage'] === 'verify') item['manualActionRequired'] = false
          }
        }
      } catch (error) {
        console.warn('[千川上传] 上传记录已保存，稍后核对任务标签：' + String(error))
      }
    }
    if (ids.length === 1 && !fillToTen) return { ...results[0], parkedUploadPages }
    const combined: Json[] = [...results, ...rejected]
    const issue = combined.find((item) => item['manualActionRequired'] === true) ??
      combined.find((item) => item['ok'] === false)
    const successes = results.filter((item) => item['ok'] === true)
    const targetComplete = fillToTen && successes.length === 10
    return {
      ...(targetComplete ? {} : issue), ok: successes.length > 0,
      status: successes.length ? (issue && !targetComplete ? 'partial' : 'succeeded') : (issue?.['status'] ?? 'failed'),
      items: combined, parkedUploadPages, remoteMaterialId: successes[successes.length - 1]?.['remoteMaterialId']
    }
  } catch (error) {
    const reason = String(error)
    const results = []
    for (const job of claimed) {
      const jobId = Number(job['id'])
      if (ids.includes(jobId)) results.push(await saveInterruptedUpload(jobId, stringValue(job['verificationName']), reason))
    }
    if (ids.length === 1 && results.length) return results[0]
    return {
      ok: false, status: results.some((item) => item['status'] === 'needs_review') ? 'needs_review' : 'failed',
      stage: 'orchestration', error: reason, items: [...results, ...rejected]
    }
  } finally {
    if (active) {
      ids.forEach((jobId) => activeJobs.delete(jobId))
      activePrincipalAccounts.delete(principalId)
      activeCount -= 1
    }
    preflightPrincipalAccounts.delete(principalId)
    releaseQianchuanAccount(principalId)
  }
}

async function runUploadGroup(ids: number[], manualBatch = false, scheduled = false): Promise<Json> {
  if (!ids.length || ids.length > 10 || new Set(ids).size !== ids.length) throw new Error('请选择 1–10 条不同的上传任务')
  if (ids.some((id) => pendingJobs.has(id))) return { ok: false, status: 'deferred', error: '其中有上传任务正在执行或预检查' }
  ids.forEach((id) => pendingJobs.add(id))
  try {
    const result = await runUploadGroupCore(ids, manualBatch, scheduled)
    const productScoped = ['upload_refill', 'upload_transfer', 'verify'].includes(stringValue(result['stage'])) &&
      result['loginRequired'] !== true &&
      !/登录|验证码|完成验证|安全验证|风控|账号确认|账户选择|工作台|主体|广告主|无权|权限|授权冲突|访问限制/.test(stringValue(result['error']))
    const items = Array.isArray(result['items']) ? result['items'].map(asObject) : [result]
    for (const item of items) {
      if (item['status'] === 'succeeded') {
        const principalId = Number(asObject(item['job'])['principalAccountId'])
        if (Number.isSafeInteger(principalId)) schedulerBlockedPrincipalAccounts.delete(principalId)
      }
    }
    return { ...result, productScoped }
  } finally {
    ids.forEach((id) => pendingJobs.delete(id))
  }
}

function dueUploadGroup(anchor: Json, candidates: Json[], now = new Date()): number[] {
  const today = now.toLocaleDateString('sv-SE')
  const timestamp = now.toLocaleString('sv-SE').replace(' ', 'T')
  return candidates.filter((job) => {
    const scheduled = stringValue(job['scheduledDate'])
    const retryAt = stringValue(job['nextRetryAt'])
    return job['status'] === 'queued' && Boolean(scheduled) && scheduled <= today && (!retryAt || retryAt <= timestamp) &&
      Number(job['accountId']) === Number(anchor['accountId']) &&
      Number(job['qianchuanAccountId']) === Number(anchor['qianchuanAccountId']) &&
      Number(job['principalAccountId'] ?? 0) === Number(anchor['principalAccountId'] ?? 0) &&
      job['advertiserId'] === anchor['advertiserId'] && job['productId'] === anchor['productId']
  }).slice(0, 10).map(job => jobIdFrom(job['id']))
}

export async function runDueProductUpload(rawJobId: unknown, sessionOnly = true): Promise<Json> {
  const anchor = await readJob(jobIdFrom(rawJobId))
  if (anchor['status'] !== 'queued') return { ok: false, status: 'deferred', error: '上传任务已由其它入口处理' }
  if (sessionOnly && !isQianchuanUploadActiveInSession(jobIdFrom(anchor['id']))) {
    return { ok: false, status: 'deferred', error: '上传任务尚未在本次会话启动' }
  }
  const due = await queueCommand('jobs', ['--status', 'queued', '--due-only', '--limit', '500',
    '--account-id', String(numericField(anchor, 'accountId', 'account_id')),
    '--qianchuan-account-id', String(numericField(anchor, 'qianchuanAccountId', 'qianchuan_account_id')),
    '--product-id', stringValue(anchor['productId'])])
  const candidates = Array.isArray(due['rows']) ? due['rows'].map(asObject) : []
  const ids = dueUploadGroup(anchor, candidates.filter(job => !sessionOnly || isQianchuanUploadActiveInSession(jobIdFrom(job['id']))))
  return ids.length ? runUploadGroup(ids, false, !sessionOnly)
    : { ok: false, status: 'deferred', error: '本商品暂无符合本次范围的到期素材' }
}

export async function runOneUpload(rawJobId: unknown): Promise<Json> {
  return runUploadGroup([jobIdFrom(rawJobId)])
}

function reply<T>(operation: () => Promise<T>): Promise<T | Json> {
  return operation().catch((error) => ({ ok: false, error: String(error) }))
}

async function refreshMaterialStatusCore(rawJobId: unknown): Promise<Json> {
    const job = await readJob(jobIdFrom(rawJobId))
    if (job['status'] !== 'succeeded' || !/^\d{8,20}$/.test(stringValue(job['remoteMaterialId']))) {
      throw new Error('仅已上传且有千川素材 ID 的任务可以查询平台判定')
    }
    const qcId = numericField(job, 'qianchuanAccountId', 'qianchuan_account_id')
    const principalId = numericField(job, 'principalAccountId', 'principal_account_id')
    const advertiserId = stringValue(job['advertiserId'] ?? job['advertiser_id'])
    if (principalId < 1 || !/^\d{8,20}$/.test(advertiserId)) {
      throw new Error('该历史上传任务没有主体和广告主快照，需人工核对后再继续')
    }
    if (activePrincipalAccounts.has(principalId) || !reserveQianchuanAccount(principalId)) {
      throw new Error('该千川账户正在上传或读取素材，请稍后再查')
    }
    try {
      const preparation = await prepareQianchuanWorkbench(qcId, principalId, advertiserId, false)
      const connection = preparation.connection
      if (!connection) throw new Error(preparation.reason || '主体千川工作台尚未就绪')
      const args = [
        '--db', getClientPaths().databasePath, '--job-id', String(job['id']),
        '--profile-path', connection.profilePath, '--cdp-port', String(connection.port),
        '--advertiser-id', advertiserId, '--principal-account-id', String(principalId)
      ]
      const outcome = await runEngineCommand('qianchuan_material_status.py', args)
      if (!outcome.ok) throw new Error(outcome.error ?? '千川素材判定读取失败')
      const result = asObject(outcome.result)
      if (result['ok'] === false) throw new Error(stringValue(result['error']) || '千川素材判定读取失败')
      return result
    } finally {
      releaseQianchuanAccount(principalId)
    }
}

/** Step 17：只暴露受约束的业务操作，渲染进程不能直接改上传终态。 */
export function registerQianchuanUploadIpc(): void {
  ipcMain.handle('qianchuan:upload:targets', () => reply(() => queueCommand('targets')))
  ipcMain.handle('qianchuan:upload:eligibleAssets', (_event, accountId: unknown, allRows?: unknown) => reply(() =>
    queueCommand('eligible-assets', ['--account-id', String(positiveId(accountId, '抖音账号 ID')),
      ...(allRows === true ? ['--all-rows'] : ['--limit', '500'])])
  ))
  ipcMain.handle('qianchuan:upload:jobs', (_event, accountId?: unknown, allRows?: unknown) => reply(() =>
    queueCommand('jobs', [
      ...(accountId == null ? [] : ['--account-id', String(positiveId(accountId, '抖音账号 ID'))]),
      ...(allRows === true ? ['--all-rows'] : [])
    ])
  ))
  ipcMain.handle('qianchuan:upload:materialRecords', (_event, rawParams: unknown) => reply(async () => {
    const params = asObject(rawParams)
    const accountId = positiveId(params['accountId'], '抖音账号 ID')
    const productId = stringValue(params['productId']).trim()
    if (!/^\d{1,30}$/.test(productId)) throw new Error('商品 ID 无效')
    const result = await queueCommand('jobs', [
      '--status', 'succeeded', '--account-id', String(accountId), '--product-id', productId, '--limit', '1000'
    ])
    const jobs = Array.isArray(result['rows']) ? result['rows'] as Json[] : []
    const seen = new Set<string>()
    return { ok: true, rows: jobs.filter((job) => {
      const remoteId = stringValue(job['remoteMaterialId'])
      const key = `${job['qianchuanAccountId']}:${remoteId}`
      if (!/^\d{8,20}$/.test(remoteId) || seen.has(key)) return false
      seen.add(key)
      return true
    }).map((job) => ({
      id: job['id'], accountId: job['accountId'], qianchuanAccountId: job['qianchuanAccountId'],
      productId: job['productId'], materialName: job['materialName'], remoteMaterialId: job['remoteMaterialId'],
      reviewStatus: job['reviewStatus'], materialEvaluation: job['materialEvaluation'],
      evaluationCheckedAt: job['evaluationCheckedAt'], completedAt: job['updatedAt']
    })) }
  }))
  ipcMain.handle('qianchuan:upload:refreshMaterialStatus', (_event, rawJobId: unknown) =>
    reply(() => refreshMaterialStatusCore(rawJobId)))
  ipcMain.handle('qianchuan:upload:enqueue', (_event, params: { accountId: unknown; assetIds: unknown; qianchuanAccountId: unknown }) => reply(async () => {
    const accountId = positiveId(params?.accountId, '抖音账号 ID')
    const qcId = positiveId(params?.qianchuanAccountId, '千川账户 ID')
    const rawAssetIds = Array.isArray(params?.assetIds) ? params.assetIds : []
    const assetIds = [...new Set(rawAssetIds.map((value) => positiveId(value, '素材 ID')))]
    if (!assetIds.length || assetIds.length > 50) throw new Error('一次请选择 1–50 条素材')
    const queued = await queueCommand('enqueue', [
      '--account-id', String(accountId),
      '--asset-ids', assetIds.join(','),
      '--qianchuan-account-id', String(qcId)
    ])
    activateQueuedUploads(queued)
    return queued
  }))
  ipcMain.handle('qianchuan:upload:run', (_event, id: unknown) => reply(() => runUploadGroup([jobIdFrom(id)], true)))
  ipcMain.handle('qianchuan:upload:runBatch', (_event, ids: unknown) => reply(async () => {
    if (!Array.isArray(ids) || ids.length < 2 || ids.length > 10) throw new Error('批量上传需要 2–10 条到期任务')
    return runUploadGroup(ids.map(jobIdFrom), true)
  }))
  ipcMain.handle('qianchuan:upload:retrySafe', (_event, rawId: unknown) => reply(async () => {
    const id = jobIdFrom(rawId)
    const result = await queueCommand('retry-safe', ['--id', String(id)])
    sessionUploadJobIds.add(id)
    void schedulerTick()
    return result
  }))
  ipcMain.handle('qianchuan:upload:reviewAbsent', (_event, params: { id: unknown; note: unknown }) => reply(async () => {
    const note = stringValue(params?.note).trim()
    if (note.length < 6) throw new Error('请写明在千川核对无此素材的依据（至少 6 字）')
    const id = jobIdFrom(params?.id)
    const job = await readJob(id)
    const resolved = await queueCommand('resolve-review-absent', ['--id', String(id), '--note', note])
    resumeVerifiedAccountUploads(numericField(job, 'principalAccountId', 'principal_account_id'))
    return resolved
  }))
  ipcMain.handle('qianchuan:upload:reviewPresent', (_event, params: { id: unknown; remoteMaterialId: unknown }) => reply(async () => {
    const id = jobIdFrom(params?.id)
    const remoteId = stringValue(params?.remoteMaterialId).trim()
    if (!/^[A-Za-z0-9_-]{8,64}$/.test(remoteId)) throw new Error('请填写在千川核实的素材 ID（8–64 位）')
    const job = await readJob(id)
    if (job['status'] !== 'needs_review') throw new Error('仅待核查任务可人工补录平台素材 ID')
    await queueCommand('event', ['--id', String(id), '--stage', 'manual_review', '--outcome', 'remote_present',
      '--reason', `人工在千川确认素材 ID：${remoteId}`])
    const completed = await queueCommand('complete', ['--id', String(id), '--remote-material-id', remoteId])
    resumeVerifiedAccountUploads(numericField(job, 'principalAccountId', 'principal_account_id'))
    return completed
  }))
  ipcMain.handle('qianchuan:upload:quotaConfig', (_event, accountId?: unknown) => reply(() =>
    queueCommand('quota-config', accountId == null ? [] : ['--account-id', String(positiveId(accountId, '抖音账号 ID'))])
  ))
  ipcMain.handle('qianchuan:upload:retryConfig', () => reply(() => queueCommand('retry-config')))
  ipcMain.handle('qianchuan:upload:setRetryConfig', (_event, enabled: unknown) => reply(() => {
    if (typeof enabled !== 'boolean') throw new Error('自动重试开关无效')
    return queueCommand('retry-config', ['--enabled', enabled ? '1' : '0'])
  }))
  ipcMain.handle('qianchuan:upload:setQuotaConfig', (_event, params: {
    accountId: unknown; perProductVideos: unknown; perAccountProducts: unknown; perAccountVideos: unknown;
    perGroupProducts: unknown; perGroupVideos: unknown; maxConcurrentUploads: unknown;
    minStepDelayMs: unknown; maxStepDelayMs: unknown
  }) => reply(() => {
    const values = [params?.perProductVideos, params?.perAccountProducts, params?.perAccountVideos,
      params?.perGroupProducts, params?.perGroupVideos, params?.maxConcurrentUploads].map(Number)
    if (values.some((value) => !Number.isSafeInteger(value) || value < 1 || value > 10000)) throw new Error('额度必须为 1–10000 的整数')
    const minDelay = Number(params?.minStepDelayMs)
    const maxDelay = Number(params?.maxStepDelayMs)
    if (!Number.isSafeInteger(minDelay) || !Number.isSafeInteger(maxDelay) || minDelay < 1 || maxDelay < minDelay || maxDelay > 60000) {
      throw new Error('步骤延时须为 1–60000 毫秒，最大值不得小于最小值')
    }
    return queueCommand('quota-config', [
      '--account-id', String(positiveId(params?.accountId, '抖音账号 ID')),
      '--per-product-videos', String(values[0]),
      '--per-account-products', String(values[1]),
      '--per-account-videos', String(values[2]),
      '--per-group-products', String(values[3]),
      '--per-group-videos', String(values[4]),
      '--max-concurrent-uploads', String(values[5]),
      '--min-step-delay-ms', String(minDelay),
      '--max-step-delay-ms', String(maxDelay)
    ])
  }))
}

/** 到期任务在客户端运行期间自动续；异常账号本次运行暂停，避免同会话批量失败。 */
async function schedulerTick(): Promise<void> {
  if (schedulerRunning || activeCount > 0) return
  schedulerRunning = true
  try {
    await queueCommand('recover-interrupted', ['--older-than-minutes', '30'])
    if (!sessionUploadJobIds.size) return
    const duePage = async (afterId: number): Promise<Json[]> => {
      const result = await queueCommand('jobs', [
        '--status', 'queued', '--due-only', '--after-id', String(afterId), '--limit', '500'
      ])
      return Array.isArray(result['rows']) ? result['rows'] as Json[] : []
    }
    let rows = await duePage(uploadScanAfterId)
    if (!rows.length && uploadScanAfterId) {
      uploadScanAfterId = 0
      rows = await duePage(0)
    }
    if (rows.length) uploadScanAfterId = rows.length < 500 ? 0 : jobIdFrom(rows[rows.length - 1]['id'])
    const ordered = rows.filter((job) => isQianchuanUploadActiveInSession(Number(job['id'])))
    const processed = new Set<number>()
    const waitingAccounts = new Set<number>()
    jobsLoop: for (const job of ordered) {
      const jobId = jobIdFrom(job['id'])
      if (processed.has(jobId)) continue
      const principalId = Number(job['principalAccountId'] ?? job['principal_account_id']) || 0
      if (schedulerBlockedPrincipalAccounts.has(principalId) || waitingAccounts.has(principalId)) continue
      const manual = manualUploadsWaitingForBrowser.has(jobId)
      const ids = dueUploadGroup(job, ordered.filter(candidate => {
        const candidateId = jobIdFrom(candidate['id'])
        return !processed.has(candidateId) && manualUploadsWaitingForBrowser.has(candidateId) === manual
      }))
      if (!ids.length) continue
      ids.forEach((id) => processed.add(id))
      const outcome = await runUploadGroup(ids, manual)
      if (outcome['status'] === 'deferred') {
        if (outcome['loginRequired'] === true) break jobsLoop
        if (outcome['stage'] === 'browser_preflight') waitingAccounts.add(principalId)
        continue
      }
      const stage = stringValue(outcome['stage'])
      const error = stringValue(outcome['error'])
      if ((outcome['manualActionRequired'] === true && outcome['productScoped'] !== true) ||
        (outcome['ok'] === false && (/登录|验证码|无权限/.test(error) || /login|captcha/.test(stage)))) {
        if (principalId > 0) schedulerBlockedPrincipalAccounts.add(principalId)
      } else if (outcome['ok'] === false && ['connect', 'profile', 'account', 'navigate'].includes(stage)) {
        waitingAccounts.add(principalId)
      }
    }
  } catch {
    // 启动早于数据库初始化、或脚本暂不可用时，下一轮继续；不伪造成功。
  } finally {
    schedulerRunning = false
  }
}

async function materialStatusTick(): Promise<void> {
  if (statusRunning || !sessionUploadJobIds.size) return
  statusRunning = true
  try {
    const now = Date.now()
    for (const [id, retryAt] of statusRetryAt) if (retryAt <= now) statusRetryAt.delete(id)
    const duePage = async (kind: 'new' | 'recheck', afterId: number): Promise<Json[]> => {
      const result = await queueCommand('jobs', [
        '--status', 'succeeded', '--evaluation-due', '--evaluation-kind', kind,
        '--after-id', String(afterId), '--limit', '200'
      ])
      return Array.isArray(result['rows']) ? result['rows'] as Json[] : []
    }
    const cursors = { new: statusNewScanAfterId, recheck: statusRecheckScanAfterId }
    const loadPage = async (kind: 'new' | 'recheck'): Promise<Json[]> => {
      let jobs = await duePage(kind, cursors[kind])
      if (!jobs.length && cursors[kind]) {
        cursors[kind] = 0
        jobs = await duePage(kind, 0)
      }
      return jobs
    }
    const newJobs = await loadPage('new')
    const recheckJobs = await loadPage('recheck')
    const eligible = (jobs: Json[]): Json[] => jobs.filter((job) => {
      const id = Number(job['id'])
      const principalId = Number(job['principalAccountId'] ?? job['principal_account_id'])
      return isQianchuanUploadActiveInSession(id) && (statusRetryAt.get(id) ?? 0) <= now &&
        !activePrincipalAccounts.has(principalId) && !preflightPrincipalAccounts.has(principalId)
    })
    const newCandidates = eligible(newJobs)
    const recheckCandidates = eligible(recheckJobs)
    const selectedNew = newCandidates.slice(0, Math.min(10, Math.max(5, 10 - recheckCandidates.length)))
    const selectedRecheck = recheckCandidates.slice(0, 10 - selectedNew.length)
    const check = async (kind: 'new' | 'recheck', jobs: Json[], candidates: Json[]): Promise<void> => {
      if (!candidates.length) {
        cursors[kind] = jobs.length < 200 ? 0 : jobIdFrom(jobs[jobs.length - 1]['id'])
        return
      }
      for (const candidate of candidates) {
        const id = Number(candidate['id'])
        cursors[kind] = id
        statusRetryAt.set(id, now + 15 * 60_000)
        try {
          await refreshMaterialStatusCore(id)
          statusRetryAt.delete(id)
        } catch (error) {
          console.info(`[千川素材判定] 任务 #${id} 稍后再查：${error instanceof Error ? error.message : String(error)}`)
        }
      }
    }
    await check('new', newJobs, selectedNew)
    await check('recheck', recheckJobs, selectedRecheck)
    statusNewScanAfterId = cursors.new
    statusRecheckScanAfterId = cursors.recheck
  } catch (error) {
    console.warn(`[千川素材判定] 自动读取失败：${error instanceof Error ? error.message : String(error)}`)
  } finally {
    statusRunning = false
  }
}

export function startQianchuanUploadScheduler(): void {
  if (schedulerTimer) return
  schedulerTimer = setInterval(() => { void schedulerTick() }, 60_000)
  statusTimer = setInterval(() => { void materialStatusTick() }, 60_000)
  setTimeout(() => { void schedulerTick() }, 15_000)
  setTimeout(() => { void materialStatusTick() }, 45_000)
}

export function disposeQianchuanUploadScheduler(): void {
  if (schedulerTimer) clearInterval(schedulerTimer)
  schedulerTimer = null
  if (statusTimer) clearInterval(statusTimer)
  statusTimer = null
  sessionUploadJobIds.clear()
  manualUploadsWaitingForBrowser.clear()
}
