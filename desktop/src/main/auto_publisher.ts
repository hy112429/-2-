import { BrowserWindow } from 'electron'
import { appendFile, mkdir } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { getClientPaths, getDownloadDir } from './app-dirs'
import {
  DEFAULT_PUBLISH_JITTER_MAX_SECONDS,
  DEFAULT_PUBLISH_JITTER_MIN_SECONDS,
  PUBLISH_SCHEDULER_BASE_INTERVAL_MS,
  getNextPublishSchedulerDelayMs,
  readPublishJitterSeconds
} from './publish_scheduler'
import { runEngineCommand, type ScriptOutcome } from './engine'
import { commandManagedBrowser, recycleCompletedPublishBrowser, validateManagedProfilePath, type ManagedBrowserProgress } from './external_browser'
import { queuePostPublishQianchuanMaterial } from './post_publish_qianchuan_material'

export interface AutoPublishProgressPayload extends ManagedBrowserProgress {
  state: 'idle' | 'running' | 'succeeded' | 'warning' | 'failed'
  queueId?: number
  accountId?: number
  productName?: string
  updatedAt: string
  error?: string
  classification?: string
  canConfirmNoDraft?: boolean
  resourceAutoResume?: boolean
}

interface AutoPublishTask {
  id: number
  account_id: number
  product_id: string
  product_name: string
  product_url: string
  video_path: string
  description: string
  schedule_at: string
  platform_status?: string
  speech_model_wait_started_at?: string
}

interface ManualRetryTask {
  id: number
  accountId: number
  productId: string
  productName: string
  productUrl: string
  videoPath: string
  description: string
  autoPublish: boolean
}

export interface ManualRetryOptions {
  confirmedNotSubmitted?: boolean
  confirmedNoDraft?: boolean
}

let timer: ReturnType<typeof setTimeout> | null = null
let stopped = false
let firstSchedulerTick = true
let defaultInitialization: Promise<void> | null = null
let activeRun: { queueId: number | null; promise: Promise<void> } | null = null
let manualRetryPending = 0
let manualRetryWaiters: Array<() => void> = []
// 只拦截本进程已确认的登录/验证或页面满额；原任务重试成功后解除。
const creatorLoginBlockedAccounts = new Map<number, { classification: string; message: string }>()
const pageResourceWaits = new Map<number, { task: AutoPublishTask; eventId: number; receipt: Record<string, unknown> }>()
const sessionStart = new Date()
// 队列保存在本机时间。转换为同样的本地 ISO 格式，保留秒以识别启动前已到点的同分钟任务。
const sessionStartedAt = new Date(sessionStart.getTime() - sessionStart.getTimezoneOffset() * 60_000)
  .toISOString().slice(0, 19)
let currentProgress: AutoPublishProgressPayload = {
  state: 'idle',
  stage: '等待到期发布任务',
  updatedAt: new Date().toISOString()
}

function broadcastProgress(patch: Partial<AutoPublishProgressPayload>): void {
  currentProgress = { ...currentProgress, classification: undefined, resourceAutoResume: undefined, ...patch, updatedAt: new Date().toISOString() }
  for (const window of BrowserWindow.getAllWindows()) {
    if (!window.isDestroyed() && !window.webContents.isDestroyed()) {
      window.webContents.send('publish:autoProgress', currentProgress)
    }
  }
}

export function getAutoPublisherProgress(): AutoPublishProgressPayload {
  return { ...currentProgress }
}

function asRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' ? value as Record<string, unknown> : {}
}

function shouldRetryCreatorPublishOnFreshPage(
  result: Record<string, unknown>,
  queueId: number,
  accountId: number,
  productId: string
): boolean {
  return result.retryOnFreshPage === true &&
    ['CREATOR_VIDEO_IDENTITY_UNKNOWN', 'CREATOR_POST_MISSING', 'CREATOR_LAYOUT_BLOCKED'].includes(String(result.retryReason ?? '')) &&
    readCreatorPublishFailure(result, queueId, accountId, productId).confirmedNotSubmitted
}

function readCreatorPublishFailure(value: unknown, queueId: number, accountId: number, productId: string) {
  const outcome = asRecord(value)
  const result = asRecord(outcome.bridgeResult ?? outcome)
  const belongsToTask = result.queueId === queueId && result.accountId === accountId && result.productId === productId
  const confirmedNotSubmitted = belongsToTask && result.ok === false && result.submissionAttempted === false
  return {
    confirmedNotSubmitted,
    loginRequired: confirmedNotSubmitted &&
      ['CREATOR_LOGIN_REQUIRED', 'CREATOR_VERIFICATION_REQUIRED'].includes(String(result.classification))
      ? String(result.classification) : undefined,
    resourceWait: confirmedNotSubmitted && result.classification === 'BROWSER_PAGE_LIMIT',
    beforeFileSelection: confirmedNotSubmitted && result.fileSelectionAttempted === false,
    spokenEfficacyReview: confirmedNotSubmitted && result.classification === 'CREATOR_SPOKEN_EFFICACY_REVIEW',
    layoutBlocked: confirmedNotSubmitted && result.classification === 'CREATOR_LAYOUT_BLOCKED',
    cartRowChanged: confirmedNotSubmitted && result.classification === 'BAIYING_PUBLISH_ROW_CHANGED',
    preSubmitBlock: confirmedNotSubmitted && result.classification === 'CREATOR_PLATFORM_PUBLISH_QUOTA' ? 'platform_quota'
      : confirmedNotSubmitted && result.classification === 'CREATOR_PRODUCT_UNAVAILABLE' ? 'product_unavailable' : undefined,
    screenshotPath: belongsToTask && typeof result.screenshotPath === 'string' ? result.screenshotPath : ''
  }
}

/** 仅重试选文件前的明确失败；同一次上传锁内最多三次，不重新领取失败任务。 */
async function prepareCreatorWithRetry(
  task: AutoPublishTask,
  prepare: (attempt: number) => Promise<Record<string, unknown>>,
  canRetry: () => Promise<boolean>,
  report: (stage: string, extra: Partial<AutoPublishProgressPayload>) => void
): Promise<Record<string, unknown>> {
  for (let attempt = 0; ; attempt++) {
    let result: Record<string, unknown>
    let failure: unknown
    try {
      result = await prepare(attempt)
      if (result.ok === true) return result
      failure = result
    } catch (error) {
      failure = error
      result = asRecord(asRecord(error).bridgeResult)
    }
    const safe = result.classification === 'CREATOR_UPLOAD_CONTROL_MISSING' &&
      readCreatorPublishFailure(failure, task.id, task.account_id, task.product_id).confirmedNotSubmitted
    if (!safe || attempt >= 2 || !await canRetry()) {
      if (safe && attempt >= 2) {
        const suffix = '；已达到自动重试上限（2次），原任务保留待核查'
        if (failure instanceof Error) failure.message += suffix
        else result = { ...result, error: String(result.error ?? '上传控件未就绪') + suffix }
      }
      if (failure instanceof Error) throw failure
      return result
    }
    report('上传准备自动重试', {
      message: `上传控件暂未就绪，已确认未提交；正在重试 ${attempt + 1}/2。`,
      index: attempt + 1, total: 2, indeterminate: true
    })
  }
}

/** 上层只隔离已确认保存的单条发布故障。 */
function publishRecoveryFailureClassification(
  failure: ReturnType<typeof readCreatorPublishFailure> | undefined,
  checkpointSaved: boolean,
  failureStatus: string | undefined
): string | undefined {
  if (!checkpointSaved) return 'CREATOR_FRESH_CHECKPOINT_FAILED'
  if (failureStatus === 'submission_uncertain') return 'CREATOR_FRESH_SUBMISSION_UNCERTAIN'
  if (failure?.loginRequired) return failure.loginRequired
  if (failure?.resourceWait) return 'BROWSER_PAGE_LIMIT'
  if (failure?.spokenEfficacyReview && failureStatus === 'needs_review') return 'CREATOR_SPOKEN_EFFICACY_REVIEW'
  if (failure?.preSubmitBlock === 'product_unavailable' && failureStatus === 'isolated') return 'CREATOR_PRODUCT_UNAVAILABLE'
  if (failure?.preSubmitBlock === 'platform_quota' && failureStatus === 'not_uploaded') return 'CREATOR_PLATFORM_PUBLISH_QUOTA'
  return failure?.layoutBlocked ? 'CREATOR_LAYOUT_BLOCKED' : undefined
}

