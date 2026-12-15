import { ipcMain } from 'electron'
import { createHash } from 'node:crypto'
import { createReadStream, mkdirSync } from 'node:fs'
import { basename, join, resolve } from 'node:path'
import { getClientPaths, getDownloadDir } from './app-dirs'
import { failActiveMaterialDownload, recordMaterialScreening, reportMaterialDownloadFile, startMaterialDownload, updateMaterialDownload, type MaterialScreeningDetail } from './assets'
import { cartDownloadRequiresManualAction, getCartVideoDownloadStatus, getPromotionVideoQuota, scheduleCartVideoTopUp } from './baiying_batch'
import { runEngineCommand, runScript } from './engine'
import { queryPlayableVideos, resolveAuthorizedAweme } from './qianchuan_api'
import {
  enqueuePostPublishAssets,
  getPostPublishEligibleAssets,
  getPostPublishProductProgress,
  signalQianchuanReplacementCandidates,
  getPostPublishQuotaRemaining
} from './qianchuan_upload'

type Json = Record<string, unknown>
type MaterialTarget = { accountId: number; qianchuanAccountId: number; principalAccountId: number; advertiserId: string }
type CartDownloadCheckpoint = { status: string; nextRetryAt: string; uniqueCount: number }
type TriggerSource = 'upload-finish' | 'submit-finish' | 'mark-published' | 'renderer-submit-finish' | 'manual_retry'
  | 'reconcile'

const activeQueueIds = new Set<number>()
const sessionMaterialQueueIds = new Set<number>()
const sessionPublishedQueueIds = new Set<number>()
const publishedDownloadWatches = new Map<number, ReturnType<typeof setTimeout>>()
const MATERIAL_WAITING_FOR_PROGRESS = ['needs_fill', 'awaiting_upload', 'candidate_exhausted']
let publishedPreparationTail: Promise<void> = Promise.resolve()
let disposed = false
let reconcileTimer: ReturnType<typeof setInterval> | null = null
let reconcileRunning = false
const PRODUCT_ID = /^\d{1,20}$/

export function wasPublishedInCurrentSession(queueId: number): boolean {
  return sessionPublishedQueueIds.has(queueId)
}

function object(value: unknown): Json {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Json : {}
}

function safeId(value: unknown, label: string): number {
  const parsed = Number(value)
  if (!Number.isSafeInteger(parsed) || parsed < 1) throw new Error(`${label}无效`)
  return parsed
}

function readMaterialTarget(value: unknown): MaterialTarget {
  const target = object(value)
  const accountId = safeId(target['accountId'], '抖音账号 ID')
  const qianchuanAccountId = safeId(target['qianchuanAccountId'], '千川账户 ID')
  const principalAccountId = safeId(target['principalAccountId'], '主体千川账号 ID')
  const advertiserId = String(target['advertiserId'] ?? '').trim()
  if (!/^\d{8,20}$/.test(advertiserId)) throw new Error('所选广告主 ID 无效')
  return { accountId, qianchuanAccountId, principalAccountId, advertiserId }
}

function materialTargetArgs(target: MaterialTarget): string[] {
  return [
    '--account-id', String(target.accountId),
    '--qianchuan-account-id', String(target.qianchuanAccountId),
    '--principal-account-id', String(target.principalAccountId),
    '--advertiser-id', target.advertiserId
  ]
}

function batchAccountTarget(batch: Json, account: Json): number {
  const payload = object(batch['payload'])
  const contexts = object(payload['accountContexts'])
  const accountId = String(account['accountId'] ?? '')
  const context = object(contexts[accountId])
  const accountSettings = object(context['settings'])
  const snapshotSettings = object(payload['settingsSnapshot'])
  const raw = accountSettings['candidateLimit'] ?? snapshotSettings['candidateLimit']
  const parsed = Number(raw)
  // 旧批次没有 candidateLimit 时沿用历史默认目标 5；新批次按账号快照目标判断。
  return Number.isSafeInteger(parsed) && parsed >= 1 ? Math.min(2000, parsed) : 5
}

