import { ipcMain } from 'electron'
import { mkdirSync } from 'fs'
import { join } from 'path'
import { getClientPaths } from './app-dirs'
import { runEngineCommand } from './engine'
import { prepareQianchuanWorkbench } from './qianchuan_browser_session'
import { reserveQianchuanAccount, releaseQianchuanAccount } from './qianchuan_account_lock'
import { isQianchuanUploadActiveInSession, runDueProductUpload } from './qianchuan_upload'
import { prepareScheduledQianchuanMaterial, wasPublishedInCurrentSession } from './post_publish_qianchuan_material'

type Json = Record<string, unknown>
let timer: ReturnType<typeof setInterval> | null = null
let running = false
let tickRunning = false
let preparingScheduled = false
const qianchuanSessionStartedAt = Date.now()
const sessionStart = new Date(qianchuanSessionStartedAt)
const supplementSessionStartedAt = new Date(sessionStart.getTime() - sessionStart.getTimezoneOffset() * 60000)
  .toISOString().slice(0, 19)
const sessionConfirmedSchedules = new Map<number, string>()

function object(value: unknown): Json { return value && typeof value === 'object' ? value as Json : {} }
function validId(value: unknown): number {
  const id = Number(value)
  if (!Number.isSafeInteger(id) || id < 1) throw new Error('千川计划或账户 ID 无效')
  return id
}
function value(value: unknown): string { return typeof value === 'string' ? value : String(value ?? '') }
function planSettingArgs(params: Json, activateStrategy: boolean): string[] {
  const budget = Number(params['dailyBudgetYuan'])
  if (!Number.isSafeInteger(budget)) throw new Error('日预算须为整数元')
  const source = value(params['videoSource'])
  if (!['uploaded', 'my_video', 'both'].includes(source)) throw new Error('视频来源无效')
  return [
    '--daily-budget-yuan', String(budget), '--video-source', source,
    '--long-running', params['longRunning'] === false ? '0' : '1',
    '--smart-coupon', params['smartCoupon'] === false ? '0' : '1',
    '--aigc-enabled', params['aigcEnabled'] === true ? '1' : '0',
    '--strategy-json', JSON.stringify({
      strategyKey: value(params['strategyKey']),
      activateStrategy,
      reviewBeforePublish: params['reviewBeforePublish'] === true,
      roiOverride: value(params['roiOverride']),
      deliveryStartDate: value(params['deliveryStartDate']),
      deliveryEndDate: value(params['deliveryEndDate']),
      homeVisibility: value(params['homeVisibility'])
    })
  ]
}

function usesUploadedMaterials(source: unknown): boolean { return source === 'uploaded' || source === 'both' }
async function command(action: string, args: string[] = []): Promise<Json> {
  const outcome = await runEngineCommand('qianchuan_plan.py', ['--db', getClientPaths().databasePath, action, ...args])
  if (!outcome.ok) throw new Error(outcome.error ?? '千川计划任务处理失败')
  const result = object(outcome.result)
  if (result['ok'] === false) throw new Error(value(result['error']))
  return result
}

async function runOne(jobId: number, expectedDailyBudgetYuan?: number, expectedScheduledAt?: string,
  expectedStrategyJson?: string, singleProduct = false): Promise<Json> {
  if (running || preparingScheduled) return { ok: false, error: '已有千川计划或定时素材正在处理' }
  running = true
  try { return await runOneCore(jobId, expectedDailyBudgetYuan, expectedScheduledAt, expectedStrategyJson, singleProduct) }
  finally { running = false }
}