async function runQueueCommand(...args: string[]): Promise<Record<string, unknown>> {
  const paths = getClientPaths()
  const outcome: ScriptOutcome = await runEngineCommand('publish_queue.py', ['--db', paths.databasePath, ...args])
  if (!outcome.ok) throw new Error(outcome.error ?? '自动发布队列命令失败')
  const result = asRecord(outcome.result)
  if (result.ok === false) throw new Error(String(result.error ?? '自动发布队列命令失败'))
  return result
}

async function writeSchedulerDiagnostic(stage: string, details: Record<string, unknown> = {}): Promise<void> {
  try {
    const path = join(getClientPaths().dataDir, 'diagnostics', 'publish', 'scheduler.jsonl')
    await mkdir(dirname(path), { recursive: true })
    await appendFile(path, `${JSON.stringify({ at: new Date().toISOString(), stage, ...details })}\n`, 'utf8')
  } catch (error) {
    console.warn(`[发布调度] 诊断日志写入失败：${error instanceof Error ? error.message : String(error)}`)
  }
}

async function getProfilePath(accountId: number): Promise<string | undefined> {
  const paths = getClientPaths()
  const outcome = await runEngineCommand('selection_settings.py', [
    '--db', paths.databasePath, 'get', '--account-id', String(accountId)
  ])
  if (!outcome.ok) throw new Error(outcome.error ?? '读取账号浏览器配置失败')
  const result = asRecord(outcome.result)
  if (result.ok === false) throw new Error(String(result.error ?? '读取账号浏览器配置失败'))
  const settings = asRecord(result.settings)
  const account = asRecord(settings.account)
  const profilePath = account.browserProfilePath
  return typeof profilePath === 'string' && profilePath.trim() ? profilePath : undefined
}

async function resumePageResourceTasks(): Promise<void> {
  for (const [accountId, waiting] of [...pageResourceWaits]) {
    if (stopped || manualRetryPending > 0) return
    const current = () => !stopped && manualRetryPending === 0 && pageResourceWaits.get(accountId) === waiting
    const args = ['--id', String(waiting.task.id), '--receipt', JSON.stringify(waiting.receipt), '--event-id', String(waiting.eventId)]
    try {
      const checked = await runQueueCommand('page-resource-wait', 'check', ...args)
      if (!current()) continue
      if (checked.waiting !== true) { pageResourceWaits.delete(accountId); continue }
      if (checked.allowed !== true) continue
      const profilePath = await getProfilePath(accountId)
      if (!current()) continue
      const resources = await commandManagedBrowser('check-account-logins', { accountId, resourceOnly: true }, { profileKey: `account-${accountId}`, profilePath })
      if (!current() || resources.ok !== true || resources.available !== true) continue
      // 后端再次核对暂停、任务身份及原事件；检查期间改变的任务不能被重置。
      const resumed = await runQueueCommand('page-resource-wait', 'resume', ...args)
      if (!current() || resumed.resumed !== true) continue
      pageResourceWaits.delete(accountId)
      broadcastProgress({ state: 'running', queueId: waiting.task.id, accountId,
        stage: '页面资源已释放', classification: 'BROWSER_PAGE_RESUMED', resourceAutoResume: true,
        message: '正在恢复原发布任务，不重新生成任务。', error: undefined, indeterminate: true })
      await publishOneDueTask(waiting.task.id)
    } catch (error) {
      console.warn(`[发布调度] 页面资源等待保留：${error instanceof Error ? error.message : String(error)}`)
    }
  }
}