function dateStamp(date = new Date()): string {
  const pad = (value: number): string => String(value).padStart(2, '0')
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`
}

function dayFolder(date = new Date()): string {
  const pad = (value: number): string => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

function safePathSegment(value: unknown, fallback: string): string {
  const segment = String(value ?? '').trim().replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_').replace(/[. ]+$/g, '').slice(0, 80)
  return segment && segment !== '.' && segment !== '..' ? segment : fallback
}

async function stateCommand(...args: string[]): Promise<Json> {
  return runMaterialStateCommand(args)
}

async function runMaterialStateCommand(args: string[], queueIds?: number[]): Promise<Json> {
  const outcome = await runEngineCommand('post_publish_material.py', ['--db', getClientPaths().databasePath, ...args], queueIds)
  if (!outcome.ok) throw new Error(outcome.error ?? '发布后素材状态命令失败')
  const result = object(outcome.result)
  if (result['ok'] === false) throw new Error(String(result['error'] ?? '发布后素材状态命令失败'))
  return result
}

async function readDueMaterialRuns(queueIds: number[]): Promise<Json[]> {
  if (!queueIds.length) return []
  const result = await runMaterialStateCommand(['due', '--limit', '100', '--scope-to-stdin'], queueIds)
  return rows(result['rows'])
}

export async function douyinBatchGate(): Promise<{ ready: boolean; reason: string }> {
  const outcome = await runEngineCommand('selection_recovery.py', [
    '--db', getClientPaths().databasePath, 'batch', 'recent'
  ])
  if (!outcome.ok) return { ready: false, reason: outcome.error ?? '无法读取最近选品批次' }
  const result = object(outcome.result)
  const batch = object(result['batch'])
  const accounts = Array.isArray(batch['accounts']) ? batch['accounts'].map(object) : []
  if (!accounts.length || batch['state'] !== 'completed') {
    return { ready: false, reason: '全账号抖音选品/发布批次尚未完成' }
  }
  for (const account of accounts) {
    if (String(account['state']) !== 'completed') return { ready: false, reason: `账号 ${String(account['accountId'] ?? '')} 尚未完成` }
    const completed = Array.isArray(account['completed']) ? account['completed'].map(object) : []
    const confirmed = completed.filter((item) => item['cartAdded'] === true && item['publishQueueStatus'] === 'published')
    const target = batchAccountTarget(batch, account)
    if (confirmed.length < target) {
      return { ready: false, reason: `账号 ${String(account['accountId'] ?? '')} 抖音发布确认不足 ${confirmed.length}/${target}` }
    }
  }
  return { ready: true, reason: '全账号抖音发布已确认完成' }
}

function jsonArg(value: unknown): string {
  return JSON.stringify(value)
}

async function saveStatus(
  queueId: number, status: string, reason: string, options: {
    stage?: string; videoCount?: number; assetIds?: number[]; uploadJobIds?: number[]
  } = {}
): Promise<void> {
  await stateCommand(
    'update', '--publish-queue-id', String(queueId), '--status', status,
    '--reason', reason.slice(0, 1800), '--stage', options.stage ?? status,
    '--video-count', String(options.videoCount ?? 0),
    '--asset-ids-json', jsonArg(options.assetIds ?? []),
    '--upload-job-ids-json', jsonArg(options.uploadJobIds ?? [])
  )
}

async function enabled(): Promise<boolean> {
  const settings = await stateCommand('settings-get')
  return settings['enabled'] === true
}

async function resumeCompletedReviewCollection(id: number, current: Json): Promise<boolean> {
  if (current['status'] !== 'completed' || activeQueueIds.has(id)) return false
  const qc = Number(current['qianchuanAccountId'])
  if (!Number.isSafeInteger(qc) || qc < 1) return false
  const account = safeId(current['accountId'], '素材任务账号 ID')
  const product = String(current['productId'] ?? '')
  const progress = await getPostPublishProductProgress(account, product, qc)
  if (progress['reviewBeforePublish'] !== true) return false
  const target = await getPromotionVideoQuota(account)
  const uploaded = Number(progress['receivedUniqueCount'] ?? 0)
  if (uploaded >= target || activeQueueIds.has(id)) return false
  await saveStatus(id, 'needs_fill', `按审核后投放模式继续准备素材，已上传 ${uploaded}/${target} 条。`, {
    stage: 'review_collection_resume', videoCount: uploaded
  })
  return true
}

function rows(value: unknown): Json[] {
  return Array.isArray(value) ? value.map(object) : []
}

async function fileSha256(path: string): Promise<string> {
  return new Promise((resolveHash, rejectHash) => {
    const hash = createHash('sha256')
    const stream = createReadStream(path)
    stream.on('data', (chunk) => hash.update(chunk))
    stream.on('error', rejectHash)
    stream.on('end', () => resolveHash(hash.digest('hex')))
  })
}

function canRetryBaiyingSearchNow(error: unknown): boolean {
  const message = String(error ?? '')
  return /\b11001\b/.test(message) &&
    !/平台明确提示频控|HTTP\s*429|请求频繁|访问频繁|操作频繁|验证码|扫码|安全验证|登录|未授权|无权限/.test(message)
}

async function requestPublishedCartTopUp(
  accountId: number, productId: string, download: Json | null,
  accountVideoLimit: number, remaining: number, allowExhausted: boolean, manualRetry = false
): Promise<{ reason: string; checkpoint?: CartDownloadCheckpoint }> {
  const retryAt = String(download?.['nextRetryAt'] ?? '')
  const downloadError = String(download?.['error'] ?? '')
  if (!allowExhausted && !manualRetry && cartDownloadRequiresManualAction(downloadError)) {
    return { reason: downloadError }
  }
  const retryNow = manualRetry && download?.['status'] === 'failed' && canRetryBaiyingSearchNow(download['error'])
  if (retryAt && retryAt > new Date().toLocaleString('sv-SE').replace(' ', 'T') && !retryNow) {
    return { reason: `百应下载等待自动重试：${retryAt}` }
  }
  const uniqueCount = Number(download?.['uniqueCount'] ?? 0)
  const target = Math.min(500, Math.max(accountVideoLimit, uniqueCount + remaining))
  if ((!allowExhausted && download?.['status'] === 'exhausted') || (download?.['status'] === 'completed' && uniqueCount >= target)) {
    return { reason: '' }
  }
  await scheduleCartVideoTopUp(accountId, productId, download, accountVideoLimit, remaining)
  return { reason: '', checkpoint: { status: String(download?.['status'] ?? ''), nextRetryAt: retryAt, uniqueCount } }
}

export async function runPostPublishQianchuanMaterialForQueue(
  queueId: number, trigger: TriggerSource = 'upload-finish', retry = false, target?: MaterialTarget
): Promise<Json> {
  const id = safeId(queueId, '发布队列 ID')
  if ([38, 39].includes(id)) return { ok: false, started: false, error: '此历史发布队列不参与素材编排' }
  if (activeQueueIds.has(id)) return { ok: true, started: false, reason: '本进程中该发布任务已在编排' }
  activeQueueIds.add(id)
  const downloadId = `postPublish:${id}`
  const canPrepare = (): Promise<boolean> => target ? Promise.resolve(true) : enabled()
  try {
    const initial = await stateCommand(
      retry ? 'retry' : 'begin', '--publish-queue-id', String(id), '--trigger', trigger,
      ...(target ? materialTargetArgs(target) : [])
    )
    const run = object(initial['run'])
    if (initial['shouldRun'] !== true) {
      return { ok: true, started: false, run }
    }
    if (initial['alreadyStarted'] === true) return { ok: true, started: false, run }
    sessionMaterialQueueIds.add(id)

    const accountId = safeId(run['accountId'], '发布队列账号 ID')
    const productId = String(run['productId'] ?? '').trim()
    const attempt = Math.max(1, Number(run['attemptCount'] ?? 1))
    if (!PRODUCT_ID.test(productId)) {
      await saveStatus(id, 'failed_query', '发布队列商品 ID 格式无效，未调用千川接口。', { stage: 'validate_product_id' })
      return { ok: false, status: 'failed_query', error: '发布队列商品 ID 格式无效' }
    }

    const localQianchuanId = safeId(run['qianchuanAccountId'], '已保存的千川广告主档案 ID')
    const principalAccountId = safeId(run['principalAccountId'], '已保存的主体千川账号 ID')
    const advertiserId = String(run['advertiserId'] ?? '').trim()
    if (!PRODUCT_ID.test(advertiserId)) {
      const reason = '素材任务缺少有效的广告主 ID 快照，需人工核对后再继续。'
      await saveStatus(id, 'blocked_binding', reason, { stage: 'binding_preflight' })
      return { ok: false, status: 'blocked_binding', error: reason }
    }

    if (!await canPrepare()) {
      const reason = '全局自动下视频开关已关闭；未查询、下载或入队。'
      await saveStatus(id, 'disabled', reason, { stage: 'feature_disabled' })
      return { ok: true, status: 'disabled', reason }
    }

    let remaining: number
    let accountVideoLimit: number
    let targetCount: number
    let uploadedUniqueCount: number
    let pendingCount: number
    try {
      const quota = await getPostPublishQuotaRemaining(accountId, productId)
      const progress = await getPostPublishProductProgress(accountId, productId, localQianchuanId)
      accountVideoLimit = await getPromotionVideoQuota(accountId)
      const limits = object(quota['limits'])
      const reviewMode = progress['reviewBeforePublish'] === true
      targetCount = reviewMode ? accountVideoLimit : Math.min(accountVideoLimit, Math.max(1, Number(limits['perProductVideos'] ?? 10)))
      uploadedUniqueCount = Math.max(0, Number(progress[reviewMode ? 'receivedUniqueCount' : 'uploadedUniqueCount'] ?? 0))
      pendingCount = Math.max(0, Number(progress[reviewMode ? 'scopedActiveUploadCount' : 'activePendingCount'] ?? 0))
      // Step17 入队时才按每日额度排期，准备不同的新素材无需等待额度释放。
      remaining = Math.max(0, targetCount - uploadedUniqueCount - pendingCount)
    } catch (error) {
      const reason = `无法读取 Step17 当日额度：${error instanceof Error ? error.message : String(error)}`
      await saveStatus(id, 'needs_review', reason, { stage: 'quota_preflight' })
      return { ok: false, status: 'needs_review', error: reason }
    }
    if (uploadedUniqueCount >= targetCount) {
      const reason = `已在千川确认 ${uploadedUniqueCount} 个不同远端素材 ID，达到本商品目标 ${targetCount}。`
      await saveStatus(id, 'completed', reason, { stage: 'remote_unique_complete', videoCount: uploadedUniqueCount })
      return { ok: true, status: 'completed', reason }
    }
    if (remaining < 1) {
      const reason = `千川已确认 ${uploadedUniqueCount}/${targetCount} 个不同素材，另有 ${pendingCount} 条新素材已排程或正在上传。`
      await saveStatus(id, 'awaiting_upload', reason, { stage: 'upload_wait', videoCount: uploadedUniqueCount })
      return { ok: true, status: 'awaiting_upload', reason }
    }

    if (!await canPrepare()) {
      const reason = '下载前检测到全局开关已关闭；未发起下载。'
      await saveStatus(id, 'disabled', reason, { stage: 'feature_disabled' })
      return { ok: true, status: 'disabled', reason }
    }

    // 下载逐条登记，先复用当前已归属本商品的素材。
    let progressStarted = false
    const ensureProgress = (): void => {
      if (progressStarted) return
      startMaterialDownload({ id: downloadId, source: 'postPublish', accountId, productId, status: 'preparing' })
      progressStarted = true
    }
    const reportScreening = (entry: MaterialScreeningDetail): void => {
      ensureProgress()
      recordMaterialScreening(downloadId, entry)
    }
    const reportWatermark = (assetId: unknown, reason: unknown): void => {
      const id = Number(assetId)
      if (!Number.isSafeInteger(id) || id < 1) return
      reportScreening({ kind: 'watermark', item: `素材 ID ${id}`,
        reason: typeof reason === 'string' && reason.trim() ? reason : '已确认移动水印' })
    }
    const specRejected = new Map<number, string>()
    const specUnavailable = new Map<number, string>()
    const rememberSpecResult = (assetId: unknown, code: unknown, reason: unknown): void => {
      const id = Number(assetId)
      if (!Number.isSafeInteger(id) || id < 1 || typeof reason !== 'string' || !reason) return
      if (code === 'video_spec') specRejected.set(id, reason)
      if (code === 'video_spec_unavailable') specUnavailable.set(id, reason)
    }
    const specSummary = (): string => {
      const rejected = specRejected.size ? `规格不合格 ${specRejected.size} 条（${specRejected.values().next().value}）` : ''
      const unavailable = specUnavailable.size ? `规格暂无法核对 ${specUnavailable.size} 条（${specUnavailable.values().next().value}）` : ''
      return [rejected, unavailable].filter(Boolean).join('；')
    }
    const enqueueAssets = async (assetIds: number[]): Promise<Json> => {
      const result = await enqueuePostPublishAssets(accountId, productId, localQianchuanId,
        principalAccountId, advertiserId, assetIds)
      for (const rejection of rows(result['rejected'])) {
        if (rejection['code'] === 'moving_watermark') reportWatermark(rejection['assetId'], rejection['reason'])
        rememberSpecResult(rejection['assetId'], rejection['code'], rejection['reason'])
      }
      return result
    }

    const previouslyQueuedVideoIds = new Set<string>()
    const videoIdPattern = new RegExp(`^${productId}_(\\d{8,25})_`)
    const findReusableAssets = async (paths?: ReadonlySet<string>, limit = remaining,
      attempted: ReadonlySet<number> = new Set()): Promise<number[]> => {
      const existing = await getPostPublishEligibleAssets(accountId)
      const productRows = rows(existing['rows']).filter((row) => row['sourceType'] === 'web_download' &&
        Number(row['accountId']) === accountId && String(row['productId'] ?? '') === productId)
      const scoped = paths ? productRows.filter((row) => paths.has(resolve(String(row['filePath'] ?? '')).toLowerCase())) : productRows
      for (const row of scoped) {
        if (row['reasonCode'] === 'moving_watermark') reportWatermark(row['assetId'], row['reason'])
        rememberSpecResult(row['assetId'], row['reasonCode'], row['reason'])
      }
      const candidates = scoped.filter((row) => row['eligible'] === true &&
        !attempted.has(Number(row['assetId'])) && !specRejected.has(Number(row['assetId'])) &&
        !specUnavailable.has(Number(row['assetId'])))
      const seenContent = new Set<string>()
      const anchors: Array<{ id: string; path: string }> = []
      for (const row of productRows) {
        if (!row['jobId']) continue
        const videoId = videoIdPattern.exec(String(row['fileName'] ?? ''))?.[1]
        if (videoId) previouslyQueuedVideoIds.add(videoId)
        const filePath = String(row['filePath'] ?? '')
        if (!filePath || !candidates.length) continue
        try {
          seenContent.add(await fileSha256(filePath))
          anchors.push({ id: `job:${row['jobId']}`, path: filePath })
        } catch (error) {
          // 已删除的旧文件仍用来源视频 ID 防重，继续比较剩余可读文件。
          if (object(error)['code'] !== 'ENOENT') throw error
        }
      }
      const uniqueAssets: Array<{ id: number; path: string }> = []
      const itemByAssetId = new Map<number, string>()
      for (const row of candidates) {
        const assetId = safeId(row['assetId'], '素材 ID')
        const videoId = videoIdPattern.exec(String(row['fileName'] ?? ''))?.[1]
        const item = videoId ? `视频 ID ${videoId}` : `素材 ID ${assetId}`
        if (videoId && previouslyQueuedVideoIds.has(videoId)) {
          reportScreening({ kind: 'duplicate', item, reason: '该来源视频已有千川上传任务' })
          continue
        }
        const filePath = String(row['filePath'] ?? '')
        const fingerprint = filePath ? await fileSha256(filePath) : `asset:${row['assetId']}`
        if (seenContent.has(fingerprint)) {
          reportScreening({ kind: 'duplicate', item, reason: '文件内容与已处理素材相同' })
          continue
        }
        seenContent.add(fingerprint)
        uniqueAssets.push({ id: assetId, path: filePath })
        itemByAssetId.set(assetId, item)
      }
      if (!uniqueAssets.length) return []
      const checked = await runScript('video_visual_dedupe.py', {
        internal: true,
        stdinJson: { anchors, candidates: uniqueAssets, limit },
        onEvent: () => undefined
      }).promise
      if (!checked.ok || !checked.result) throw new Error(checked.error ?? '视频画面去重未完成')
      const result = object(checked.result)
      if (result['ok'] !== true || !Array.isArray(result['acceptedIds'])) {
        throw new Error(String(result['error'] ?? '视频画面去重没有返回有效结果'))
      }
      const candidateIds = new Set(uniqueAssets.map((asset) => asset.id))
      const acceptedIds = result['acceptedIds'].map((value) => Number(value))
      if (acceptedIds.some((value) => !candidateIds.has(value))) {
        throw new Error('视频画面去重返回了不属于当前商品的素材')
      }
      if (Array.isArray(result['duplicates']) && result['duplicates'].length) {
        console.info(`[发布后素材] 账号 ${accountId} 商品 ${productId}：跳过 ${result['duplicates'].length} 条画面高度重复的视频`)
        for (const duplicate of rows(result['duplicates'])) {
          const item = itemByAssetId.get(Number(duplicate['assetId']))
          if (!item) continue
          const match = duplicate['matches']
          const matched = uniqueAssets.find((asset) => asset.id === match)?.path ??
            anchors.find((asset) => asset.id === match)?.path
          reportScreening({ kind: 'duplicate', item, reason: '复核已有素材时发现画面高度相似',
            overlap: typeof duplicate['overlap'] === 'number' ? duplicate['overlap'] : undefined,
            matched: matched ? basename(matched) : undefined })
        }
      }
      return acceptedIds
    }
    const prepareLocalUploads = async (paths?: ReadonlySet<string>, limit = remaining): Promise<{ jobs: Json[]; rejected: Json[] }> => {
      const jobs: Json[] = []
      const rejected: Json[] = []
      const attempted = new Set<number>()
      while (jobs.length < limit) {
        const assetIds = await findReusableAssets(paths, limit - jobs.length, attempted)
        if (!assetIds.length || !await canPrepare()) break
        assetIds.forEach(assetId => attempted.add(assetId))
        const enqueued = await enqueueAssets(assetIds)
        jobs.push(...rows(enqueued['jobs']))
        const failures = rows(enqueued['rejected'])
        rejected.push(...failures)
        if (!failures.some(item => ['video_spec', 'video_spec_unavailable'].includes(String(item['code'])))) break
      }
      return { jobs, rejected }
    }
    let local: { jobs: Json[]; rejected: Json[] }
    try {
      local = await prepareLocalUploads()
    } catch (error) {
      const reason = `无法复核或入队已下载素材：${error instanceof Error ? error.message : String(error)}`
      if (progressStarted) failActiveMaterialDownload(downloadId, reason)
      await saveStatus(id, 'needs_review', reason, { stage: 'existing_asset_check' })
      return { ok: false, status: 'needs_review', error: reason }
    }
    // 发布确认后用可用的百应会话补采，旧的耗尽记录可由手动重试重新核查。
    let baiyingRecoveryError = ''
    let manualDownloadCheckpoint: CartDownloadCheckpoint | undefined
    const requestMoreMaterial = async (shortage: number): Promise<void> => {
      if (shortage <= 0 || !await canPrepare()) return
      try {
        const downloadState = await getCartVideoDownloadStatus(accountId, productId)
        const request = await requestPublishedCartTopUp(accountId, productId, downloadState,
          accountVideoLimit, shortage, trigger === 'manual_retry', Boolean(target))
        baiyingRecoveryError = request.reason
        if (target) manualDownloadCheckpoint = request.checkpoint
      } catch (error) {
        baiyingRecoveryError = error instanceof Error ? error.message : String(error)
        console.warn(`[发布后素材] 百应补下载失败：账号 ${accountId}，商品 ${productId}，${baiyingRecoveryError}`)
      }
    }
    await requestMoreMaterial(remaining - local.jobs.length)
    if (!await canPrepare() && !local.jobs.length) {
      const reason = '自动素材准备已关闭，素材保留在本机等待后续操作。'
      await saveStatus(id, 'disabled', reason, { stage: 'feature_disabled_before_enqueue' })
      return { ok: true, status: 'disabled', reason }
    }
    if (local.jobs.length) {
      const jobs = local.jobs
      const accepted = jobs.length
      const acceptedAssetIds = jobs.map((job) => Number(job['assetId'])).filter((value) => Number.isSafeInteger(value) && value > 0)
      const uploadJobIds = jobs.map((job) => Number(job['id'])).filter((value) => Number.isSafeInteger(value) && value > 0)
      const shortage = Math.max(0, remaining - accepted)
      const reason = [`本轮合格并入队 ${accepted} 条，千川已回读 ${uploadedUniqueCount}/${targetCount} 条`,
        specSummary(), shortage ? `还缺 ${shortage} 条合格素材` : '', baiyingRecoveryError].filter(Boolean).join('；')
      if (progressStarted) updateMaterialDownload(downloadId, { status: 'skipped',
        reason })
      await saveStatus(id, 'awaiting_upload', reason, {
        stage: 'step17_enqueue_existing', videoCount: accepted,
        assetIds: acceptedAssetIds, uploadJobIds
      })
      return { ok: true, status: 'awaiting_upload', acceptedCount: accepted, assetIds: acceptedAssetIds, uploadJobIds,
        reason, manualDownloadCheckpoint }
    }

    const downloadState = await getCartVideoDownloadStatus(accountId, productId)
    if (downloadState) {
      const status = downloadState['status'] === 'exhausted' ? 'candidate_exhausted' : 'needs_fill'
      const detail = [specSummary(), String(downloadState['error'] ?? ''), baiyingRecoveryError].filter(Boolean)
      const reason = status === 'candidate_exhausted'
        ? `已检查的百应采集会话暂无更多可用同款视频；千川已回读 ${uploadedUniqueCount}/${targetCount} 条，另有 ${pendingCount} 条正在处理。${[...new Set(detail)].join('；')}`
        : `百应同款视频尚未补齐，本地累计 ${Number(downloadState['uniqueCount'] ?? 0)} 条；本轮合格入队 0 条，还缺 ${remaining} 条；千川已回读 ${uploadedUniqueCount}/${targetCount} 条。${[...new Set(detail)].join('；')}`
      if (progressStarted) updateMaterialDownload(downloadId, { status: 'skipped', reason })
      await saveStatus(id, status, reason, { stage: 'baiying_fill_wait', videoCount: uploadedUniqueCount })
      return { ok: true, status, reason, manualDownloadCheckpoint }
    }
    if (local.rejected.length && !specSummary()) {
      const reason = `本地素材未能入队：${String(local.rejected[0]['reason'] ?? '请核查素材归属或配额')}`
      if (progressStarted) updateMaterialDownload(downloadId, { status: 'skipped', reason })
      await saveStatus(id, 'needs_review', reason, { stage: 'existing_asset_enqueue' })
      return { ok: false, status: 'needs_review', error: reason }
    }

    ensureProgress()
    let accountName: string
    let resolvedAweme: { advertiserId: string; awemeId: string; awemeName: string }
    try {
      const listed = await runEngineCommand('account_manager.py', ['account-list'])
      if (!listed.ok) throw new Error(listed.error ?? '读取发布任务账号失败')
      const account = rows(object(listed.result)['accounts']).find(row => Number(row['id']) === accountId)
      if (!account) throw new Error(`发布任务账号 ${accountId} 不存在`)
      accountName = String(account['name'] ?? '').trim() || `账号-${accountId}`
      updateMaterialDownload(downloadId, { accountName })
      resolvedAweme = await resolveAuthorizedAweme(advertiserId, String(account['douyin_id'] ?? ''))
    } catch (error) {
      const reason = `千川授权预检未通过：${error instanceof Error ? error.message : String(error)}` +
        (baiyingRecoveryError ? `；百应同款素材补采失败：${baiyingRecoveryError}` : '')
      failActiveMaterialDownload(downloadId, reason)
      await saveStatus(id, 'blocked_auth', reason, { stage: 'authorization_preflight' })
      return { ok: false, status: 'blocked_auth', error: reason }
    }

    let videos
    try {
      videos = await queryPlayableVideos({
        advertiserId: resolvedAweme.advertiserId,
        productId,
        awemeId: resolvedAweme.awemeId,
        maxVideos: remaining,
        maxPages: 100,
        excludedVideoIds: previouslyQueuedVideoIds
      })
    } catch (error) {
      const reason = `千川视频查询失败：${error instanceof Error ? error.message : String(error)}`
      const authFailure = /授权|access.?token|token.*过期|无权限|not authorized/i.test(reason)
      failActiveMaterialDownload(downloadId, reason)
      await saveStatus(id, authFailure ? 'blocked_auth' : 'failed_query', reason, { stage: 'video_query' })
      return { ok: false, status: authFailure ? 'blocked_auth' : 'failed_query', error: reason }
    }
    if (!videos.length) {
      const reason = '千川接口在已授权抖音号与商品 ID 下没有返回可下载 HTTPS 视频。'
      updateMaterialDownload(downloadId, { status: 'skipped', reason })
      await saveStatus(id, 'skipped_no_video', reason, { stage: 'video_query', videoCount: 0 })
      return { ok: true, status: 'skipped_no_video', reason }
    }

    if (!await canPrepare()) {
      const reason = '下载任务创建前检测到全局开关已关闭；未发起下载。'
      updateMaterialDownload(downloadId, { status: 'skipped', reason })
      await saveStatus(id, 'disabled', reason, { stage: 'feature_disabled', videoCount: videos.length })
      return { ok: true, status: 'disabled', reason }
    }

    const folder = join(getDownloadDir(), safePathSegment(accountName, `账号-${accountId}`), dayFolder(), productId)
    mkdirSync(folder, { recursive: true })
    const timestamp = dateStamp()
    const tasks = videos.map((video, index) => {
      const videoId = safePathSegment(video.videoId || video.awemeItemId, `video-${index + 1}`)
      const serial = String((attempt - 1) * accountVideoLimit + index + 1).padStart(3, '0')
      return {
        id: `postpub-${id}-${attempt}-${index + 1}`,
        url: video.url,
        dest: join(folder, `${productId}_${videoId}_${serial}_${timestamp}.mp4`),
        account_id: accountId,
        product_id: productId,
        verify_video: true
      }
    })
    await saveStatus(id, 'running', `开始下载 ${tasks.length} 条；重试上限为每条 2 次（最多 3 次尝试）。`, {
      stage: 'download_started', videoCount: videos.length
    })
    const taskFiles = new Map(tasks.map((task, index) => {
      const videoId = videos[index]?.videoId || videos[index]?.awemeItemId
      return [task.id, { path: resolve(task.dest).toLowerCase(), index: index + 1,
        item: videoId ? `视频 ID ${videoId}` : `下载任务 ${task.id}` }]
    }))
    const registeredDownloads = new Set<string>()
    const registrationWarnings = new Set<string>()
    let downloadIssue = ''
    updateMaterialDownload(downloadId, { status: 'queued', targetCount: tasks.length })
    const earlyJobs: Json[] = []
    let enqueueTail = Promise.resolve()
    const downloadHandle = runScript('download_queue.py', {
      internal: true,
      args: ['--db', getClientPaths().databasePath, '--workers', '1', '--max-retries', '2', '--min-delay', '0', '--max-delay', '0'],
      stdinJson: tasks,
      onEvent: (event) => {
        const data = object(event)
        const tid = String(data['tid'] ?? '')
        const file = taskFiles.get(tid)
        if (!file) return
        if (data['type'] === 'asset_registration_warning') {
          registrationWarnings.add(tid)
          downloadIssue ||= String(data['message'] ?? '素材登记待核查')
        }
        reportMaterialDownloadFile(downloadId, data, file.index, tasks.length, file.item)
        if (data['type'] !== 'task') return
        if (data['status'] === 'failed') downloadIssue ||= String(data['message'] ?? '视频下载失败')
        if (data['status'] !== 'success') return
        // 下载器在登记完成后才发成功事件，登记异常会先发单独警告。
        if (!registrationWarnings.has(tid)) {
          registeredDownloads.add(tid)
          updateMaterialDownload(downloadId, { completedCount: registeredDownloads.size })
        }
        enqueueTail = enqueueTail.then(async () => {
          if (!await canPrepare()) return
          if (earlyJobs.length >= remaining) return
          const assets = await findReusableAssets(new Set([file.path]), 1)
          if (!assets.length) return
          const enqueued = await enqueueAssets(assets)
          earlyJobs.push(...rows(enqueued['jobs']))
        }).catch((error) => {
          // 事件入队失效时，下载结束后仍会对已登记素材做一次完整资格复核。
          console.warn(`[发布后素材] 队列 #${id} 单条下载入队暂缓：${String(error)}`)
        })
      }
    })
    const downloadOutcome = await downloadHandle.promise
    const result = object(downloadOutcome.result)
    const stats = object(result['data'] ?? result)
    const failedCount = Math.max(0, Number(stats['failed'] ?? (downloadOutcome.ok ? 0 : tasks.length)))
    const completedCount = registeredDownloads.size
    let downloadStatus: 'completed' | 'partial' | 'skipped' | 'failed' = 'failed'
    let downloadReason = downloadIssue || downloadOutcome.error || '本轮没有确认新入库的视频'
    if (completedCount === tasks.length) {
      downloadStatus = 'completed'
      downloadReason = ''
    } else if (completedCount > 0) {
      downloadStatus = 'partial'
      downloadReason = downloadIssue || `${tasks.length - completedCount} 条未确认新增入库`
    } else if (downloadOutcome.ok && Number(stats['skipped']) === tasks.length) {
      downloadStatus = 'skipped'
      downloadReason = '本轮文件已存在或被去重跳过'
    }
    updateMaterialDownload(downloadId, {
      status: downloadStatus, reason: downloadReason, completedCount,
      fileIndex: undefined, fileTotal: undefined, filePercent: undefined
    })
    await enqueueTail
    const expectedPaths = new Set([...taskFiles.values()].map(file => file.path))

    if (!await canPrepare()) {
      const reason = earlyJobs.length
        ? `下载期间全局开关已关闭，保留已入队的 ${earlyJobs.length} 条，剩余素材暂不入队。`
        : '下载已结束，但全局开关在过程中关闭；没有将素材加入 Step17。'
      await saveStatus(id, 'disabled', reason, { stage: 'feature_disabled_after_download', videoCount: videos.length })
      return { ok: true, status: 'disabled', reason }
    }

    let downloaded: { jobs: Json[]; rejected: Json[] } = { jobs: [], rejected: [] }
    if (earlyJobs.length < remaining) {
      try {
        downloaded = await prepareLocalUploads(expectedPaths, remaining - earlyJobs.length)
      } catch (error) {
        const reason = `下载完成后无法复核 Step17 资格：${error instanceof Error ? error.message : String(error)}`
        await saveStatus(id, 'needs_review', reason, { stage: 'eligible_read', videoCount: videos.length })
        return { ok: false, status: 'needs_review', error: reason }
      }
    }
    const jobs = [...earlyJobs, ...downloaded.jobs]
    const accepted = jobs.length
    const shortage = Math.max(0, remaining - accepted)
    const screening = specSummary()
    if (screening && shortage) await requestMoreMaterial(shortage)
    if (!accepted) {
      const failed = !downloadOutcome.ok || failedCount > 0
      const reason = screening
        ? [`本轮合格入队 0 条，还缺 ${shortage} 条`, screening, baiyingRecoveryError].filter(Boolean).join('；')
        : failed
        ? `下载器在每条最多 3 次尝试后未产生可入队素材；下载器错误：${downloadOutcome.error ?? '下载失败'}`
        : String(downloaded.rejected[0]?.['reason'] ?? '已下载文件未通过素材归属、来源或去重复核，未加入上传队列。')
      const status = screening ? 'needs_fill' : failed ? 'failed_download' : 'needs_review'
      await saveStatus(id, status, reason, {
        stage: screening ? 'video_spec_fill_wait' : failed ? 'download_failed' : 'asset_registration_check'
      })
      return screening ? { ok: true, status, reason, manualDownloadCheckpoint } : { ok: false, status, error: reason }
    }

    if (!await canPrepare()) {
      const reason = `全局开关已关闭，本轮已入队的 ${accepted} 条素材保留。`
      await saveStatus(id, 'disabled', reason, { stage: 'feature_disabled_after_download', videoCount: accepted,
        assetIds: jobs.map((job) => Number(job['assetId'])), uploadJobIds: jobs.map((job) => Number(job['id'])) })
      return { ok: true, status: 'disabled', reason }
    }

    const acceptedAssetIds = jobs.map((job) => Number(job['assetId'])).filter((value) => Number.isSafeInteger(value) && value > 0)
    const uploadJobIds = jobs.map((job) => Number(job['id'])).filter((value) => Number.isSafeInteger(value) && value > 0)
    const reason = [`本轮已下载 ${completedCount} 条，合格并入队 ${accepted} 条`, screening,
      failedCount ? `${failedCount} 条下载失败` : '', shortage ? `还缺 ${shortage} 条合格素材` : '',
      baiyingRecoveryError].filter(Boolean).join('；')
    await saveStatus(id, 'awaiting_upload', reason, {
      stage: 'step17_enqueue', videoCount: accepted, assetIds: acceptedAssetIds, uploadJobIds
    })
    return { ok: true, status: 'awaiting_upload', acceptedCount: accepted, assetIds: acceptedAssetIds, uploadJobIds, reason }
  } catch (error) {
    const reason = `发布后千川素材编排异常：${error instanceof Error ? error.message : String(error)}`
    failActiveMaterialDownload(downloadId, reason)
    try {
      const existing = object((await stateCommand('get', '--publish-queue-id', String(id)))['run'])
      if (Object.keys(existing).length && existing['status'] === 'running') {
        await saveStatus(id, 'needs_review', reason, { stage: 'orchestrator_exception' })
      }
    } catch { /* 状态库不可用时保留原异常日志，不影响已发布任务。 */ }
    console.error(`[发布后千川素材] 队列 #${id}：${reason}`)
    return { ok: false, error: reason }
  } finally {
    activeQueueIds.delete(id)
  }
}