async function runOneCore(jobId: number, expectedDailyBudgetYuan: number | undefined, expectedScheduledAt: string | undefined,
  expectedStrategyJson: string | undefined, singleProduct: boolean): Promise<Json> {
  await command('sync-schedules')
  const all = await command('jobs', ['--id', String(jobId)])
  const job = (Array.isArray(all['rows']) ? all['rows'] as Json[] : []).find((row) => Number(row['id']) === jobId)
  if (!job || job['status'] !== 'ready') return { ok: false, error: '任务已经处理或待核查，不能重复发布' }
  if (expectedStrategyJson && job['execution_strategy_json'] !== expectedStrategyJson) {
    return { ok: false, error: '计划组合或参数已变化，请刷新后重新确认' }
  }
  if (expectedScheduledAt && (job['schedule_state'] !== 'scheduled' || job['scheduled_at'] !== expectedScheduledAt)) {
    return { ok: false, error: '定时已取消、暂停或改期，本次调度停止' }
  }
  if (job['schedule_state'] === 'confirm_required') return { ok: false, error: '定时授权已暂停，请重新确认定时' }
  const scheduledAt = job['schedule_state'] === 'scheduled' ? value(job['scheduled_at']) : ''
  const scopeArgs = singleProduct && !scheduledAt ? ['--single-product'] : []
  const release = await command('release-preflight', ['--id', String(jobId), ...scopeArgs])
  if (release['ready'] !== true) {
    const reason = value(release['reason'])
    await command('defer', ['--id', String(jobId), '--reason', reason])
    return { ok: false, status: 'waiting', stage: 'plan_release', error: reason }
  }
  const principalId = validId(job['principal_account_id'])
  const advertiserId = value(job['advertiser_id'])
  if (!/^\d{8,20}$/.test(advertiserId)) return { ok: false, error: '计划任务缺少已保存的广告主 ID，需人工核对' }
  const reviews = await command('jobs', ['--qianchuan-account-id', value(job['qianchuan_account_id']), '--status', 'needs_review', '--limit', '1'])
  if (Array.isArray(reviews['rows']) && reviews['rows'].length > 0) {
    const reason = '同一千川账户存在计划提交结果待核查，请先核对远端结果'
    await command('defer', ['--id', String(jobId), '--reason', reason])
    return { ok: false, status: 'waiting', error: reason }
  }
  const preflight = await command(scheduledAt ? 'schedule-preflight' : 'material-preflight', ['--id', String(jobId)])
  if (preflight['ready'] !== true) {
    const reason = value(preflight['reason'])
    const materialWait = /等待.{0,20}(素材|已上传视频)|素材.*尚未就绪/.test(reason)
    if (reason) await command('defer', [
      '--id', String(jobId), '--reason', reason, ...(materialWait ? ['--material-wait'] : [])
    ])
    return { ok: false, status: 'waiting', stage: materialWait ? 'plan_materials' : 'preflight', error: reason }
  }
  const qcId = validId(job['qianchuan_account_id'])
  if (!reserveQianchuanAccount(principalId)) return { ok: false, error: '该主体千川账号正在执行其他任务' }
  let claimed = false
  try {
    const prepared = await prepareQianchuanWorkbench(qcId, principalId, advertiserId)
    if (!prepared.connection) {
      const reason = prepared.reason || '等待对应主体千川工作台就绪'
      await command('defer', ['--id', String(jobId), '--reason', reason])
      return { ok: false, status: 'waiting', error: reason }
    }
    const connection = prepared.connection
    const claim = await command('claim', [
      '--id', String(jobId),
      ...(scheduledAt ? ['--expected-scheduled-at', scheduledAt] : []),
      ...(expectedDailyBudgetYuan == null ? [] : ['--expected-daily-budget-yuan', String(expectedDailyBudgetYuan)]),
      ...(expectedStrategyJson ? ['--expected-strategy-json', expectedStrategyJson] : []),
      ...scopeArgs
    ])
    if (claim['waiting'] === true) {
      return { ok: false, status: 'waiting', stage: 'plan_release', error: value(object(claim['job'])['reason']) }
    }
    if (claim['blocked'] === true) return { ok: false, status: 'blocked', error: value(object(claim['job'])['reason']) }
    claimed = true
    const diagnosticsDir = join(getClientPaths().dataDir, 'diagnostics', 'qianchuan-plan')
    mkdirSync(diagnosticsDir, { recursive: true })
    const outcome = await runEngineCommand('qianchuan_plan_browser.py', [
      '--db', getClientPaths().databasePath, '--job-id', String(jobId),
      '--profile-path', connection.profilePath, '--cdp-port', String(connection.port),
      '--diagnostics-dir', diagnosticsDir, ...scopeArgs
    ])
    const browserResult = object(outcome.result)
    const browserReason = value(browserResult['reason'])
    let status = outcome.ok && ['published', 'needs_review', 'blocked', 'waiting_release'].includes(value(browserResult['status']))
      ? value(browserResult['status']) : 'needs_review'
    const submitted = status === 'needs_review' || browserResult['submitAttempted'] === true
    if (status === 'blocked' && browserResult['submitAttempted'] === false &&
      usesUploadedMaterials(object(claim['settings'])['video_source']) &&
      /尚无可选的已上传视频|发布计划按钮不可用/.test(browserReason)) {
      status = 'waiting_materials'
    }
    const result = await command('finish', [
      '--id', String(jobId), '--status', status,
      '--submit-attempted', submitted ? '1' : '0',
      '--remote-plan-id', value(browserResult['remotePlanId']),
      '--reason', browserReason || outcome.error || '浏览器执行器未返回可信结果，需人工核查',
      '--screenshot-path', value(browserResult['screenshotPath']),
      '--selected-material-ids-json', JSON.stringify(Array.isArray(browserResult['selectedMaterialIds'])
        ? browserResult['selectedMaterialIds'] : [])
    ])
    if (status === 'waiting_release') {
      return { ...result, ok: false, status: 'waiting', stage: 'plan_release', error: browserReason }
    }
    return result
  } catch (error) {
    if (claimed) {
      try {
        await command('finish', ['--id', String(jobId), '--status', 'needs_review',
          '--submit-attempted', '1', '--reason', `计划执行中断，需先在千川核查：${String(error)}`])
      } catch { /* 状态留给启动恢复处理，不能盲目再次发布。 */ }
    }
    return { ok: false, error: String(error) }
  } finally {
    releaseQianchuanAccount(principalId)
  }
}