async function publishOneDueTask(
  requestedQueueId?: number, immediate = false, skippedModelWaitIds: ReadonlySet<number> = new Set()
): Promise<number | void> {
  let task: AutoPublishTask | null = null
  let uploadStarted = false
  let failureCheckpointSaved = false
  let finalSubmitStageReached = false
  let submissionMayHaveBeenAttempted = false
  let submissionAttemptKnown = false
  let submissionStarted = false
  let failedSubmissionResult: Record<string, unknown> | undefined
  let preparedScreenshotPath = ''
  let stage = immediate ? '校验马上发布任务' : '读取到期自动发布任务'
  const reportStage = (nextStage: string, extra: Partial<AutoPublishProgressPayload> = {}): void => {
    stage = nextStage
    if (!task) return
    broadcastProgress({
      state: 'running',
      queueId: task.id,
      accountId: task.account_id,
      productName: task.product_name,
      stage: nextStage,
      message: '',
      percent: undefined,
      indeterminate: true,
      error: undefined,
      ...extra
    })
  }
  try {
    const next = immediate
      ? await runQueueCommand('publish-now', '--id', String(requestedQueueId), '--preview')
      : await runQueueCommand(
          'auto-next',
          ...(requestedQueueId === undefined
            ? ['--session-started-at', sessionStartedAt,
              ...Array.from(skippedModelWaitIds, (id) => ['--skip-model-wait-id', String(id)]).flat()]
            : ['--id', String(requestedQueueId)])
        )
    const skippedStaleTasks = Array.isArray(next.staleTasksSkipped)
      ? next.staleTasksSkipped.map((value) => asRecord(value))
      : []
    if (skippedStaleTasks.length > 0) {
      const summary = skippedStaleTasks
        .map((row) => `#${String(row.id ?? '?')} ${String(row.productName ?? '商品')}`)
        .join('、')
      await writeSchedulerDiagnostic('overdue_tasks_skipped', {
        count: skippedStaleTasks.length,
        taskIds: skippedStaleTasks.map((row) => Number(row.id)).filter(Number.isInteger),
        policy: 'catchup_max_late_hours'
      })
      broadcastProgress({
        state: 'warning',
        stage: '逾期计划已跳过',
        message: `按本机补发期限设置，${skippedStaleTasks.length} 条过期计划已跳过，未执行平台操作：${summary}`,
        percent: 100,
        indeterminate: false,
        error: undefined
      })
    }
    if (!next.task) {
      const deferred = asRecord(next.deferred)
      if (typeof deferred.schedule_at === 'string' && Number.isInteger(deferred.id)) {
        broadcastProgress({
          state: 'warning', queueId: Number(deferred.id), accountId: Number(deferred.account_id),
          stage: '发布额度顺延', classification: 'PUBLISH_QUOTA_DEFERRED',
          message: `今日发布额度已满，原任务顺延至 ${deferred.schedule_at.replace('T', ' ')}。`,
          indeterminate: false, error: undefined
        })
        return
      }
      if (requestedQueueId !== undefined) {
        const message = next.autoPublishEnabled === false
          ? '全自动发布当前已关闭；任务保留在队列中，没有触发抖音操作。'
          : `队列任务 #${requestedQueueId} 当前不可立即执行；任务保留在队列中，没有触发抖音操作。`
        broadcastProgress({
          state: 'failed',
          queueId: requestedQueueId,
          stage: '自动发布未启动',
          message,
          error: message,
          indeterminate: false
        })
      }
      return
    }
    task = asRecord(next.task) as unknown as AutoPublishTask
    if (!Number.isInteger(task.id) || !Number.isInteger(task.account_id)) {
      throw new Error('自动发布队列返回的任务或账号 ID 无效')
    }
    const resourceBlock = pageResourceWaits.get(task.account_id)
    if (resourceBlock && !immediate) {
      if (requestedQueueId !== undefined) broadcastProgress({ state: 'warning', queueId: task.id, accountId: task.account_id,
        stage: '等待浏览器页面资源', classification: 'BROWSER_PAGE_LIMIT',
        resourceAutoResume: resourceBlock.task.id === task.id,
        message: '原任务已保留；页面资源释放后自动恢复，同账号后续任务等待。', error: undefined, indeterminate: false })
      return requestedQueueId === undefined ? task.id : undefined
    }
    const loginBlock = creatorLoginBlockedAccounts.get(task.account_id)
    if (loginBlock && !immediate) {
      if (requestedQueueId !== undefined) broadcastProgress({
        state: loginBlock.classification === 'BROWSER_PAGE_LIMIT' ? 'warning' : 'failed',
        queueId: task.id, accountId: task.account_id, productName: task.product_name,
        stage: loginBlock.classification === 'BROWSER_PAGE_LIMIT' ? '等待浏览器页面资源' : '等待当前账号登录或验证', classification: loginBlock.classification,
        message: loginBlock.message, error: loginBlock.message, indeterminate: false
      })
      // 指定任务原样保留；后台扫描沿用现有排除ID参数继续找其他账号。
      return requestedQueueId === undefined ? task.id : undefined
    }
    // 仅兼容旧队列的等待字段，不检查或加载模型。
    const legacyQueueArgs = ['--speech-model-ready']
    if (immediate || task.speech_model_wait_started_at) {
      const checked = await runQueueCommand(immediate ? 'publish-now' : 'auto-next', '--id', String(task.id), ...legacyQueueArgs)
      const latest = asRecord(checked.task)
      if (latest.id !== task.id || latest.account_id !== task.account_id ||
          latest.video_path !== task.video_path || latest.platform_status !== task.platform_status) {
        const deferred = asRecord(checked.deferred)
        broadcastProgress({
          state: 'warning', queueId: task.id, accountId: task.account_id, productName: task.product_name,
          stage: deferred.id === task.id ? '发布额度顺延' : '原任务暂未领取',
          message: deferred.id === task.id && typeof deferred.schedule_at === 'string'
            ? `原任务已顺延至 ${deferred.schedule_at.replace('T', ' ')}，检查点保留。`
            : '任务条件已变化，请刷新后继续核对。',
          classification: deferred.id === task.id ? 'PUBLISH_QUOTA_DEFERRED' : undefined,
          indeterminate: false, error: undefined
        })
        return
      }
      task = latest as unknown as AutoPublishTask
    }
    const scheduledAtMs = new Date(task.schedule_at).getTime()
    const latenessMs = Number.isFinite(scheduledAtMs) ? Math.max(0, Date.now() - scheduledAtMs) : null
    if (latenessMs !== null && latenessMs > 0) {
      await writeSchedulerDiagnostic('overdue_task_selected', {
        queueId: task.id,
        accountId: task.account_id,
        scheduleAt: task.schedule_at,
        latenessMs,
        startupCheck: firstSchedulerTick
      })
    }
    reportStage(immediate ? '已通过校验，开始马上发布' : '已到计划时间，开始处理发布任务', {
      message: `商品：${task.product_name}`
    })

    const resumePreparedPost = task.platform_status === 'uploaded_waiting_publish'
    if (resumePreparedPost) failureCheckpointSaved = true
    reportStage('读取账号专属浏览器配置')
    const profilePath = await getProfilePath(task.account_id)
    validateManagedProfilePath(`account-${task.account_id}`, profilePath)
    const reviewSettings = await runQueueCommand('auto-settings', 'get')
    let manualReviewEnabled = reviewSettings.manualReviewEnabled === true

    if (!resumePreparedPost) {
      reportStage('锁定自动发布任务')
      const started = await runQueueCommand('upload-start', '--id', String(task.id),
        ...(!immediate && task.speech_model_wait_started_at ? ['--defer-model-wait'] : []),
        ...(task.platform_status === 'needs_review' ? ['--cart-row-retry'] : []), ...legacyQueueArgs)
      if (started.ok !== true) throw new Error(String(started.error ?? '无法锁定自动发布任务'))
      if (started.deferred === true) {
        if (started.id !== task.id || started.accountId !== task.account_id ||
            started.platformStatus !== 'not_uploaded' || typeof started.scheduleAt !== 'string') {
          throw new Error('上传顺延回执与当前任务或账号不匹配')
        }
        broadcastProgress({
          state: 'warning', queueId: task.id, accountId: task.account_id,
          stage: '发布额度顺延', classification: 'PUBLISH_QUOTA_DEFERRED',
          message: `原任务已顺延至 ${started.scheduleAt.replace('T', ' ')}，检查点保留。`,
          indeterminate: false, error: undefined
        })
        return
      }
      uploadStarted = true
      if (Number(started.id) !== task.id || Number(started.accountId) !== task.account_id) {
        throw new Error('上传锁定回执与当前任务或账号不匹配；任务已转待核查')
      }

      reportStage(manualReviewEnabled ? '上传视频并等待人工复核' : '上传视频、关联商品并准备发布')
      const preparingTask = task
      const prepared = await prepareCreatorWithRetry(preparingTask, (attempt) => commandManagedBrowser('prepare-douyin-publish', {
        accountId: preparingTask.account_id,
        queueId: preparingTask.id,
        productId: String(started.productId ?? preparingTask.product_id),
        productName: String(started.productName ?? preparingTask.product_name),
        productUrl: String(started.productUrl ?? preparingTask.product_url),
        videoPath: String(started.videoPath ?? preparingTask.video_path),
        description: String(started.description ?? preparingTask.description ?? preparingTask.product_name),
        selectionSettingsDbPath: getClientPaths().databasePath,
        autoPublish: false,
        publishMode: 'prepare',
        ...(attempt > 0 ? { forceFreshPage: true, preserveExistingDraft: false } : {})
      }, {
        profileKey: `account-${preparingTask.account_id}`,
        profilePath
      }, (progress: ManagedBrowserProgress) => {
        if (progress.stage === '提交抖音发布') finalSubmitStageReached = true
        reportStage(progress.stage, {
          message: progress.message ?? '',
          percent: progress.percent,
          indeterminate: progress.indeterminate,
          index: progress.index,
          total: progress.total
        })
      }), async () => {
        if (stopped || manualRetryPending > 0) return false
        const settings = await runQueueCommand('auto-settings', 'get')
        if (settings.autoPublishEnabled !== true) return false
        manualReviewEnabled = settings.manualReviewEnabled === true
        const outcome = await runEngineCommand('selection_recovery.py', [
          '--db', getClientPaths().databasePath, 'batch', 'recent'
        ])
        const result = asRecord(outcome.result)
        if (!outcome.ok || result.ok === false) return false
        const batch = asRecord(result.batch)
        const paused = asRecord(asRecord(batch.payload).manualPause).active === true
        const accounts = Array.isArray(batch.accounts) ? batch.accounts.map(asRecord) : []
        return !stopped && manualRetryPending === 0 &&
          !(paused && accounts.some(account => account.accountId === preparingTask.account_id))
      }, reportStage)
      preparedScreenshotPath = typeof prepared.screenshotPath === 'string' ? prepared.screenshotPath : ''

      if (
        prepared.isolated === true &&
        prepared.classification === 'PUBLISH_VERIFY_OTHER_ROW_ISOLATED' &&
        task.platform_status !== 'needs_review' &&
        String(prepared.productId ?? '') === String(started.productId ?? task.product_id)
      ) {
        const warning = String(prepared.warning ?? prepared.error ?? '百应商品核验重查耗尽，本任务已隔离；未上传视频。')
        reportStage('保存商品核验隔离记录', { message: warning })
        const isolated = await runQueueCommand('upload-isolate', '--id', String(task.id), '--error', warning,
          ...(preparedScreenshotPath ? ['--screenshot-path', preparedScreenshotPath] : []))
        if (isolated.ok !== true || isolated.isolated !== true) {
          throw new Error(String(isolated.error ?? '商品核验隔离检查点未能保存'))
        }
        failureCheckpointSaved = true
        broadcastProgress({
          state: 'warning',
          queueId: task.id,
          accountId: task.account_id,
          productName: task.product_name,
          stage: '商品核验已隔离',
          message: warning,
          percent: 100,
          indeterminate: false,
          error: undefined
        })
        console.warn(`[自动发布] 任务 #${task.id} 已隔离，队列继续；${warning}`)
        return
      }

      if (
        prepared.isolated === true &&
        prepared.classification === 'CREATOR_COVER_REQUIRED_ISOLATED' &&
        Number(prepared.queueId) === task.id &&
        String(prepared.productId ?? '') === String(started.productId ?? task.product_id)
      ) {
        const warning = String(prepared.warning ?? prepared.error ?? '平台要求封面，当前任务已隔离；未记录为发布成功。')
        reportStage('平台封面要求已隔离', { message: warning })
        const isolated = await runQueueCommand('upload-isolate', '--id', String(task.id), '--error', warning,
          ...(preparedScreenshotPath ? ['--screenshot-path', preparedScreenshotPath] : []))
        if (isolated.ok !== true || isolated.isolated !== true) {
          throw new Error(String(isolated.error ?? '平台封面隔离检查点未能保存'))
        }
        failureCheckpointSaved = true
        broadcastProgress({
          state: 'warning',
          queueId: task.id,
          accountId: task.account_id,
          productName: task.product_name,
          stage: '平台封面要求已隔离',
          message: warning,
          percent: 100,
          indeterminate: false,
          error: undefined
        })
        console.warn(`[自动发布] 任务 #${task.id} 因平台缺封面要求已隔离，队列继续；${warning}`)
        return
      }

      if (prepared.ok !== true) {
        if (prepared.classification === 'BAIYING_PUBLISH_ROW_CHANGED' ||
            prepared.classification === 'CREATOR_SPOKEN_EFFICACY_REVIEW') failedSubmissionResult = prepared
        if (typeof prepared.submissionAttempted === 'boolean') {
          submissionMayHaveBeenAttempted = prepared.submissionAttempted
          submissionAttemptKnown = true
        } else if (finalSubmitStageReached) {
          // CDP 在最终提交阶段断开且没有明确结果时，按可能已点击处理，禁止回到上传重试。
          submissionMayHaveBeenAttempted = true
        }
        throw new Error(String(prepared.error ?? '创作者中心自动发布未完成'))
      }
      const preparedForSubmit = prepared.prepareOnly === true &&
        prepared.submissionAttempted === false &&
        prepared.manualPublishRequired === true &&
        prepared.platformStatus === 'uploaded_waiting_publish'
      if (!preparedForSubmit) {
        throw new Error('准备阶段未返回明确的待发布检查点；未点击最终发布，任务转待核查')
      }
      const held = await runQueueCommand(
        'upload-finish', '--id', String(task.id), '--status', 'uploaded_waiting_publish',
        '--product-url', String(prepared.productUrl ?? started.productUrl ?? task.product_url)
      )
      if (held.ok !== true) throw new Error(String(held.error ?? '上传准备检查点未能保存'))
      if (prepared.accountId === task.account_id && prepared.queueId === task.id && prepared.productId === task.product_id) {
        creatorLoginBlockedAccounts.delete(task.account_id)
      }
      failureCheckpointSaved = true
    }
    if (manualReviewEnabled) {
      broadcastProgress({
        state: 'warning', queueId: task.id, accountId: task.account_id,
        productName: task.product_name, stage: '待人工复核',
        message: '视频和商品已准备；未点击最终发布，请在发布队列核对后手动发布。',
        percent: 100, indeterminate: false, error: undefined
      })
      return
    }
    reportStage('锁定最终发布提交', { message: '准备检查点已保存，正在原子锁定本次唯一提交' })
    const submitStarted = await runQueueCommand('submit-start', '--id', String(task.id), '--defer', ...legacyQueueArgs)
    if (submitStarted.ok !== true) throw new Error(String(submitStarted.error ?? '无法锁定最终发布提交'))
    if (submitStarted.deferred === true && submitStarted.id === task.id && submitStarted.accountId === task.account_id &&
        typeof submitStarted.scheduleAt === 'string' &&
        submitStarted.platformStatus === 'uploaded_waiting_publish') {
      broadcastProgress({
        state: 'warning', queueId: task.id, accountId: task.account_id, productName: task.product_name,
        stage: '发布额度顺延', classification: 'PUBLISH_QUOTA_DEFERRED',
        message: `原投稿已准备，顺延到 ${submitStarted.scheduleAt.replace('T', ' ')} 发布。`,
        indeterminate: false, error: undefined
      })
      return
    }
    submissionStarted = true
    failureCheckpointSaved = false
    if (submitStarted.deferred === true || Number(submitStarted.id) !== task.id || Number(submitStarted.accountId) !== task.account_id) {
      throw new Error('发布提交锁定回执与当前任务或账号不匹配；任务已转待核查')
    }
    reportStage('提交抖音发布', { message: '只提交已准备的投稿，不重新上传或关联商品' })
    let submitted = await commandManagedBrowser('submit-douyin-publish', {
      accountId: task.account_id,
      queueId: task.id,
      productId: String(submitStarted.productId ?? task.product_id),
      productName: String(submitStarted.productName ?? task.product_name),
      productUrl: String(submitStarted.productUrl ?? task.product_url),
      videoPath: String(submitStarted.videoPath ?? task.video_path),
      description: String(submitStarted.description ?? task.description ?? task.product_name),
      selectionSettingsDbPath: getClientPaths().databasePath,
      respectManualReview: false,
      publishMode: 'submit'
    }, {
      profileKey: `account-${task.account_id}`,
      profilePath
    }, (progress: ManagedBrowserProgress) => {
      reportStage(progress.stage, {
        message: progress.message ?? '',
        percent: progress.percent,
        indeterminate: progress.indeterminate,
        index: progress.index,
        total: progress.total
      })
    })
    if (shouldRetryCreatorPublishOnFreshPage(submitted, task.id, task.account_id, task.product_id)) {
      await writeSchedulerDiagnostic('creator_fresh_page_retry', {
        queueId: task.id,
        accountId: task.account_id,
        productId: task.product_id,
        reason: String(submitted.retryReason ?? 'CREATOR_VIDEO_IDENTITY_UNKNOWN'),
        submissionAttempted: false,
        policy: 'one_in_run_before_queue_checkpoint'
      })
      reportStage('新开投稿页重试发布', {
        message: '旧投稿页未点击发布；正在同账号新开页面重新上传并核对'
      })
      preparedScreenshotPath = ''
      submitted = await commandManagedBrowser('prepare-douyin-publish', {
        accountId: task.account_id,
        queueId: task.id,
        productId: String(submitStarted.productId ?? task.product_id),
        productName: String(submitStarted.productName ?? task.product_name),
        productUrl: String(submitStarted.productUrl ?? task.product_url),
        videoPath: String(submitStarted.videoPath ?? task.video_path),
        description: String(submitStarted.description ?? task.description ?? task.product_name),
        selectionSettingsDbPath: getClientPaths().databasePath,
        autoPublish: true,
        publishMode: 'submit',
        forceFreshPage: true,
        preserveExistingDraft: false
      }, {
        profileKey: `account-${task.account_id}`,
        profilePath
      }, (progress: ManagedBrowserProgress) => {
        reportStage(`新页重试：${progress.stage}`, {
          message: progress.message ?? '',
          percent: progress.percent,
          indeterminate: progress.indeterminate,
          index: progress.index,
          total: progress.total
        })
      })
    }
    if (submitted.ok !== true) {
      failedSubmissionResult = submitted
      throw new Error(String(submitted.error ?? '创作者中心未确认最终发布提交'))
    }
    const platformStatus = String(submitted.platformStatus ?? '')
    const receiptMismatches: string[] = []
    if (Number(submitted.accountId) !== task.account_id) receiptMismatches.push('账号 ID')
    if (Number(submitted.queueId) !== task.id) receiptMismatches.push('队列任务 ID')
    if (String(submitted.productId ?? '') !== task.product_id) receiptMismatches.push('商品 ID')
    if (!['published', 'submitted_review'].includes(platformStatus)) receiptMismatches.push('平台状态')
    if (receiptMismatches.length > 0) {
      await writeSchedulerDiagnostic('platform_receipt_mismatch', {
        queueId: task.id,
        accountId: task.account_id,
        productId: task.product_id,
        expectedPlatformStatus: ['published', 'submitted_review'],
        receivedAccountId: submitted.accountId ?? null,
        receivedQueueId: submitted.queueId ?? null,
        receivedProductId: submitted.productId ?? null,
        receivedPlatformStatus: platformStatus,
        mismatches: receiptMismatches
      })
      throw new Error(`平台回执字段不一致（${receiptMismatches.join('、')}）；任务转待核查`)
    }

    reportStage('保存平台发布回执', { message: `平台状态：${platformStatus}` })
    const finished = await runQueueCommand(
      'submit-finish', '--id', String(task.id), '--status', platformStatus,
      ...(preparedScreenshotPath ? ['--screenshot-path', preparedScreenshotPath] : [])
    )
    if (finished.ok !== true) throw new Error(String(finished.error ?? '平台已处理，但无法保存发布回执'))
    failureCheckpointSaved = true
    if (platformStatus === 'published') queuePostPublishQianchuanMaterial(task.id, 'submit-finish')
    broadcastProgress({
      state: 'succeeded',
      queueId: task.id,
      accountId: task.account_id,
      productName: task.product_name,
      stage: platformStatus === 'published' ? '发布成功' : '已提交平台审核',
      message: '平台回执已保存到本地队列',
      percent: 100,
      indeterminate: false,
      error: undefined
    })
    console.info(`[自动发布] 任务 #${task.id} 已保存平台状态：${platformStatus}`)
    creatorLoginBlockedAccounts.delete(task.account_id)
    if (platformStatus === 'published') await recycleCompletedPublishBrowser(
      { profileKey: `account-${task.account_id}`, profilePath },
      { accountId: task.account_id, queueId: task.id, productId: task.product_id })
  } catch (error) {
    const message = `${stage}失败：${error instanceof Error ? error.message : String(error)}`
    if (task?.speech_model_wait_started_at && !uploadStarted && !submissionStarted) {
      broadcastProgress({
        state: 'warning', queueId: task.id, accountId: task.account_id, productName: task.product_name,
        stage: '原任务暂未领取', message, indeterminate: false, error: undefined
      })
      return
    }
    const submitFailure = task
      ? readCreatorPublishFailure(failedSubmissionResult ?? error, task.id, task.account_id, task.product_id)
      : undefined
    const automaticResourceWait = !immediate && uploadStarted && !submissionStarted &&
      task?.platform_status === 'not_uploaded' && submitFailure?.resourceWait && submitFailure.beforeFileSelection
    if (task && (submitFailure?.loginRequired || submitFailure?.resourceWait && !automaticResourceWait)) {
      creatorLoginBlockedAccounts.set(task.account_id, { classification: submitFailure.loginRequired ?? 'BROWSER_PAGE_LIMIT', message })
    }
    let failureStatus: string | undefined
    let nextSchedule = ''
    let cartRowRetryPending = false
    if (submitFailure?.screenshotPath) preparedScreenshotPath = submitFailure.screenshotPath
    if (task) {
      try {
        if (automaticResourceWait && task) {
          const receipt = { accountId: task.account_id, productId: task.product_id, videoPath: task.video_path,
            classification: 'BROWSER_PAGE_LIMIT', fileSelectionAttempted: false, submissionAttempted: false }
          const saved = await runQueueCommand('page-resource-wait', 'hold', '--id', String(task.id), '--receipt', JSON.stringify(receipt))
          failureCheckpointSaved = saved.waiting === true && saved.id === task.id && Number.isInteger(saved.eventId)
          failureStatus = 'needs_review'
          if (failureCheckpointSaved) pageResourceWaits.set(task.account_id, { task, eventId: Number(saved.eventId), receipt })
        } else if ((submissionStarted || !failureCheckpointSaved && uploadStarted) && submitFailure?.preSubmitBlock) {
          const saved = await runQueueCommand(
            'pre-submit-block', '--id', String(task.id), '--from-status', submissionStarted ? 'submitting' : 'uploading',
            '--result', submitFailure.preSubmitBlock, '--error', message,
            ...(preparedScreenshotPath ? ['--screenshot-path', preparedScreenshotPath] : [])
          )
          failureStatus = submitFailure.preSubmitBlock === 'platform_quota' ? 'not_uploaded' : 'isolated'
          failureCheckpointSaved = saved.ok === true && saved.id === task.id && saved.platformStatus === failureStatus
          if (failureCheckpointSaved && typeof saved.scheduleAt === 'string') nextSchedule = saved.scheduleAt
        } else if (submissionStarted) {
          // A timeout can lose both progress and the final result. Only a matching negative receipt reopens submission.
          failureStatus = submitFailure?.confirmedNotSubmitted
            ? submitFailure.spokenEfficacyReview ? 'needs_review' : 'uploaded_waiting_publish'
            : 'submission_uncertain'
          const checkpoint = await runQueueCommand(
            'submit-finish', '--id', String(task.id), '--status', failureStatus, '--error', message,
            ...(typeof preparedScreenshotPath === 'string' && preparedScreenshotPath ? ['--screenshot-path', preparedScreenshotPath] : [])
          )
          failureCheckpointSaved = checkpoint.ok === true && checkpoint.id === task.id &&
            checkpoint.platformStatus === failureStatus
        } else if (!failureCheckpointSaved && uploadStarted) {
          failureStatus = submissionMayHaveBeenAttempted || (finalSubmitStageReached && !submissionAttemptKnown)
            ? 'submission_uncertain'
            : finalSubmitStageReached
              ? 'uploaded_waiting_publish'
              : 'needs_review'
          const checkpoint = await runQueueCommand(
            'upload-finish', '--id', String(task.id), '--status', failureStatus, '--error', message,
            ...(typeof preparedScreenshotPath === 'string' && preparedScreenshotPath ? ['--screenshot-path', preparedScreenshotPath] : []),
            ...(!immediate && submitFailure?.cartRowChanged && failureStatus === 'needs_review' ? ['--defer-cart-row-retry'] : [])
          )
          failureCheckpointSaved = checkpoint.ok === true && checkpoint.id === task.id &&
            checkpoint.platformStatus === failureStatus
          cartRowRetryPending = failureCheckpointSaved && checkpoint.cartRowRetryPending === true
        } else {
          const checkpoint = await runQueueCommand('auto-hold', '--id', String(task.id), '--error', message)
          failureCheckpointSaved = checkpoint.ok === true && checkpoint.held === true
        }
      } catch (writeError) {
        console.error(`[自动发布] 任务 #${task.id} 检查点写入失败：${String(writeError)}`)
      }
    }
    if (task || requestedQueueId !== undefined) {
      const classification = submitFailure?.resourceWait && failureCheckpointSaved ? 'BROWSER_PAGE_LIMIT'
        : submitFailure?.loginRequired && failureCheckpointSaved ? submitFailure.loginRequired
        : cartRowRetryPending ? 'BAIYING_PUBLISH_ROW_RETRY_PENDING'
        : task && (uploadStarted || submissionStarted)
          ? publishRecoveryFailureClassification(submitFailure, failureCheckpointSaved, failureStatus)
          : undefined
      broadcastProgress({
        state: nextSchedule || cartRowRetryPending || classification === 'BROWSER_PAGE_LIMIT' ? 'warning' : 'failed',
        queueId: task?.id ?? requestedQueueId,
        accountId: task?.account_id,
        productName: task?.product_name,
        stage: classification === 'BROWSER_PAGE_LIMIT' ? '等待浏览器页面资源'
          : cartRowRetryPending ? '等待本批末尾重试'
          : classification === 'CREATOR_SPOKEN_EFFICACY_REVIEW' ? '口播待人工核查' : `${stage}失败`,
        message: cartRowRetryPending ? '商品行变化，原任务将在本批其他发布任务处理后重试一次。'
          : nextSchedule ? `平台发布额度已满，原任务顺延至 ${nextSchedule.replace('T', ' ')}。`
            : classification === 'CREATOR_FRESH_CHECKPOINT_FAILED' ? `${message}；队列检查点未确认保存` : message,
        percent: undefined,
        indeterminate: false,
        error: cartRowRetryPending || classification === 'BROWSER_PAGE_LIMIT' ? undefined : message,
        classification,
        resourceAutoResume: Boolean(automaticResourceWait && failureCheckpointSaved)
      })
    }
    // 单项任务已隔离时继续调度；只有队列级故障或隔离检查点无法落库时暂停，防止原任务被重复执行。
    if (!immediate && (!task || !failureCheckpointSaved)) {
      try {
        await runQueueCommand('auto-settings', 'set', '--enabled', 'false')
      } catch (pauseError) {
        console.error(`[自动发布] 队列级故障后无法关闭全局自动发布：${String(pauseError)}`)
      }
    }
    if (cartRowRetryPending) {
      console.info(`[自动发布] 任务 #${task?.id} 已留到批次末尾重试：${message}`)
      return
    }
    const failureLabel = immediate
      ? '马上发布失败'
      : task && failureCheckpointSaved
        ? `任务 #${task.id} 已隔离，后续任务继续`
        : '队列级故障，自动发布已暂停'
    console.error(`[自动发布] ${failureLabel}：${message}`)
    if (!immediate && task && (submitFailure?.loginRequired || submitFailure?.resourceWait) && failureCheckpointSaved) return task.id
  }
}