/** 定时仅复用现有准备流程；不打开全局开关，不自动重试登录或未知提交结果。
 *
 * 千川待办按发布队列逐商品校验。这里不再等待“最近选品批次”的全局终态，
 * 因为待办入口已经只接受 platform_status=published 的队列；未发布、待核查
 * 或失败的商品仍会在引擎的逐商品校验处被拒绝。
 */
export async function prepareScheduledQianchuanMaterial(queueId: number): Promise<Json> {
  if (!await enabled()) return { ok: true, waiting: true, reason: '自动素材准备已关闭；开启后继续定时素材准备' }
  const current = object((await stateCommand('get', '--publish-queue-id', String(queueId)))['run'])
  const status = String(current['status'] ?? '')
  if (status === 'completed' && await resumeCompletedReviewCollection(queueId, current)) {
    return runPostPublishQianchuanMaterialForQueue(queueId, 'reconcile')
  }
  if (!status || status === 'enqueued' || status === 'running') {
    return runPostPublishQianchuanMaterialForQueue(queueId, 'reconcile')
  }
  if (status === 'disabled') return runPostPublishQianchuanMaterialForQueue(queueId, 'reconcile', true)
  // 等待补位仅在已有调度确认外部进展后恢复，防止每分钟重复查询/下载。
  if (['awaiting_upload', 'needs_fill', 'candidate_exhausted', 'blocked_binding'].includes(status)) {
    const due = await readDueMaterialRuns([queueId])
    if (due.some((item) => Number(item['publishQueueId']) === queueId)) {
      return runPostPublishQianchuanMaterialForQueue(queueId, 'reconcile', status === 'blocked_binding')
    }
  }
  return { ok: true, status, waiting: status !== 'completed', reason: current['reason'] ?? '' }
}