async function runSupplement(id: number): Promise<Json> {
  if (running || preparingScheduled) return { ok: false, error: '已有千川计划或定时素材正在处理' }
  running = true
  try { return await runSupplementCore(id) }
  finally { running = false }
}

async function runSupplementCore(id: number): Promise<Json> {
  const all = await command('supplement-jobs', ['--id', String(id)])
  const job = (Array.isArray(all['rows']) ? all['rows'] as Json[] : [])
    .find((row) => Number(row['id']) === id)
  if (!job || job['status'] !== 'scheduled') return { ok: false, error: '追加任务状态已改变' }
  const qcId = validId(job['qianchuan_account_id'])
  const principalId = validId(job['principal_account_id'])
  const advertiserId = value(job['advertiser_id'])
  if (!/^\d{8,20}$/.test(advertiserId)) return { ok: false, error: '追加任务缺少已保存的广告主 ID，需人工核对' }
  if (!reserveQianchuanAccount(principalId)) return { ok: false, error: '该主体千川账号正在执行其他任务' }
  let claimed = false
  try {
    await command('supplement-preflight', ['--id', String(id), '--session-started-at', supplementSessionStartedAt])
    const prepared = await prepareQianchuanWorkbench(qcId, principalId, advertiserId)
    if (!prepared.connection) return { ok: false, error: prepared.reason || '等待对应主体千川工作台就绪' }
    const connection = prepared.connection
    await command('claim-supplement', ['--id', String(id), '--session-started-at', supplementSessionStartedAt])
    claimed = true
    const diagnosticsDir = join(getClientPaths().dataDir, 'diagnostics', 'qianchuan-plan')
    mkdirSync(diagnosticsDir, { recursive: true })
    const outcome = await runEngineCommand('qianchuan_plan_supplement_browser.py', [
      '--db', getClientPaths().databasePath, '--supplement-id', String(id),
      '--profile-path', connection.profilePath, '--cdp-port', String(connection.port),
      '--diagnostics-dir', diagnosticsDir, '--session-started-at', supplementSessionStartedAt
    ])
    const browser = object(outcome.result)
    const status = outcome.ok && [
      'applied', 'already_present', 'target_met', 'baseline_verified', 'deferred', 'waiting', 'needs_review', 'blocked'
    ]
      .includes(value(browser['status'])) ? value(browser['status']) : 'needs_review'
    const submitted = status === 'needs_review' || browser['submitAttempted'] === true
    const result = await command('finish-supplement', [
      '--id', String(id), '--status', status, '--submit-attempted', submitted ? '1' : '0',
      '--reason', value(browser['reason']) || outcome.error || '追加结果不明确，需核查原计划',
      '--screenshot-path', value(browser['screenshotPath']),
      ...(Array.isArray(browser['observedMaterialIds']) ?
        ['--observed-material-ids-json', JSON.stringify(browser['observedMaterialIds']),
          '--remote-plan-id', value(browser['remotePlanId'])] : [])
    ])
    return result
  } catch (error) {
    if (claimed) {
      try {
        await command('finish-supplement', ['--id', String(id), '--status', 'needs_review',
          '--submit-attempted', '1', '--reason', `追加执行中断，需核查原计划：${String(error)}`])
      } catch { /* 保留待核查，不重复修改原计划。 */ }
    }
    return { ok: false, error: String(error) }
  } finally {
    releaseQianchuanAccount(principalId)
  }
}