async function publishDueTask(requestedQueueId?: number, immediate = false): Promise<void> {
  if (requestedQueueId !== undefined) {
    await publishOneDueTask(requestedQueueId, immediate)
    return
  }
  await resumePageResourceTasks()
  const skippedModelWaitIds = new Set<number>()
  while (!stopped && manualRetryPending === 0) {
    const waitingId = await publishOneDueTask(undefined, false, skippedModelWaitIds)
    if (waitingId === undefined || skippedModelWaitIds.has(waitingId)) return
    skippedModelWaitIds.add(waitingId)
  }
}

async function tick(requestedQueueId?: number): Promise<void> {
  if (stopped || manualRetryPending > 0) return
  if (!defaultInitialization) {
    defaultInitialization = runQueueCommand('auto-settings', 'initialize-default').then((result) => {
      if (result.ok !== true) throw new Error(String(result.error ?? '初始化全自动发布默认模式失败'))
    })
  }
  try {
    await defaultInitialization
  } catch (error) {
    const message = `初始化全自动发布失败：${error instanceof Error ? error.message : String(error)}`
    console.error(`[自动发布] ${message}`)
    if (requestedQueueId !== undefined) {
      broadcastProgress({
        state: 'failed',
        queueId: requestedQueueId,
        stage: '初始化自动发布设置失败',
        message,
        error: message,
        indeterminate: false
      })
    }
    return
  }
  if (activeRun) {
    const previous = activeRun
    const previousUpdatedAt = currentProgress.updatedAt
    await previous.promise
    if (
      requestedQueueId === undefined ||
      (currentProgress.queueId === requestedQueueId &&
        currentProgress.state !== 'running' && currentProgress.updatedAt !== previousUpdatedAt)
    ) return
  }
  if (stopped || manualRetryPending > 0) return
  const run = {
    queueId: requestedQueueId ?? null,
    promise: publishDueTask(requestedQueueId)
  }
  activeRun = run
  try {
    await run.promise
  } catch (error) {
    console.error(`[自动发布] 检查队列失败：${error instanceof Error ? error.message : String(error)}`)
  } finally {
    if (activeRun === run) activeRun = null
  }
}