/** 跟踪本次发布后的下载进度和已登记的重试时间。 */
function watchPublishedCartDownload(
  queueId: number, accountId: number, productId: string, previousCount: number,
  handledRetryAt: string, delay = 5_000
): void {
  if (disposed || publishedDownloadWatches.has(queueId)) return
  const timer = setTimeout(() => {
    publishedDownloadWatches.delete(queueId)
    void (async () => {
      if (disposed || !await enabled()) return
      const download = await getCartVideoDownloadStatus(accountId, productId)
      const status = String(download?.['status'] ?? '')
      if (status === 'queued' || status === 'running') {
        watchPublishedCartDownload(queueId, accountId, productId, previousCount, handledRetryAt)
        return
      }
      if (!download) return
      const hasNewVideos = Number(download['uniqueCount'] ?? 0) > previousCount
      const retryAt = String(download['nextRetryAt'] ?? '')
      const retryTime = Date.parse(retryAt)
      const mayRetry = sessionPublishedQueueIds.has(queueId) && ['failed', 'partial'].includes(status) &&
        retryAt !== handledRetryAt && Number.isFinite(retryTime) &&
        !cartDownloadRequiresManualAction(download['error'])
      const retryDelay = retryTime - Date.now()
      if (!hasNewVideos && !mayRetry) return
      if (!hasNewVideos && retryDelay > 0) {
        watchPublishedCartDownload(queueId, accountId, productId, previousCount, handledRetryAt,
          Math.min(retryDelay, 60_000))
        return
      }
      const current = object((await stateCommand('get', '--publish-queue-id', String(queueId)))['run'])
      if (activeQueueIds.has(queueId)) {
        watchPublishedCartDownload(queueId, accountId, productId, previousCount, handledRetryAt)
        return
      }
      if (MATERIAL_WAITING_FOR_PROGRESS.includes(String(current['status']))) {
        firePostPublishQianchuanMaterial(queueId, 'reconcile', mayRetry && retryDelay <= 0 ? retryAt : handledRetryAt)
      }
    })().catch((error) => {
      console.warn(`[发布后素材] 队列 #${queueId} 下载状态读取失败：${String(error)}`)
    })
  }, delay)
  publishedDownloadWatches.set(queueId, timer)
}