async function uploadCommand(action: string, args: string[] = []): Promise<Json> {
  const outcome = await runEngineCommand('qianchuan_upload.py', ['--db', getClientPaths().databasePath, action, ...args])
  const data = object(outcome.result)
  if (!outcome.ok || data['ok'] === false) throw new Error(value(data['error']) || outcome.error || '读取定时素材任务失败')
  return data
}

async function prepareScheduledJob(job: Json): Promise<void> {
  const id = validId(job['id'])
  await command('sync-schedules')
  const freshPlan = await command('jobs', ['--id', String(id)])
  const active = object((freshPlan['rows'] as Json[] | undefined)?.[0])
  if (active['schedule_state'] !== 'scheduled' || active['status'] !== 'ready' ||
      active['scheduled_at'] !== job['scheduled_at']) return
  job = active
  const snapshot = object(JSON.parse(value(job['schedule_snapshot_json']) || '{}'))
  if (!usesUploadedMaterials(snapshot['video_source'])) return
  const prepared = await prepareScheduledQianchuanMaterial(validId(job['publish_queue_id']))
  if (prepared['waiting'] === true && !prepared['status']) {
    await command('defer', ['--id', String(id), '--reason', value(prepared['reason'])])
    return
  }
  if (prepared['ok'] === false || ['needs_review', 'blocked_auth', 'failed_query', 'failed_download'].includes(value(prepared['status']))) {
    await command('defer', ['--id', String(id), '--reason', value(prepared['error'] ?? prepared['reason']) || '素材准备需要人工处理'])
    return
  }
  const qcId = validId(job['qianchuan_account_id'])
  const uploads = await uploadCommand('jobs', ['--account-id', value(job['account_id']),
    '--qianchuan-account-id', String(qcId), '--product-id', value(job['product_id']),
    '--status', 'queued', '--due-only', '--limit', '500'])
  const due = Array.isArray(uploads['rows']) ? uploads['rows'] as Json[] : []
  const upload = due.find(row => Number(row['principalAccountId']) === Number(job['principal_account_id']) &&
    value(row['advertiserId']) === value(job['advertiser_id']))
  if (upload) {
    const fresh = await command('jobs', ['--id', String(id)])
    const current = (fresh['rows'] as Json[] | undefined)?.[0]
    if (current?.['schedule_state'] !== 'scheduled' || current['status'] !== 'ready' ||
        current['scheduled_at'] !== job['scheduled_at']) return
    const outcome = await runDueProductUpload(upload['id'], false)
    if (outcome['ok'] === false && outcome['status'] !== 'needs_review') {
      const reason = value(outcome['error']) || '素材上传等待续行'
      await command('defer', ['--id', String(id), '--reason', reason])
    }
  }
}