/** 选品生成新视频后立即执行指定队列项；等待当前自动发布完成，避免并发争用浏览器。 */
export async function runAutoPublisherNow(queueId: number): Promise<AutoPublishProgressPayload> {
  if (!Number.isInteger(queueId) || queueId < 1) throw new Error('自动发布任务编号无效')
  await waitForManualRetries()
  await tick(queueId)
  if (currentProgress.queueId !== queueId) {
    throw new Error(currentProgress.error ?? '自动发布器未能启动该任务；请检查自动发布开关或现有待核查任务。')
  }
  return getAutoPublisherProgress()
}

/** 单次忽略定时等待和全局自动开关，仍通过原队列锁与自动发布流程执行。 */
export async function runImmediatePublishNow(queueId: number): Promise<AutoPublishProgressPayload> {
  if (!Number.isInteger(queueId) || queueId < 1) throw new Error('发布任务编号无效')
  await waitForManualRetries()
  if (activeRun) {
    const previous = activeRun
    const previousUpdatedAt = currentProgress.updatedAt
    await previous.promise
    if (
      currentProgress.queueId === queueId &&
      currentProgress.state !== 'running' &&
      currentProgress.updatedAt !== previousUpdatedAt
    ) return getAutoPublisherProgress()
  }
  if (stopped) throw new Error('发布器正在关闭，请稍后重试')

  const run = {
    queueId,
    promise: publishDueTask(queueId, true)
  }
  activeRun = run
  try {
    await run.promise
  } finally {
    if (activeRun === run) activeRun = null
  }
  if (currentProgress.queueId !== queueId) {
    throw new Error(currentProgress.error ?? '马上发布未能启动；请刷新队列查看任务状态')
  }
  return getAutoPublisherProgress()
}