/** 发布回执后的本机队列串行启动素材编排，结果继续落在原发布任务。 */
export function firePostPublishQianchuanMaterial(queueId: number, trigger: TriggerSource, handledRetryAt = ''): void {
  publishedPreparationTail = publishedPreparationTail.then(async () => {
    if (disposed || [38, 39].includes(queueId) || !await enabled()) return
    const current = object((await stateCommand('get', '--publish-queue-id', String(queueId)))['run'])
    const status = String(current['status'] ?? '')
    const eligible = trigger === 'reconcile' ? MATERIAL_WAITING_FOR_PROGRESS : ['enqueued']
    if (!eligible.includes(status)) return

    const accountId = safeId(current['accountId'], '发布队列账号 ID')
    const productId = String(current['productId'] ?? '')
    const download = await getCartVideoDownloadStatus(accountId, productId).catch((error) => {
      console.warn(`[发布后素材] 队列 #${queueId} 初始下载状态读取失败：${String(error)}`)
      return null
    })
    if (disposed) return
    const before = Number(download?.['uniqueCount'] ?? 0)
    const result = await runPostPublishQianchuanMaterialForQueue(queueId, trigger)
    const outcome = String(result['status'] ?? '')
    console.info(`[发布后千川素材] 队列 #${queueId} 编排结果：${outcome || '未领取'}`)
    if (MATERIAL_WAITING_FOR_PROGRESS.includes(outcome) || activeQueueIds.has(queueId)) {
      watchPublishedCartDownload(queueId, accountId, productId, before, handledRetryAt)
    }
  }).catch((error) => {
    console.error(`[发布后千川素材] 队列 #${queueId} 异步准备失败：${String(error)}`)
  })
}