async function runAutomaticReadyPlans(pausedPrincipals: Set<number>, attemptedJobs: Set<number>): Promise<void> {
  // 始终从队首重新找一条本轮未尝试的任务；已完成任务会离开 ready 集合，
  // 因而不会在分页偏移变化时漏掉 200 条之后的商品，也不会被无登录态任务卡住。
  while (true) {
    let next: Json | undefined
    for (let offset = 0; ; offset += 200) {
      const jobs = await command('jobs', ['--status', 'ready', '--offset', String(offset)])
      const page = Array.isArray(jobs['rows']) ? jobs['rows'] as Json[] : []
      next = page.find((job) => {
        const id = Number(job['id'])
        const principalId = Number(job['principal_account_id'])
        return value(job['creation_source'] ?? 'auto') === 'auto' &&
          !['scheduled', 'confirm_required'].includes(value(job['schedule_state'])) &&
          wasPublishedInCurrentSession(Number(job['publish_queue_id'])) &&
          Number.isSafeInteger(id) && !attemptedJobs.has(id) &&
          Number.isSafeInteger(principalId) && principalId > 0
      })
      if (next || page.length < 200) break
    }
    if (!next) break
    const id = validId(next['id'])
    const principalId = validId(next['principal_account_id'])
    attemptedJobs.add(id)
    if (pausedPrincipals.has(principalId)) {
      const reason = '同一主体千川账号有计划提交结果待核查；核实前暂停后续自动发布。'
      await command('defer', ['--id', String(id), '--reason', reason])
      continue
    }
    const result = await runOne(id)
    if (result['ok'] === false) {
      console.warn(`[千川计划] 任务 #${id} 暂未执行：${value(result['error'])}`)
    }
    const latest = await command('jobs', ['--id', String(id)])
    const latestJob = (Array.isArray(latest['rows']) ? latest['rows'] as Json[] : [])
      .find((job) => Number(job['id']) === id)
    if (latestJob?.['status'] === 'needs_review') pausedPrincipals.add(principalId)
  }
}

async function tick(): Promise<void> {
  if (running || tickRunning) return
  tickRunning = true
  try {
    await command('sync-schedules')
    await command('sync')
    const pausedPrincipals = new Set<number>()
    const attemptedJobs = new Set<number>()
    for (let offset = 0; ; offset += 200) {
      const reviews = await command('jobs', ['--status', 'needs_review', '--offset', String(offset)])
      const page = Array.isArray(reviews['rows']) ? reviews['rows'] as Json[] : []
      for (const review of page) {
        const principalId = Number(review['principal_account_id'])
        if (Number.isSafeInteger(principalId) && principalId > 0) pausedPrincipals.add(principalId)
      }
      if (page.length < 200) break
    }

    // 定时仍可提前备料。到点和所属抖音批次完成后，才走统一提交检查。
    const scheduled: Json[] = []
    for (let offset = 0; ; offset += 200) {
      const result = await command('jobs', ['--scheduled-only', '--offset', String(offset)])
      const page = Array.isArray(result['rows']) ? result['rows'] as Json[] : []
      scheduled.push(...page)
      if (page.length < 200) break
    }
    for (const job of scheduled) {
      if (running) break
      const id = validId(job['id'])
      const scheduledAt = value(job['scheduled_at'])
      const dueAt = Date.parse(scheduledAt)
      if (!(dueAt > qianchuanSessionStartedAt) ||
          (dueAt > Date.now() && sessionConfirmedSchedules.get(id) !== scheduledAt)) continue
      const principalId = Number(job['principal_account_id'])
      if (pausedPrincipals.has(principalId)) {
        await command('defer', ['--id', String(id), '--reason', '同一主体千川账号有计划提交结果待核查'])
        continue
      }
      try {
        const timeReached = dueAt <= Date.now()
        const preflight = timeReached ? await command('schedule-preflight', ['--id', String(id)]) : null
        if (preflight?.['ready'] !== true) {
          preparingScheduled = true
          try { await prepareScheduledJob(job) }
          finally { preparingScheduled = false }
        }
        if (dueAt <= Date.now()) {
          await runOne(id, Number(job['daily_budget_yuan']), scheduledAt)
          const latest = await command('jobs', ['--id', String(id)])
          const latestJob = object((latest['rows'] as Json[] | undefined)?.[0])
          if (latestJob['status'] === 'needs_review') {
            const reviewPrincipalId = Number(latestJob['principal_account_id'])
            if (Number.isSafeInteger(reviewPrincipalId) && reviewPrincipalId > 0) pausedPrincipals.add(reviewPrincipalId)
          }
        }
      } catch (error) {
        console.warn(`[千川定时] 任务 #${id} 等待续行：${String(error)}`)
      }
    }

    await runAutomaticReadyPlans(pausedPrincipals, attemptedJobs)

    const automaticMaterials = await command('automatic-material-jobs')
    const jobsToPrepare = Array.isArray(automaticMaterials['rows']) ? automaticMaterials['rows'] as Json[] : []
    let materialReady = false
    for (const job of jobsToPrepare) {
      if (!isQianchuanUploadActiveInSession(Number(job['id']))) continue
      const qcId = validId(job['qianchuan_account_id'])
      const principalId = Number(job['principal_account_id'])
      if (pausedPrincipals.has(principalId)) continue
      try {
        const outcome = await runDueProductUpload(job['id'])
        if (outcome['loginRequired'] === true) break
        if (['succeeded', 'partial'].includes(value(outcome['status']))) {
          materialReady = true
          attemptedJobs.delete(Number(job['plan_id']))
        }
      } catch (error) {
        console.warn(`[千川素材] 账号 ${qcId} 等待续行：${String(error)}`)
      }
    }
    if (materialReady) {
      await command('sync')
      await runAutomaticReadyPlans(pausedPrincipals, attemptedJobs)
    }

    await command('sync-supplements', ['--session-started-at', supplementSessionStartedAt])
    const attemptedSupplements = new Set<number>()
    while (true) {
      let next: Json | undefined
      for (let offset = 0; ; offset += 200) {
        const supplements = await command('supplement-jobs', [
          '--status', 'scheduled', '--due-only', '--offset', String(offset)
        ])
        const page = Array.isArray(supplements['rows']) ? supplements['rows'] as Json[] : []
        next = page.find((job) => {
          const id = Number(job['id'])
          const principalId = Number(job['principal_account_id'])
          return Number.isSafeInteger(id) && !attemptedSupplements.has(id) &&
            Date.parse(value(job['scheduled_at'])) > qianchuanSessionStartedAt &&
            Number.isSafeInteger(principalId) && principalId > 0 && !pausedPrincipals.has(principalId)
        })
        if (next || page.length < 200) break
      }
      if (!next) break
      const id = validId(next['id'])
      attemptedSupplements.add(id)
      const result = await runSupplement(id)
      if (result['ok'] === false) {
        console.warn(`[千川计划] 原计划补素材任务 #${id} 暂未执行：${value(result['error'])}`)
      }
      const refreshed = await command('supplement-jobs', ['--id', String(id)])
      const supplement = (Array.isArray(refreshed['rows']) ? refreshed['rows'] as Json[] : [])
        .find((job) => Number(job['id']) === id)
      if (supplement?.['status'] === 'needs_review') {
        const principalId = Number(supplement['principal_account_id'])
        if (Number.isSafeInteger(principalId) && principalId > 0) pausedPrincipals.add(principalId)
      }
    }
  } catch (error) {
    console.warn(`[千川计划] 后台检查失败：${String(error)}`)
  } finally {
    tickRunning = false
  }
}

