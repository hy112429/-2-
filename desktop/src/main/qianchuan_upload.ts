import { ipcMain } from 'electron'
import { mkdirSync } from 'fs'
import { join } from 'path'
import { getClientPaths } from './app-dirs'
import { runEngineCommand } from './engine'
import { prepareQianchuanWorkbench } from './qianchuan_browser_session'
import { releaseQianchuanAccount, reserveQianchuanAccount } from './qianchuan_account_lock'

type Json = Record<string, unknown>

const browserWaitingReasons = new Map<number, string>()
const activeJobs = new Set<number>()
const sessionUploadJobIds = new Set<number>()
const pendingJobs = new Set<number>()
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

async function saveUploadResult(id: number, verificationName: string, browser: Json): Promise<Json> {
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
  return {
    ok: false, status: asObject(failed['job'])['status'] ?? browser['status'] ?? 'failed',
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

async function runUploadGroupCore(ids: number[]): Promise<Json> {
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
  let active = false
  try {
    const accountId = numericField(first, 'accountId', 'account_id')
    const productId = stringValue(first['productId'] ?? first['product_id'])
    const config = await queueCommand('quota-config', ['--account-id', String(accountId)])
    const limits = asObject(config['limits'])
    if (activeCount >= Number(limits['maxConcurrentUploads'] ?? 1)) {
      return { ok: false, status: 'deferred', error: '当前上传并发已满' }
    }
    const readiness = await prepareQianchuanWorkbench(qcId, principalId, advertiserId)
    if (!readiness.connection) {
      return waitForUploadBrowser(id, principalId, qcId, readiness.reason || '目标千川工作台尚未就绪',
        readiness.manualActionRequired, readiness.loginRequired)
    }
    browserWaitingReasons.delete(principalId)

    ids.forEach((jobId) => activeJobs.add(jobId))
    activePrincipalAccounts.add(principalId)
    preflightPrincipalAccounts.delete(principalId)
    activeCount += 1
    active = true
    const response = ids.length === 1
      ? await queueCommand('claim', ['--id', String(id), '--track-handoff'], true)
      : await queueCommand('claim-batch', ['--ids', ids.join(','), '--track-handoff'], true)
    const rejected = (Array.isArray(response['rejectedJobs']) ? response['rejectedJobs'].map(asObject) : [])
      .map((job) => ({
        ok: false, status: 'rejected_quality', jobId: job['id'], job,
        error: stringValue(job['reason']) || '素材未通过本地质量检查'
      }))
    if (response['deferred'] === true) return { ok: false, status: 'deferred', error: response['error'], job: response['job'] }
    if (response['rejected'] === true) {
      return { ok: false, status: 'rejected_quality', error: response['error'], job: response['job'], items: rejected }
    }
    claimed = ids.length === 1 ? [asObject(response['job'])]
      : Array.isArray(response['jobs']) ? response['jobs'].map(asObject) : []
    for (const job of claimed) sessionUploadJobIds.add(jobIdFrom(job['id']))
    const assets = claimed.map((job) => ({
      jobId: jobIdFrom(job['id']),
      filePath: stringValue(job['filePath'] ?? job['file_path']),
      materialName: stringValue(job['verificationName'])
    }))
    if (!assets.length || new Set(assets.map((asset) => asset.jobId)).size !== assets.length ||
      claimed.some((job, index) =>
        !ids.includes(assets[index].jobId) || !assets[index].filePath ||
        !/^TG-[0-9a-f]{24}$/.test(assets[index].materialName) ||
        numericField(job, 'qianchuanAccountId', 'qianchuan_account_id') !== qcId ||
        numericField(job, 'principalAccountId', 'principal_account_id') !== principalId ||
        stringValue(job['advertiserId'] ?? job['advertiser_id']) !== advertiserId ||
        numericField(job, 'accountId', 'account_id') !== accountId ||
        stringValue(job['productId'] ?? job['product_id']) !== productId)) {
      throw new Error('上传任务、归属或核验标识在领取后发生变化')
    }
    const diagnosticsDir = join(getClientPaths().dataDir, 'diagnostics', 'qianchuan-upload')
    mkdirSync(diagnosticsDir, { recursive: true })
    const { profilePath, port } = readiness.connection
    const batch = assets.length > 1
    const browserOutcome = await runEngineCommand('qianchuan_browser.py', [
      batch ? 'batch-upload' : 'upload', '--prepared-workbench',
      '--cdp-port', String(port), '--profile-path', profilePath,
      '--qianchuan-account-id', String(qcId), '--advertiser-id', advertiserId,
      '--principal-account-id', String(principalId),
      '--checkpoint-db', getClientPaths().databasePath, '--account-id', String(accountId),
      '--product-id', productId, '--diagnostics-dir', diagnosticsDir,
      '--min-delay-ms', String(limits['minStepDelayMs'] ?? 800),
      '--max-delay-ms', String(limits['maxStepDelayMs'] ?? 2000),
      ...(batch ? ['--batch-assets-json', JSON.stringify(assets)]
        : ['--job-id', String(assets[0].jobId), '--asset-path', assets[0].filePath, '--asset-name', assets[0].materialName])
    ])
    if (!browserOutcome.ok) throw new Error(browserOutcome.error ?? '浏览器上传进程异常结束')
    const browser = asObject(browserOutcome.result)
    const replies = Array.isArray(browser['items']) ? browser['items'].map(asObject) : []
    const results: Json[] = []
    for (const { jobId, materialName } of assets) {
      const matches = replies.filter((item) => item['jobId'] === jobId && item['assetName'] === materialName)
      const item = !batch ? browser : matches.length === 1 ? {
        ...matches[0], diagnosticPath: browser['diagnosticPath'], screenshotPath: browser['screenshotPath']
      } : { reason: '批量上传未返回该文件的唯一结果', stage: 'verification', submitAttempted: true }
      try {
        results.push(await saveUploadResult(jobId, materialName, item))
      } catch (error) {
        results.push(await saveInterruptedUpload(jobId, materialName, String(error)))
      }
    }
    if (ids.length === 1) return results[0]
    const combined: Json[] = [...results, ...rejected]
    const issue = combined.find((item) => item['manualActionRequired'] === true) ??
      combined.find((item) => item['ok'] === false)
    const successes = results.filter((item) => item['ok'] === true)
    return {
      ...issue, ok: successes.length > 0,
      status: successes.length ? (issue ? 'partial' : 'succeeded') : (issue?.['status'] ?? 'failed'),
      items: combined, remoteMaterialId: successes[successes.length - 1]?.['remoteMaterialId']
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
      stage: 'orchestration', error: reason, items: results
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

async function runUploadGroup(ids: number[]): Promise<Json> {
  if (!ids.length || ids.length > 10 || new Set(ids).size !== ids.length) throw new Error('请选择 1–10 条不同的上传任务')
  if (ids.some((id) => pendingJobs.has(id))) return { ok: false, status: 'deferred', error: '其中有上传任务正在执行或预检查' }
  ids.forEach((id) => pendingJobs.add(id))
  try {
    const result = await runUploadGroupCore(ids)
    const items = Array.isArray(result['items']) ? result['items'].map(asObject) : [result]
    for (const item of items) {
      if (item['status'] === 'succeeded') {
        const principalId = Number(asObject(item['job'])['principalAccountId'])
        if (Number.isSafeInteger(principalId)) schedulerBlockedPrincipalAccounts.delete(principalId)
      }
    }
    return result
  } finally {
    ids.forEach((id) => pendingJobs.delete(id))
  }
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
  ipcMain.handle('qianchuan:upload:run', (_event, id: unknown) => reply(() => runOneUpload(id)))
  ipcMain.handle('qianchuan:upload:runBatch', (_event, ids: unknown) => reply(async () => {
    if (!Array.isArray(ids) || ids.length < 2 || ids.length > 10) throw new Error('批量上传需要 2–10 条到期任务')
    return runUploadGroup(ids.map(jobIdFrom))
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
    const today = new Date().toLocaleDateString('sv-SE')
    const ordered = rows.filter((job) => isQianchuanUploadActiveInSession(Number(job['id'])))
    const processed = new Set<number>()
    const waitingAccounts = new Set<number>()
    jobsLoop: for (const job of ordered) {
      const jobId = jobIdFrom(job['id'])
      if (processed.has(jobId)) continue
      if (stringValue(job['scheduledDate']) > today) continue
      const retryAt = stringValue(job['nextRetryAt'])
      if (retryAt && retryAt > new Date().toLocaleString('sv-SE').replace(' ', 'T')) continue
      const qcId = numericField(job, 'qianchuanAccountId', 'qianchuan_account_id')
      const principalId = Number(job['principalAccountId'] ?? job['principal_account_id']) || 0
      const advertiserId = stringValue(job['advertiserId'] ?? job['advertiser_id'])
      if (schedulerBlockedPrincipalAccounts.has(principalId) || waitingAccounts.has(principalId)) continue
      const group = ordered.filter((candidate) =>
        !processed.has(jobIdFrom(candidate['id'])) &&
        candidate['status'] === 'queued' &&
        stringValue(candidate['scheduledDate']) <= today &&
        Number(candidate['accountId']) === Number(job['accountId']) &&
        Number(candidate['qianchuanAccountId']) === qcId &&
        Number(candidate['principalAccountId'] ?? candidate['principal_account_id'] ?? 0) === principalId &&
        stringValue(candidate['advertiserId'] ?? candidate['advertiser_id']) === advertiserId &&
        stringValue(candidate['productId']) === stringValue(job['productId']) &&
        (!stringValue(candidate['nextRetryAt']) ||
          stringValue(candidate['nextRetryAt']) <= new Date().toLocaleString('sv-SE').replace(' ', 'T'))
      ).slice(0, 10)
      if (!group.length) continue
      const ids = group.map((candidate) => jobIdFrom(candidate['id']))
      ids.forEach((id) => processed.add(id))
      const outcome = await runUploadGroup(ids)
      if (outcome['status'] === 'deferred') {
        if (outcome['loginRequired'] === true) break jobsLoop
        if (outcome['stage'] === 'browser_preflight') waitingAccounts.add(principalId)
        continue
      }
      const stage = stringValue(outcome['stage'])
      const error = stringValue(outcome['error'])
      if (outcome['manualActionRequired'] === true ||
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
}