/** 先登记已确认发布的待办，再启动准备，既有调度保留恢复能力。 */
export function queuePostPublishQianchuanMaterial(queueId: number, trigger: TriggerSource): void {
  if ([38, 39].includes(queueId)) return
  setImmediate(() => {
    void stateCommand('queue', '--publish-queue-id', String(safeId(queueId, '发布队列 ID')), '--trigger', trigger)
      .then((result) => {
        const run = object(result['run'])
        if (result['queued'] === true) sessionPublishedQueueIds.add(queueId)
        if (run['status'] === 'enqueued') {
          sessionMaterialQueueIds.add(queueId)
          firePostPublishQianchuanMaterial(queueId, trigger)
        }
      }).catch((error) => {
        console.error(`[发布后千川素材] 队列 #${queueId} 待办登记失败：${String(error)}`)
      })
  })
}

async function reconcileTick(): Promise<void> {
  if (disposed || reconcileRunning || !sessionMaterialQueueIds.size) return
  reconcileRunning = true
  try {
    if (!await enabled()) return
    await signalQianchuanReplacementCandidates()
    const due = await readDueMaterialRuns([...sessionMaterialQueueIds].filter((queueId) => !activeQueueIds.has(queueId)))
    for (const row of due) {
      const queueId = Number(row['publishQueueId'])
      if (sessionMaterialQueueIds.has(queueId) && !activeQueueIds.has(queueId)) {
        // 只有状态库已复核为唯一有效绑定的旧阻塞记录，才走显式重试路径。
        // 普通素材补位仍使用可幂等恢复的 begin，避免重复下载或重复入队。
        const retryBinding = row['status'] === 'blocked_binding'
        await runPostPublishQianchuanMaterialForQueue(queueId, 'reconcile', retryBinding)
      }
    }
  } catch (error) {
    console.warn(`[发布后素材] 补位检查失败：${error instanceof Error ? error.message : String(error)}`)
  } finally {
    reconcileRunning = false
  }
}