function reply(operation: () => Promise<Json>): Promise<Json> {
  return operation().catch((error) => ({ ok: false, error: String(error) }))
}

export function registerQianchuanPlanIpc(): void {
  ipcMain.handle('qianchuan:plan:scheduleContext', (_event, raw: unknown) => reply(() => {
    const params = object(raw)
    return command('schedule-context', ['--publish-queue-id', String(validId(params['publishQueueId'])),
      '--qianchuan-account-id', String(validId(params['qianchuanAccountId']))])
  }))
  ipcMain.handle('qianchuan:plan:saveSchedule', (_event, raw: unknown) => reply(async () => {
    const params = object(raw)
    const result = await command('save-schedule', ['--publish-queue-id', String(validId(params['publishQueueId'])),
      '--qianchuan-account-id', String(validId(params['qianchuanAccountId'])),
      '--scheduled-at', value(params['scheduledAt']), '--confirmation-json', value(params['confirmationJson'])])
    const job = object(result['job'])
    sessionConfirmedSchedules.set(validId(job['id']), value(job['scheduled_at']))
    void tick()
    return result
  }))
  ipcMain.handle('qianchuan:plan:cancelSchedule', (_event, rawId: unknown) => reply(async () => {
    const id = validId(rawId)
    const result = await command('cancel-schedule', ['--id', String(id)])
    sessionConfirmedSchedules.delete(id)
    return result
  }))
  ipcMain.handle('qianchuan:plan:settings', (_event, id: unknown) => reply(() =>
    command('settings', ['--qianchuan-account-id', String(validId(id))])))
  ipcMain.handle('qianchuan:plan:saveSupplementSettings', (_event, id: unknown, enabled: unknown) => reply(() => {
    if (typeof enabled !== 'boolean') throw new Error('自动补料开关值无效')
    return command('set-supplement-enabled', ['--qianchuan-account-id', String(validId(id)),
      '--enabled', enabled ? '1' : '0'])
  }))
  ipcMain.handle('qianchuan:plan:saveSettings', (_event, raw: unknown) => reply(() => {
    const params = object(raw)
    return command('set-settings', [
      '--qianchuan-account-id', String(validId(params['qianchuanAccountId'])),
      '--enabled', params['enabled'] === true ? '1' : '0',
      ...planSettingArgs(params, params['activateStrategy'] !== false)
    ])
  }))
  ipcMain.handle('qianchuan:plan:applyBatchSettings', (_event, raw: unknown) => reply(async () => {
    const params = object(raw)
    const bindings = params['targets']
    if (!Array.isArray(bindings) || bindings.length === 0) throw new Error('请选择已绑定的千川账户')
    const targets = bindings.map((binding: unknown) => {
      const target = object(binding)
      return {
        accountId: validId(target['accountId']),
        qianchuanAccountId: validId(target['qianchuanAccountId']),
        principalAccountId: validId(target['principalAccountId']),
        advertiserId: value(target['advertiserId'])
      }
    })
    return command('apply-batch-settings', [
      '--binding-targets-json', JSON.stringify(targets),
      ...planSettingArgs(params, true)
    ])
  }))
  ipcMain.handle('qianchuan:plan:jobs', (_event, raw?: unknown) => reply(() => {
    const params = typeof raw === 'number' ? { qianchuanAccountId: raw } : object(raw)
    const args = ['--offset', String(Math.max(0, Number(params['offset'] ?? 0))),
      '--limit', String(Math.min(10000, Math.max(1, Math.trunc(Number(params['limit']) || 20))))]
    if (params['allRows'] === true) args.push('--all-rows')
    if (params['includeSupplementProgress'] === true) {
      args.push('--include-supplement-progress', '--session-started-at', supplementSessionStartedAt)
    }
    if (params['qianchuanAccountId'] != null) args.push('--qianchuan-account-id', String(validId(params['qianchuanAccountId'])))
    if (params['accountId'] != null) args.push('--account-id', String(validId(params['accountId'])))
    const status = value(params['status']).trim()
    if (status) {
      if (!['ready', 'submitting', 'published', 'blocked', 'needs_review'].includes(status)) throw new Error('计划状态筛选值无效')
      args.push('--status', status)
    }
    return command('jobs', args)
  }))
  ipcMain.handle('qianchuan:plan:logs', (_event, raw?: unknown) => reply(() => {
    const params = object(raw)
    const args = ['--offset', String(Math.max(0, Number(params['offset'] ?? 0))),
      '--limit', String(Math.min(10000, Math.max(1, Math.trunc(Number(params['limit']) || 25))))]
    if (params['id'] != null && Number(params['id']) > 0) args.push('--id', String(validId(params['id'])))
    if (params['qianchuanAccountId'] != null) args.push('--qianchuan-account-id', String(validId(params['qianchuanAccountId'])))
    if (params['accountId'] != null) args.push('--account-id', String(validId(params['accountId'])))
    const productLogs = params['productLogs'] === true
    if (productLogs) {
      args.push('--product-logs')
      if (params['publishQueueId'] != null) {
        args.push('--publish-queue-id', String(validId(params['publishQueueId'])))
      }
      const keyword = value(params['keyword']).trim().slice(0, 120)
      if (keyword) args.push('--log-keyword=' + keyword)
      const stage = value(params['stage']).trim()
      if (stage) {
        if (!['douyin', 'download', 'upload', 'plan'].includes(stage)) throw new Error('发布阶段筛选值无效')
        args.push('--log-stage', stage)
      }
    }
    const status = value(params['status']).trim()
    if (status) {
      const statuses = ['ready', 'submitting', 'published', 'blocked', 'needs_review']
      if (productLogs) statuses.push('waiting', 'running', 'partial', 'failed')
      if (!statuses.includes(status)) throw new Error('计划日志状态筛选值无效')
      args.push('--status', status)
    }
    const startDate = value(params['startDate']).trim()
    const endDate = value(params['endDate']).trim()
    if (startDate) args.push('--start-date', startDate)
    if (endDate) args.push('--end-date', endDate)
    return command('logs', args)
  }))
  ipcMain.handle('qianchuan:plan:candidates', (_event, raw: unknown) => reply(() => {
    const params = object(raw)
    return command('candidates', [
      '--account-id', String(validId(params['accountId'])),
      '--qianchuan-account-id', String(validId(params['qianchuanAccountId'])),
      ...(params['beforePublishQueueId'] === undefined ? [] :
        ['--before-publish-queue-id', String(validId(params['beforePublishQueueId']))])
    ])
  }))
  ipcMain.handle('qianchuan:plan:createManual', (_event, raw: unknown) => reply(() => {
    const params = object(raw)
    return command('create-manual', [
      '--publish-queue-id', String(validId(params['publishQueueId'])),
      '--qianchuan-account-id', String(validId(params['qianchuanAccountId']))
    ])
  }))
  ipcMain.handle('qianchuan:plan:supplements', () => reply(() => command('supplement-jobs')))
  ipcMain.handle('qianchuan:plan:run', (_event, id: unknown, expectedBudget: unknown, strategy: unknown,
    scope: unknown) => reply(() => {
    const budget = Number(expectedBudget)
    if (!Number.isSafeInteger(budget) || budget < 50) throw new Error('发布前确认的日预算须为至少 50 元的整数')
    if (typeof strategy !== 'string' || !strategy.trim()) throw new Error('请重新读取计划组合并确认发布')
    if (scope !== 'single' && scope !== 'batch') throw new Error('请重新确认本轮计划执行范围')
    return runOne(validId(id), budget, undefined, strategy, scope === 'single')
  }))
  ipcMain.handle('qianchuan:plan:retryBlocked', (_event, id: unknown) => reply(() =>
    command('retry-blocked', ['--id', String(validId(id))])))
  ipcMain.handle('qianchuan:plan:resolve', (_event, raw: unknown) => reply(async () => {
    const params = object(raw)
    const id = validId(params['id'])
    const note = value(params['note']).trim()
    if (note.length < 6) throw new Error('请填写至少 6 字的千川核查依据')
    const args = ['--id', String(id), '--reason', note]
    const present = params['present'] === true
    const enteredId = value(params['remotePlanId']).trim()
    if (present && !/^\d{8,20}$/.test(enteredId)) throw new Error('请填写千川页面核实的计划 ID')
    const jobs = await command('jobs', ['--id', String(id)])
    const job = object((jobs['rows'] as Json[] | undefined)?.[0])
    if (job['status'] !== 'needs_review') throw new Error('计划已经处理或不在待核查状态')
    const principalId = validId(job['principal_account_id'])
    if (!reserveQianchuanAccount(principalId)) throw new Error('该主体千川账号正在执行其他任务')
    try {
      const prepared = await prepareQianchuanWorkbench(
        validId(job['qianchuan_account_id']), principalId, value(job['advertiser_id']))
      if (!prepared.connection) throw new Error(prepared.reason || '等待原广告主千川工作台就绪')
      const outcome = await runEngineCommand('qianchuan_plan_browser.py', [
        '--db', getClientPaths().databasePath, '--job-id', String(id),
        '--profile-path', prepared.connection.profilePath, '--cdp-port', String(prepared.connection.port),
        '--read-receipt'
      ])
      const verification = object(outcome.result)
      if (!outcome.ok || verification['ok'] !== true) {
        throw new Error(value(verification['reason']) || outcome.error || '千川只读回查未完成')
      }
      const verifiedId = value(verification['remotePlanId'])
      if (present && verifiedId !== enteredId) throw new Error('未在目标广告主计划列表匹配到填写的唯一计划 ID')
      if (!present && verifiedId) throw new Error('千川仍能回读到对应计划，请登记已发布的计划 ID')
      return await command(present ? 'resolve-present' : 'resolve-absent', [
        ...args, ...(present ? ['--remote-plan-id', verifiedId] : [])
      ])
    } finally {
      releaseQianchuanAccount(principalId)
    }
  }))
}

export function startQianchuanPlanScheduler(): void {
  if (timer) return
  void command('recover').then(() => tick()).catch((error) => console.warn(`[千川计划] 恢复失败：${String(error)}`))
  timer = setInterval(() => { void tick() }, 60_000)
}

export function disposeQianchuanPlanScheduler(): void {
  if (timer) clearInterval(timer)
  timer = null
  sessionConfirmedSchedules.clear()
}