function readManualRetryTask(value: unknown): ManualRetryTask {
  const row = asRecord(value)
  const task: ManualRetryTask = {
    id: Number(row.id),
    accountId: Number(row.accountId),
    productId: String(row.productId ?? ''),
    productName: String(row.productName ?? ''),
    productUrl: String(row.productUrl ?? ''),
    videoPath: String(row.videoPath ?? ''),
    description: String(row.description ?? ''),
    autoPublish: row.autoPublish === true
  }
  if (!Number.isInteger(task.id) || task.id < 1 || !Number.isInteger(task.accountId) || task.accountId < 1) {
    throw new Error('手动重发任务或账号 ID 无效')
  }
  if (!task.productId || !task.productName || !task.productUrl || !task.videoPath || !task.description) {
    throw new Error('手动重发任务缺少商品、视频或简介，未执行平台操作')
  }
  return task
}

function waitForManualRetries(): Promise<void> {
  if (manualRetryPending === 0) return Promise.resolve()
  return new Promise((resolve) => manualRetryWaiters.push(resolve))
}

async function publishOneManualRetryTask(queueId: number, options: ManualRetryOptions): Promise<void> {
  let manualReviewEnabled = false
  let screenshotPath = ''
  let task: ManualRetryTask | null = null
  let route = ''
  let stage = '读取单条重发检查点'
  let finalSubmitStageReached = false
  let publishDuringPreparation = false
  let checkpointSaved = false
  let failedSubmissionResult: Record<string, unknown> | undefined
  let retriedOnFreshPage = false
  let preserveUploadedDraft = false
  const reportStage = (nextStage: string, message = ''): void => {
    stage = nextStage
    broadcastProgress({
      state: 'running',
      queueId,
      accountId: task?.accountId,
      productName: task?.productName,
      stage,
      message,
      percent: undefined,
      indeterminate: true,
      error: undefined,
      classification: undefined,
      canConfirmNoDraft: false
    })
  }
  reportStage(stage, '按本条原任务设置继续；不检查其它待核查任务')
  try {
    manualReviewEnabled = (await runQueueCommand('auto-settings', 'get')).manualReviewEnabled === true
    const plan = await runQueueCommand('manual-retry-plan', '--id', String(queueId))
    task = readManualRetryTask(plan.task)
    if (task.id !== queueId) throw new Error('手动重发检查点与所选队列项不一致')
    reportStage('校验账号专属浏览器', '先确认原账号登录环境，再锁定本条检查点')
    const profilePath = await getProfilePath(task.accountId)
    validateManagedProfilePath(`account-${task.accountId}`, profilePath)

    const args = [
      'manual-retry-start', '--id', String(queueId),
      '--expected-status', String(plan.previousStatus ?? '')
    ]
    if (options.confirmedNotSubmitted === true) args.push('--confirmed-not-submitted')
    if (options.confirmedNoDraft === true) args.push('--confirmed-no-draft')
    args.push('--speech-model-ready') // 兼容原队列检查点
    const started = await runQueueCommand(...args)
    route = String(started.route ?? '')
    preserveUploadedDraft = started.preserveUploadedDraft === true
    const lockedTask = readManualRetryTask(started.task)
    if (lockedTask.id !== task.id || lockedTask.accountId !== task.accountId ||
        lockedTask.productId !== task.productId || lockedTask.autoPublish !== task.autoPublish) {
      throw new Error('手动重发锁定回执与原任务不一致；请刷新后核查')
    }
    task = lockedTask
    console.info(`[手动重发] 任务 #${queueId} 从 ${String(plan.previousStatus ?? '')} 进入 ${route}，原 auto_publish=${task.autoPublish}`)

    if (route === 'ready_manual') {
      broadcastProgress({
        state: 'warning', queueId, accountId: task.accountId, productName: task.productName,
        stage: '待人工发布', message: '已恢复到已上传待发布；请检查后点击本条“发布”。',
        percent: 100, indeterminate: false, error: undefined
      })
      console.info(`[手动重发] 任务 #${queueId} 已恢复待人工发布，未点击最终发布`)
      return
    }
    if (!['resume_upload', 'upload_new', 'submit'].includes(route)) {
      throw new Error('手动重发检查点返回未知路径，未执行平台操作')
    }

    if (route === 'submit') {
      reportStage('自动核对投稿并提交', '优先提交已有投稿；页面不存在或身份不明时自动新开页面重试')
      let submitted = await commandManagedBrowser('submit-douyin-publish', {
        accountId: task.accountId, queueId, productId: task.productId,
        productName: task.productName, productUrl: task.productUrl,
        videoPath: task.videoPath, description: task.description,
        selectionSettingsDbPath: getClientPaths().databasePath,
        respectManualReview: true
      }, { profileKey: `account-${task.accountId}`, profilePath }, (progress) => {
        reportStage(`手动重发：${progress.stage}`, progress.message ?? '')
      })
      if (!preserveUploadedDraft &&
          shouldRetryCreatorPublishOnFreshPage(submitted, queueId, task.accountId, task.productId)) {
        await writeSchedulerDiagnostic('creator_fresh_page_retry_manual_route', {
          queueId,
          accountId: task.accountId,
          productId: task.productId,
          reason: String(submitted.retryReason ?? 'CREATOR_POST_MISSING'),
          submissionAttempted: false,
          policy: 'manual_route_uses_automatic_fresh_page_recovery'
        })
        reportStage('新开投稿页自动重试', '旧投稿页未点击发布；正在同账号重新上传并核对当前任务')
        retriedOnFreshPage = true
        screenshotPath = ''
        submitted = await commandManagedBrowser('prepare-douyin-publish', {
          accountId: task.accountId,
          queueId,
          productId: task.productId,
          productName: task.productName,
          productUrl: task.productUrl,
          videoPath: task.videoPath,
          description: task.description,
          selectionSettingsDbPath: getClientPaths().databasePath,
          autoPublish: true,
          publishMode: 'submit',
          forceFreshPage: true,
          preserveExistingDraft: false
        }, { profileKey: `account-${task.accountId}`, profilePath }, (progress) => {
          reportStage(`新页重试：${progress.stage}`, progress.message ?? '')
        })
      }
      screenshotPath = readCreatorPublishFailure(submitted, queueId, task.accountId, task.productId).screenshotPath
      if (submitted.isolated === true &&
          submitted.classification === 'CREATOR_COVER_REQUIRED_ISOLATED' &&
          Number(submitted.queueId) === queueId &&
          String(submitted.productId ?? '') === task.productId) {
        const warning = String(submitted.warning ?? submitted.error ?? '平台要求封面，当前任务已隔离')
        const isolated = await runQueueCommand('submit-isolate', '--id', String(queueId), '--error', warning,
          ...(screenshotPath ? ['--screenshot-path', screenshotPath] : []))
        checkpointSaved = isolated.ok === true && isolated.isolated === true
        if (!checkpointSaved) throw new Error('手动重发提交隔离检查点未能保存')
        broadcastProgress({
          state: 'warning', queueId, accountId: task.accountId, productName: task.productName,
          stage: '手动重发已隔离', message: warning, percent: 100,
          indeterminate: false, error: undefined
        })
        console.warn(`[手动重发] 任务 #${queueId} 提交阶段再次隔离：${warning}`)
        return
      }
      if (submitted.ok !== true) {
        failedSubmissionResult = submitted
        throw new Error(String(submitted.error ?? '抖音未确认最终提交'))
      }
      const platformStatus = String(submitted.platformStatus ?? '')
      if (Number(submitted.accountId) !== task.accountId || Number(submitted.queueId) !== queueId ||
          String(submitted.productId ?? '') !== task.productId ||
          !['published', 'submitted_review'].includes(platformStatus)) {
        throw new Error('平台回执与本条重发任务不一致；请核对创作者中心')
      }
      reportStage('保存手动重发回执', `平台状态：${platformStatus}`)
      const finished = await runQueueCommand(
        'submit-finish', '--id', String(queueId), '--status', platformStatus
      )
      checkpointSaved = finished.ok === true
      if (!checkpointSaved) throw new Error('平台已处理，但本地提交检查点保存失败')
      if (platformStatus === 'published') queuePostPublishQianchuanMaterial(queueId, 'submit-finish')
      broadcastProgress({
        state: 'succeeded', queueId, accountId: task.accountId, productName: task.productName,
        stage: platformStatus === 'published' ? '手动重发成功' : '手动重发已提交审核',
        message: '已核验并保存平台回执', percent: 100, indeterminate: false, error: undefined
      })
      console.info(`[手动重发] 任务 #${queueId} 已保存平台状态：${platformStatus}`)
      creatorLoginBlockedAccounts.delete(task.accountId)
      if (platformStatus === 'published') await recycleCompletedPublishBrowser(
        { profileKey: `account-${task.accountId}`, profilePath },
        { accountId: task.accountId, queueId, productId: task.productId })
      return
    }

    reportStage(route === 'resume_upload' ? '恢复已有投稿' : '核实无草稿后重新上传',
      route === 'resume_upload' ? '先核对现有视频，不重新选择文件' : '已获人工确认无草稿，开始新的上传尝试')
    publishDuringPreparation = task.autoPublish && !manualReviewEnabled
    const prepared = await commandManagedBrowser('prepare-douyin-publish', {
      accountId: task.accountId, queueId, productId: task.productId,
      productName: task.productName, productUrl: task.productUrl,
      videoPath: task.videoPath, description: task.description,
      selectionSettingsDbPath: getClientPaths().databasePath,
      autoPublish: publishDuringPreparation, resumeAfterUpload: route === 'resume_upload',
      preserveExistingDraft: true
    }, { profileKey: `account-${task.accountId}`, profilePath }, (progress) => {
      if (progress.stage === '提交抖音发布') finalSubmitStageReached = true
      reportStage(`手动重发：${progress.stage}`, progress.message ?? '')
    })
    screenshotPath = typeof prepared.screenshotPath === 'string' ? prepared.screenshotPath : ''
    if (prepared.isolated === true &&
        ['PUBLISH_VERIFY_OTHER_ROW_ISOLATED', 'CREATOR_COVER_REQUIRED_ISOLATED'].includes(String(prepared.classification ?? '')) &&
        String(prepared.productId ?? '') === task.productId) {
      const warning = String(prepared.warning ?? prepared.error ?? '平台要求人工核查，本条已隔离')
      const isolated = await runQueueCommand('upload-isolate', '--id', String(queueId), '--error', warning,
        ...(screenshotPath ? ['--screenshot-path', screenshotPath] : []))
      checkpointSaved = isolated.ok === true && isolated.isolated === true
      if (!checkpointSaved) throw new Error('手动重发隔离检查点未能保存')
      broadcastProgress({
        state: 'warning', queueId, accountId: task.accountId, productName: task.productName,
        stage: '手动重发已隔离', message: warning, percent: 100,
        indeterminate: false, error: undefined
      })
      console.warn(`[手动重发] 任务 #${queueId} 上传阶段再次隔离：${warning}`)
      return
    }
    if (prepared.ok !== true) {
      failedSubmissionResult = prepared
      throw new Error(String(prepared.error ?? '恢复投稿未完成'))
    }
    const platformStatus = String(prepared.platformStatus ?? '')
    const heldForReview = platformStatus === 'uploaded_waiting_publish' && prepared.manualPublishRequired === true
    if (Number(prepared.accountId) !== task.accountId || String(prepared.productId ?? '') !== task.productId ||
        (task.autoPublish && !manualReviewEnabled && !heldForReview
          ? (!['published', 'submitted_review'].includes(platformStatus) || prepared.manualPublishRequired !== false)
          : (platformStatus !== 'uploaded_waiting_publish' || prepared.manualPublishRequired !== true))) {
      throw new Error('平台回执与本条重发任务或原自动发布设置不一致；请核查')
    }
    if (heldForReview && prepared.queueId === queueId && prepared.submissionAttempted === false) {
      publishDuringPreparation = false
    }
    reportStage('保存手动重发检查点', `平台状态：${platformStatus}`)
    const finished = await runQueueCommand(
      'upload-finish', '--id', String(queueId), '--status', platformStatus,
      '--product-url', String(prepared.productUrl ?? task.productUrl)
    )
    checkpointSaved = finished.ok === true
    if (!checkpointSaved) throw new Error('平台已处理，但本地上传检查点保存失败')
    if (platformStatus === 'published') queuePostPublishQianchuanMaterial(queueId, 'upload-finish')
    broadcastProgress({
      state: task.autoPublish && !manualReviewEnabled && !heldForReview ? 'succeeded' : 'warning',
      queueId, accountId: task.accountId, productName: task.productName,
      stage: task.autoPublish && !manualReviewEnabled && !heldForReview
        ? platformStatus === 'published' ? '手动重发成功' : '手动重发已提交审核'
        : '待人工发布',
      message: task.autoPublish && !manualReviewEnabled && !heldForReview ? '已保存平台回执' : '视频与商品已准备完成；请检查后点击本条“发布”。',
      percent: 100, indeterminate: false, error: undefined
    })
    console.info(`[手动重发] 任务 #${queueId} 已保存平台状态：${platformStatus}`)
    if (prepared.queueId === queueId) creatorLoginBlockedAccounts.delete(task.accountId)
    if (platformStatus === 'published') await recycleCompletedPublishBrowser(
      { profileKey: `account-${task.accountId}`, profilePath },
      { accountId: task.accountId, queueId, productId: task.productId })
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error)
    const submitFailure = task && (route === 'submit' || route === 'resume_upload' || route === 'upload_new')
      ? readCreatorPublishFailure(failedSubmissionResult ?? error, queueId, task.accountId, task.productId)
      : undefined
    if (task && (submitFailure?.loginRequired || submitFailure?.resourceWait)) {
      creatorLoginBlockedAccounts.set(task.accountId, {
        classification: submitFailure.loginRequired ?? 'BROWSER_PAGE_LIMIT', message: reason
      })
    }
    const recoveryFailure = retriedOnFreshPage || submitFailure?.layoutBlocked ? submitFailure : undefined
    let failureStatus: string | undefined
    if (submitFailure?.screenshotPath) screenshotPath = submitFailure.screenshotPath
    const missingPost = (route === 'resume_upload' &&
      /没有找到(?:本账号)?现有(?:的)?创作者中心视频页|未能确认已有视频预览/.test(reason)) ||
      (route === 'submit' && /没有找到本账号现有的创作者中心投稿页/.test(reason))
    const message = `${stage}失败：${reason}`
    if (route && !checkpointSaved) {
      try {
        if (task && submitFailure?.preSubmitBlock &&
            (task.autoPublish || submitFailure.preSubmitBlock === 'product_unavailable')) {
          const saved = await runQueueCommand(
            'pre-submit-block', '--id', String(queueId), '--from-status', route === 'submit' ? 'submitting' : 'uploading',
            '--result', submitFailure.preSubmitBlock, '--error', message,
            ...(screenshotPath ? ['--screenshot-path', screenshotPath] : [])
          )
          failureStatus = submitFailure.preSubmitBlock === 'platform_quota' ? 'not_uploaded' : 'isolated'
          checkpointSaved = saved.ok === true && saved.id === queueId && saved.platformStatus === failureStatus
        } else if (route === 'submit') {
          failureStatus = submitFailure?.confirmedNotSubmitted
            ? submitFailure.spokenEfficacyReview || preserveUploadedDraft ? 'needs_review' : 'uploaded_waiting_publish'
            : 'submission_uncertain'
          const saved = await runQueueCommand(
            'submit-finish', '--id', String(queueId), '--status', failureStatus, '--error', message,
            ...(screenshotPath ? ['--screenshot-path', screenshotPath] : [])
          )
          checkpointSaved = saved.ok === true && saved.id === queueId && saved.platformStatus === failureStatus
        } else if (route === 'resume_upload' || route === 'upload_new') {
          failureStatus = (publishDuringPreparation || finalSubmitStageReached) && submitFailure && !submitFailure.confirmedNotSubmitted
            ? 'submission_uncertain'
            : finalSubmitStageReached ? 'uploaded_waiting_publish' : 'needs_review'
          const saved = await runQueueCommand(
            'upload-finish', '--id', String(queueId), '--status', failureStatus, '--error', message,
            ...(screenshotPath ? ['--screenshot-path', screenshotPath] : [])
          )
          checkpointSaved = saved.ok === true && saved.id === queueId && saved.platformStatus === failureStatus
        }
      } catch (writeError) {
        console.error(`[手动重发] 任务 #${queueId} 失败检查点无法保存：${String(writeError)}`)
      }
    }
    const canConfirmNoDraft = !preserveUploadedDraft && !recoveryFailure && missingPost && checkpointSaved &&
      (!submitFailure || submitFailure.confirmedNotSubmitted)
    broadcastProgress({
      state: checkpointSaved && submitFailure?.resourceWait ? 'warning' : 'failed', queueId, accountId: task?.accountId, productName: task?.productName,
      stage: checkpointSaved && submitFailure?.resourceWait ? '等待浏览器页面资源' : checkpointSaved && submitFailure?.spokenEfficacyReview ? '口播待人工核查' : `${stage}失败`,
      message: checkpointSaved || !route ? message : `${message}；失败检查点保存失败，请先核对队列状态`,
      error: message, percent: undefined, indeterminate: false,
      classification: recoveryFailure || submitFailure?.resourceWait || submitFailure?.loginRequired || submitFailure?.preSubmitBlock || submitFailure?.spokenEfficacyReview || failureStatus === 'submission_uncertain'
        ? publishRecoveryFailureClassification(submitFailure, checkpointSaved, failureStatus)
        : canConfirmNoDraft ? 'MANUAL_RETRY_EXISTING_POST_NOT_FOUND' : undefined,
      canConfirmNoDraft
    })
    console.error(`[手动重发] 任务 #${queueId} 失败：${message}`)
  }
}