export function startPostPublishReconcileScheduler(): void {
  if (reconcileTimer) return
  reconcileTimer = setInterval(() => { void reconcileTick() }, 60_000)
  setTimeout(() => { void reconcileTick() }, 20_000)
}

export function disposePostPublishReconcileScheduler(): void {
  disposed = true
  if (reconcileTimer) clearInterval(reconcileTimer)
  reconcileTimer = null
  for (const timer of publishedDownloadWatches.values()) clearTimeout(timer)
  publishedDownloadWatches.clear()
  sessionMaterialQueueIds.clear()
  sessionPublishedQueueIds.clear()
}

export async function markQueuePublishedAndTrigger(queueId: number): Promise<Json> {
  const id = safeId(queueId, '发布队列 ID')
  const outcome = await runEngineCommand('publish_queue.py', [
    '--db', getClientPaths().databasePath, 'mark-published', '--id', String(id)
  ])
  if (!outcome.ok) throw new Error(outcome.error ?? '记录发布成功失败')
  const result = object(outcome.result)
  if (result['ok'] !== true) throw new Error(String(result['error'] ?? '记录发布成功失败'))
  if (result['platformStatus'] === 'published') queuePostPublishQianchuanMaterial(id, 'mark-published')
  return result
}

/** renderer 的 submit-finish 也走成功后通知；此入口只接受 published。 */
export function notifyPostPublishFinished(queueId: number, platformStatus: unknown, trigger: TriggerSource): Json {
  const id = safeId(queueId, '发布队列 ID')
  if (platformStatus === 'published') queuePostPublishQianchuanMaterial(id, trigger)
  return { ok: true, triggered: platformStatus === 'published' }
}