/** 人工选中的单条任务走原账号/商品检查点；与后台自动发布共用串行锁。 */
export async function runManualRetryPublishNow(queueId: number, options: ManualRetryOptions = {}): Promise<AutoPublishProgressPayload> {
  if (!Number.isInteger(queueId) || queueId < 1) throw new Error('手动重发任务编号无效')
  if (stopped) throw new Error('发布器正在关闭，请稍后重试')
  if (!options || typeof options !== 'object' ||
      (options.confirmedNotSubmitted !== undefined && typeof options.confirmedNotSubmitted !== 'boolean') ||
      (options.confirmedNoDraft !== undefined && typeof options.confirmedNoDraft !== 'boolean')) {
    throw new Error('手动重发确认参数无效')
  }
  manualRetryPending += 1
  try {
    while (activeRun) await activeRun.promise
    const run = { queueId, promise: publishOneManualRetryTask(queueId, options) }
    activeRun = run
    try {
      await run.promise
    } finally {
      if (activeRun === run) activeRun = null
    }
    return getAutoPublisherProgress()
  } finally {
    manualRetryPending -= 1
    if (manualRetryPending === 0) {
      const waiters = manualRetryWaiters
      manualRetryWaiters = []
      for (const resolve of waiters) resolve()
    }
  }
}