/** 同一个界面入口既能领取已登记待办，也能继续失败或新进展后的素材任务。 */
async function preparePostPublishMaterialOnRequest(id: number, target?: MaterialTarget): Promise<Json> {
  if (target) {
    const result = await stateCommand('check-targets', ...materialTargetArgs(target),
      '--publish-queue-ids-json', jsonArg([id]))
    const conflict = rows(result['rows'])[0]
    if (conflict) return { ok: false, error: conflict['reason'] }
  }
  const current = object((await stateCommand('get', '--publish-queue-id', String(id)))['run'])
  const status = String(current['status'] ?? '')
  if (status === 'completed' && await resumeCompletedReviewCollection(id, current)) {
    return runPostPublishQianchuanMaterialForQueue(id, 'reconcile', false, target)
  }
  if (status === 'running') {
    if (activeQueueIds.has(id)) return { ok: true, status, active: true, run: current }
    // 本进程没有执行者时交给状态库事务判断租期；不重置状态，也不走强制 retry。
    return runPostPublishQianchuanMaterialForQueue(id, 'reconcile', false, target)
  }
  if (status === 'completed') return { ok: true, status, run: current }
  if (status === 'awaiting_upload') {
    return target
      ? runPostPublishQianchuanMaterialForQueue(id, 'reconcile', false, target)
      : prepareScheduledQianchuanMaterial(id)
  }
  return runPostPublishQianchuanMaterialForQueue(id, 'manual_retry', Boolean(status && status !== 'enqueued'), target)
}

export function registerPostPublishQianchuanMaterialIpc(): void {
  ipcMain.handle('publish:markPublished', (_event, queueId: unknown) =>
    markQueuePublishedAndTrigger(safeId(queueId, '发布队列 ID')))
  ipcMain.handle('publish:postPublish:notify', (_event, params: { queueId: unknown; platformStatus: unknown }) =>
    notifyPostPublishFinished(safeId(params?.queueId, '发布队列 ID'), params?.platformStatus, 'renderer-submit-finish'))
  ipcMain.handle('qianchuan:postPublish:settings', () => stateCommand('settings-get'))
  ipcMain.handle('qianchuan:postPublish:setEnabled', async (_event, value: unknown) => {
    if (typeof value !== 'boolean') throw new Error('自动下视频开关值无效')
    return stateCommand('settings-set', '--enabled', value ? '1' : '0')
  })
  ipcMain.handle('qianchuan:postPublish:runs', (_event, allRows?: unknown) =>
    allRows === true ? stateCommand('list', '--all-rows') : stateCommand('list', '--limit', '30'))
  ipcMain.handle('qianchuan:postPublish:checkTargets', (_event, queueIds: unknown, rawTarget: unknown) => {
    if (!Array.isArray(queueIds) || queueIds.length > 500) throw new Error('本轮发布任务列表无效')
    const ids = queueIds.map((id) => safeId(id, '发布队列 ID'))
    const target = readMaterialTarget(rawTarget)
    return stateCommand('check-targets', ...materialTargetArgs(target), '--publish-queue-ids-json', jsonArg(ids))
  })
  ipcMain.handle('qianchuan:postPublish:retry', (_event, queueId: unknown, rawTarget?: unknown) =>
    preparePostPublishMaterialOnRequest(
      safeId(queueId, '发布队列 ID'), rawTarget === undefined ? undefined : readMaterialTarget(rawTarget)
    ))
}