async function runSchedulerCycle(): Promise<void> {
  if (stopped) return
  const startupCheck = firstSchedulerTick
  await writeSchedulerDiagnostic('scheduler_tick_started', {
    startupCheck,
    baseIntervalMs: PUBLISH_SCHEDULER_BASE_INTERVAL_MS
  })
  try {
    await tick()
  } catch (error) {
    console.error(`[发布调度] 检查到期计划失败：${error instanceof Error ? error.message : String(error)}`)
    await writeSchedulerDiagnostic('scheduler_tick_failed', {
      startupCheck,
      reason: error instanceof Error ? error.message : String(error)
    })
  } finally {
    firstSchedulerTick = false
  }
  if (stopped) return

  let jitterMinSeconds = DEFAULT_PUBLISH_JITTER_MIN_SECONDS
  let jitterMaxSeconds = DEFAULT_PUBLISH_JITTER_MAX_SECONDS
  try {
    const settings = await runQueueCommand('auto-settings', 'get')
    jitterMinSeconds = readPublishJitterSeconds(settings.publishJitterMinSeconds, DEFAULT_PUBLISH_JITTER_MIN_SECONDS)
    jitterMaxSeconds = readPublishJitterSeconds(settings.publishJitterMaxSeconds, DEFAULT_PUBLISH_JITTER_MAX_SECONDS)
    if (jitterMinSeconds > jitterMaxSeconds) {
      jitterMinSeconds = DEFAULT_PUBLISH_JITTER_MIN_SECONDS
      jitterMaxSeconds = DEFAULT_PUBLISH_JITTER_MAX_SECONDS
    }
  } catch (error) {
    console.warn(`[发布调度] 读取错峰设置失败，使用默认值：${error instanceof Error ? error.message : String(error)}`)
  }
  const delayMs = getNextPublishSchedulerDelayMs(jitterMinSeconds, jitterMaxSeconds)
  const jitterMs = delayMs - PUBLISH_SCHEDULER_BASE_INTERVAL_MS
  const nextAt = new Date(Date.now() + delayMs).toISOString()
  await writeSchedulerDiagnostic('scheduler_next_tick_scheduled', {
    startupCheck,
    baseIntervalMs: PUBLISH_SCHEDULER_BASE_INTERVAL_MS,
    jitterMinSeconds,
    jitterMaxSeconds,
    chosenJitterMs: jitterMs,
    delayMs,
    nextAt
  })
  if (stopped) return
  timer = setTimeout(() => {
    timer = null
    void runSchedulerCycle()
  }, delayMs)
}

/** 按随机错峰间隔串行轮询本次启动后到点的计划。 */
export function startAutoPublisher(): void {
  if (timer) return
  stopped = false
  firstSchedulerTick = true
  void runSchedulerCycle()
}

export function disposeAutoPublisher(): void {
  stopped = true
  if (timer) clearTimeout(timer)
  timer = null
}
