<script setup lang="ts">
import ProductListPageSize, { useProductListPage } from './ProductListPageSize.vue'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { toUserSelectionError, toUserSelectionMessage } from '../utils/selection_error_ux'
import { useAppRefresh } from '../utils/app_refresh'
import { CANDIDATE_POOL_START_PERCENT } from '../utils/selection_batch'

interface SelectionBatchSummary {
  batchId: string
  state: string
  createdAt: string
  updatedAt: string
  accountCount: number
  logCount: number
  accountNames: string
}

interface SelectionAccountOption {
  accountId: number
  accountName: string
}

interface SelectionBatchAccount {
  accountId: number
  accountName: string
  sequence: number
  state: string
  stage: string
  error: string
  updatedAt: string
  selectionTarget?: number | null
  progress?: { cartCount: number; publishedCount: number; target: number | null } | null
  refillRetryAt?: string
}

interface SelectionRunLog {
  id: number
  batchId: string
  accountId: number
  accountName: string
  productId: string
  productTitle: string
  stage: string
  code: string
  message: string
  detail: string
  createdAt: string
}

function userMessage(value: unknown): string {
  return toUserSelectionMessage(value)
}

function diagnosticMessage(value: unknown): string {
  return toUserSelectionError(value).diagnostic ?? ''
}

interface BatchListResult {
  ok: boolean
  items: SelectionBatchSummary[]
  accountOptions: SelectionAccountOption[]
  total: number
  limit: number
  offset: number
  error?: string
}

interface BatchSettingsSummary {
  poolMode: 'total' | 'quota' | null
  poolTarget: number | null
  collectorIds: number[]
  selectedPoolId: string
  savedCount: number | null
  reuseOrigins: Array<{ batchId: string; count: number }>
  sources: Array<{ key: string; enabled: boolean | null; collected: number | null }>
  quotaRules: Array<{
    source: string
    rankBoard: string
    category: string
    target: number | null
    effectiveTarget: number | null
    collected: number | null
  }>
  exclusions: Array<{ level: number; id: string; label: string }> | null
  commission: { minimum: number | null; maximum: number | null; legacyUpper: boolean } | null
}

interface BatchDetailsResult {
  ok: boolean
  batch: Pick<SelectionBatchSummary, 'batchId' | 'state' | 'createdAt' | 'updatedAt'> & { manuallyPaused?: boolean; settingsSummary?: BatchSettingsSummary | null }
  accounts: SelectionBatchAccount[]
  runLogs: SelectionRunLog[]
  error?: string
}

type LogLevel = 'success' | 'info' | 'warning' | 'error'

const pageSize = 25
const filters = ref({ accountId: '', state: '', startDate: '', endDate: '' })
const currentPage = ref(1)
const batches = ref<SelectionBatchSummary[]>([])
const accountOptions = ref<SelectionAccountOption[]>([])
const total = ref(0)
const selectedBatchId = ref('')
const expandedAccountId = ref<number | null>(null)
const selectedBatch = ref<BatchDetailsResult['batch'] | null>(null)
const batchAccounts = ref<SelectionBatchAccount[]>([])
const runLogs = ref<SelectionRunLog[]>([])
const databaseAvailable = ref<boolean | null>(null)
const listLoading = ref(false)
const detailsLoading = ref(false)
const pageError = ref('')
const detailsError = ref('')
const logAccountId = ref('')
const logProductId = ref('')
const timelineSection = ref<HTMLElement | null>(null)
const diagnosticPreview = ref<HTMLTextAreaElement | null>(null)
const copyNotice = ref('')
let databasePath = ''
let stopEngineEvents: (() => void) | undefined
let detailsRequest = 0

const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))
const visibleLogs = computed(() => {
  const accountId = Number(logAccountId.value)
  const productId = logProductId.value.trim()
  // 账号筛选保留批次事件。指定商品时只显示该商品的精确匹配。
  return runLogs.value.filter((entry) =>
    (!accountId || entry.accountId === accountId || entry.accountId === 0) &&
    (!productId || entry.productId === productId))
})

const logPage = useProductListPage(visibleLogs, 25)
const { items: pageLogs, bind: logPager, list: logList } = logPage
watch([logAccountId, logProductId, selectedBatchId], () => logPage.setPage(1))

const latestAccountExceptions = computed(() => {
  const exceptions = new Map<number, SelectionRunLog>()
  for (const entry of runLogs.value) {
    if (!entry.accountId || exceptions.has(entry.accountId) || entry.code === 'WARNING_ACCOUNT_PARTIAL') continue
    const level = logLevel(entry)
    if (level === 'warning' || level === 'error') exceptions.set(entry.accountId, entry)
  }
  return exceptions
})

const accountSummaries = computed(() => batchAccounts.value.map((account) => {
  const exception = latestAccountExceptions.value.get(account.accountId)
  return { ...account, exception, nextAction: accountNextAction(account, exception) }
}))

const batchOverview = computed(() => {
  const reported = batchAccounts.value.filter((account) => account.progress)
  return {
    cart: reported.length ? reported.reduce((total, account) => total + (account.progress?.cartCount ?? 0), 0) : null,
    published: reported.length ? reported.reduce((total, account) => total + (account.progress?.publishedCount ?? 0), 0) : null,
    retry: batchAccounts.value.filter((account) => account.state === 'needs_retry').length
  }
})

const batchSettings = computed(() => selectedBatch.value?.settingsSummary ?? null)
const reusedCandidateCount = computed(() => batchSettings.value?.reuseOrigins.reduce((sum, item) => sum + item.count, 0) ?? 0)
const latestPoolImport = computed(() => runLogs.value.find((entry) =>
  entry.accountId === 0 && ['INFO_LOCAL_CANDIDATE_POOL_REUSED', 'INFO_LOCAL_CANDIDATE_POOL_RECHECK_QUEUED',
    'INFO_SELECTED_POOL_REUSE_SCOPE_RESTORED'].includes(entry.code)))
const startupThreshold = computed(() => {
  const admission = runLogs.value.find((entry) => entry.accountId === 0 && entry.code === 'INFO_BATCH_POOL_ADMITTED')
  const percent = Number(admission?.message.match(/(\d{1,3})\s*%/)?.[1])
  const target = batchSettings.value?.poolTarget
  if (percent > 0 && percent <= 100) {
    const itemCount = target ? `（至少 ${Math.ceil(target * percent / 100)} 件有效候选）` : ''
    return `${percent}%${itemCount}`
  }
  return target && ['in_progress', 'needs_retry'].includes(selectedBatch.value?.state ?? '')
    ? `本批未记录 · 当前版本为 ${CANDIDATE_POOL_START_PERCENT}%`
    : '本批未记录'
})

const poolSourceLabels: Record<string, string> = { hotSpot: '热点趋势', allianceRank: '联盟榜单', selectionSquare: '选品广场' }

function commissionLabel(commission: BatchSettingsSummary['commission']): string {
  if (!commission) return '未保存'
  const { minimum, maximum, legacyUpper } = commission
  if (legacyUpper) return `最高 ${maximum}%（旧版上限设置）`
  if (minimum !== null && maximum !== null) return `${minimum}%–${maximum}%`
  if (minimum !== null) return `最低 ${minimum}%`
  if (maximum !== null) return `最高 ${maximum}%`
  return '未设置'
}

const accountStageLabels: Record<string, string> = {
  queued: '等待处理', account_preflight: '检查账号登录',
  quota_check: '核对配额', candidate_fetch: '读取候选', candidate_refilling: '候选补位',
  cart_pending: '核验并加车', quota_cart: '记录加车', video_pending: '备视频与发布', completed: '已完成'
}

function accountStageLabel(stage: string): string {
  return (knownLabel(accountStageLabels, stage) ?? stage) || '阶段未记录'
}

function accountNextAction(account: SelectionBatchAccount, exception?: SelectionRunLog): string {
  const batch = selectedBatch.value
  if (!batch || !['in_progress', 'needs_retry'].includes(batch.state) || account.state === 'completed') return ''
  if (batch.manuallyPaused) return '批次已手动暂停，等待在选品页继续'
  if (account.state === 'failed') return '查看最近异常，再处理此账号'
  if (account.state === 'needs_retry') {
    const retryAt = Date.parse(account.refillRetryAt ?? '')
    if (Number.isFinite(retryAt)) {
      return '原定补齐 ' + new Date(retryAt).toLocaleString('zh-CN', { hour12: false })
    }
    if (exception?.code === 'WARNING_ACCOUNT_REFILL_LIMIT_REACHED') return '补齐次数已用完，缺额待处理'
    return account.stage === 'candidate_refilling' ? '等待候选补位' : '已保存检查点，等待续跑'
  }
  return ''
}

function toggleAccountDetails(accountId: number): void {
  expandedAccountId.value = expandedAccountId.value === accountId ? null : accountId
}

function showAccountLogs(accountId: number): void {
  logAccountId.value = String(accountId)
  logProductId.value = ''
  timelineSection.value?.scrollIntoView({ block: 'start' })
}

function runRecovery(args: string[]): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    let taskId = ''
    let settled = false
    const queuedEvents: EngineEventPayload[] = []
    let unsubscribe = (): void => undefined
    let timer = 0
    const finish = (error?: Error, value?: Record<string, unknown>): void => {
      if (settled) return
      settled = true
      window.clearTimeout(timer)
      unsubscribe()
      if (error) reject(error)
      else resolve(value ?? {})
    }
    const accept = (event: EngineEventPayload): void => {
      if (event.taskId !== taskId) return
      if (event.type === 'error') {
        finish(new Error(event.message ?? '读取选品日志失败'))
      } else if (event.type === 'result') {
        const result = (event.data ?? {}) as Record<string, unknown>
        if (result.ok === false) finish(new Error(String(result.error ?? '读取选品日志失败')))
        else finish(undefined, result)
      }
    }
    unsubscribe = window.api.engine.onEvent((event) => {
      if (!taskId) queuedEvents.push(event)
      else accept(event)
    })
    timer = window.setTimeout(() => finish(new Error('读取选品日志超时')), 30_000)
    void window.api.engine.run({
      script: 'selection_recovery.py',
      args: ['--db', databasePath, ...args]
    }).then((reply) => {
      if (!reply.taskId) {
        finish(new Error(reply.error ?? '无法启动选品日志查询'))
        return
      }
      taskId = reply.taskId
      queuedEvents.splice(0).forEach(accept)
    }).catch((error: unknown) => {
      finish(error instanceof Error ? error : new Error(String(error)))
    })
  })
}

const selectionStateLabels: Record<string, string> = {
  in_progress: '处理中',
  needs_retry: '待恢复',
  completed: '已完成',
  abandoned: '已结束',
  queued: '等待处理',
  running: '处理中',
  failed: '失败',
  partial: '部分完成',
  skipped: '已跳过'
}

function stateLabel(state: string): string {
  return (knownLabel(selectionStateLabels, state) ?? state) || '未知'
}

function stateTone(state: string): string {
  if (state === 'completed') return 'success'
  if (state === 'needs_retry' || state === 'failed' || state === 'abandoned') return 'warning'
  return 'info'
}

function logLevel(entry: SelectionRunLog): LogLevel {
  const code = String(entry.code ?? '')
  if (code.startsWith('SUCCESS_')) return 'success'
  if (code.startsWith('INFO_')) return 'info'
  if (code.startsWith('WARNING_') || [
    'PRODUCT_ANALYSIS_FILTERED', 'PRODUCT_SKIPPED', 'CATEGORY_QUERY_SKIPPED',
    'PRIORITY_SOURCE_READ_SKIPPED', 'DOUYIN_PRODUCT_ALREADY_QUEUED'
  ].includes(code)) return 'warning'
  return 'error'
}

function logLevelLabel(entry: SelectionRunLog): string {
  const level = logLevel(entry)
  return level === 'success' ? '成功' : level === 'info' ? '记录' : level === 'warning' ? '跳过 / 提醒' : '失败'
}

const logActionLabels: Record<string, string> = {
  ACCOUNT_SWITCH_LOGIN: '账号登录失效',
  ACCOUNT_SWITCH_CAPTCHA: '账号需要安全验证',
  ACCOUNT_SWITCH_DISCONNECT: '账号浏览器连接中断',
  ACCOUNT_CONTEXT_INVALID: '账号资源校验失败',
  ACCOUNT_CONTEXT_MISSING: '缺少账号资源快照',
  BAIYING_NETWORK_ERROR: '百应网络异常',
  BAIYING_RATE_LIMIT: '百应限流',
  BAIYING_11001_UNCONFIRMED: '百应返回 11001，原因未确认',
  CREATOR_LAYOUT_BLOCKED: '抖音发布按钮被遮挡',
  CREATOR_FRESH_SUBMISSION_UNCERTAIN: '抖音提交结果待核对',
  CREATOR_FRESH_CHECKPOINT_FAILED: '抖音发布检查点待核对',
  WARNING_CANDIDATE_POOL_TARGET_UNMET: '候选池尚未达标',
  INFO_BATCH_STARTED: '批次开始',
  INFO_BATCH_RESUMED: '批次恢复',
  SUCCESS_BATCH_COMPLETED: '批次完成',
  ERROR_BATCH_FAILED: '批次失败结束',
  WARNING_BATCH_NEEDS_RETRY: '批次待恢复',
  INFO_ACCOUNT_STARTED: '账号开始处理',
  SUCCESS_ACCOUNT_COMPLETED: '账号处理完成',
  WARNING_ACCOUNT_PARTIAL: '账号部分完成',
  SUCCESS_PRODUCT_SELECTED: '候选初筛通过',
  INFO_CANDIDATE_POOL_READY: '补位候选已就绪',
  SUCCESS_PRODUCT_CART_ADDED: '加车成功',
  SUCCESS_PRIORITY_SOURCE_READ: '优先来源读取成功',
  INFO_PRIORITY_SOURCE_READ: '优先来源读取记录',
  INFO_PRIORITY_SOURCE_EMPTY: '优先来源无商品',
  INFO_PRIORITY_SOURCE_NO_MATCH: '优先来源未匹配当前类目',
  PRIORITY_SOURCE_READ_SKIPPED: '优先来源已跳过',
  WARNING_CONSUMER_DETAIL_REJECTED: '详情不符合条件',
  WARNING_ACCOUNT_REFILL_LIMIT_REACHED: '自动补齐已达上限',
  WARNING_PRODUCT_ANALYSIS_FILTERED: '数据筛选跳过',
  PRODUCT_ANALYSIS_FILTERED: '数据筛选跳过',
  WARNING_PRODUCT_SKIPPED: '商品已跳过',
  PRODUCT_SKIPPED: '商品已跳过',
  DOUYIN_PRODUCT_ALREADY_QUEUED: '重复商品已拦截',
  CATEGORY_QUERY_SKIPPED: '失败类目已跳过',
  CART_NOT_CONFIRMED: '加车未确认',
  DETAIL_OR_ASSET_FAILED: '详情或素材处理失败',
  PRODUCT_STEP_FAILED: '商品处理失败',
  AUTO_PUBLISH_FAILED: '自动发布失败',
  AUTO_PUBLISH_NOT_STARTED: '自动发布未启动',
  PUBLISH_QUEUE_FAILED: '发布队列写入失败',
  IMAGE_TO_VIDEO_FAILED: '图转视频失败',
  DETAIL_IMAGE_RECOVERY_FAILED: '详情图恢复失败',
  DETAIL_IMAGES_MISSING: '详情图校验失败',
  ACCOUNT_STAGE_FAILED: '账号阶段失败',
  ACCOUNT_TASK_FAILED: '账号任务失败'
}

function logActionLabel(entry: SelectionRunLog): string {
  return knownLabel(logActionLabels, entry.code) ?? (logLevel(entry) === 'error' ? `${entry.stage}失败` : entry.stage)
}

const diagnosticSummary = computed(() => {
  const batch = selectedBatch.value
  const productId = logProductId.value.trim()
  if (!batch || (productId && !/^\d{8,20}$/.test(productId))) return ''

  const accountId = Number(logAccountId.value)
  const events = visibleLogs.value.filter((entry) => !accountId || entry.accountId === accountId)
  const relatedAccounts = new Set(events.map((entry) => entry.accountId))
  const accounts = accountSummaries.value.filter((account) =>
    Number.isSafeInteger(account.accountId) && account.accountId > 0 &&
    (!accountId || account.accountId === accountId) && (!productId || relatedAccounts.has(account.accountId)))
  const batchId = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(batch.batchId)
    ? batch.batchId : '未记录'
  const lines = [
    '选品排障摘要',
    '批次 ID ' + batchId,
    '批次状态 ' + (knownLabel(selectionStateLabels, batch.state) ?? '未知'),
    '更新 ' + diagnosticDate(batch.updatedAt)
  ]
  if (Number.isSafeInteger(accountId) && accountId > 0) lines.push('筛选账号 ID ' + accountId)
  if (productId) lines.push('筛选商品 ID ' + productId)
  if (batch.manuallyPaused === true) lines.push('批次已手动暂停')

  for (const account of accounts) {
    const fields = [
      '账号 ID ' + account.accountId,
      knownLabel(selectionStateLabels, account.state) ?? '状态未知',
      knownLabel(accountStageLabels, account.stage) ?? '阶段未记录'
    ]
    const progress = account.progress
    if (progress) {
      const target = progress.target == null ? '' : '/' + diagnosticCount(progress.target)
      fields.push('加车 ' + diagnosticCount(progress.cartCount) + target,
        '发布 ' + diagnosticCount(progress.publishedCount) + target)
    }
    if (account.nextAction) fields.push(account.nextAction)
    lines.push(fields.join(' · '))
  }
  if (productId && !events.length) {
    lines.push('此筛选范围没有匹配的商品记录')
    return lines.join('\n')
  }

  const exceptions = events.filter((entry) =>
    entry.code !== 'WARNING_ACCOUNT_PARTIAL' && ['warning', 'error'].includes(logLevel(entry)))
  const recentEvents = (exceptions.length ? exceptions : events).slice(0, 5)
  if (recentEvents.length) {
    lines.push(exceptions.length ? '最近异常' : '最近过程记录')
    // 对外摘要只拼接受控标签与已验证标识，避免原始消息、详情和标题带出路径或凭证。
    for (const entry of recentEvents) {
      const label = knownLabel(logActionLabels, entry.code)
      const fields = [diagnosticDate(entry.createdAt)]
      if (entry.accountId === 0) fields.push('批次')
      else if (Number.isSafeInteger(entry.accountId) && entry.accountId > 0) fields.push('账号 ID ' + entry.accountId)
      if (/^\d{8,20}$/.test(entry.productId)) fields.push('商品 ID ' + entry.productId)
      if (diagnosticEventStages.has(entry.stage)) fields.push(entry.stage)
      fields.push(label ? label + ' [' + entry.code + ']' : logLevelLabel(entry) + '事件')
      lines.push(fields.join(' · '))
    }
  } else {
    lines.push('此筛选范围暂无过程记录')
  }
  return lines.join('\n')
})

const diagnosticEventStages = new Set([
  '共享候选池', '候选池采集', '候选池补采', '候选分配', '商品数据分析', '商品处理', '商品详情/素材',
  '商品标题屏蔽', '加入选品车', '消费账号商品搜索', '账号登录预检', '账号资源校验',
  '账号选品', '详情图转视频', '写入发布队列', '自动发布', '本批统一发布', '批次末尾补齐'
])

function knownLabel(labels: Record<string, string>, key: string): string | undefined {
  return Object.hasOwn(labels, key) ? labels[key] : undefined
}

function diagnosticDate(value: string): string {
  const timestamp = Date.parse(value)
  return Number.isFinite(timestamp) ? new Date(timestamp).toLocaleString('zh-CN', { hour12: false }) : '时间未知'
}

function diagnosticCount(value: number): string {
  return Number.isSafeInteger(value) && value >= 0 ? String(value) : '—'
}

watch(diagnosticSummary, () => { copyNotice.value = '' })

async function copyDiagnosticSummary(): Promise<void> {
  const text = diagnosticSummary.value
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    if (text === diagnosticSummary.value) copyNotice.value = '已复制排障摘要'
  } catch {
    if (text !== diagnosticSummary.value) return
    copyNotice.value = '剪贴板不可用，请手动复制已选中的摘要'
    diagnosticPreview.value?.focus()
    diagnosticPreview.value?.select()
  }
}

function formatDateTime(value: string): string {
  return value ? value.replace('T', ' ') : '时间未知'
}

async function loadBatchDetails(batchId: string): Promise<void> {
  const requestId = ++detailsRequest
  if (selectedBatchId.value !== batchId) {
    expandedAccountId.value = null
    logAccountId.value = ''
    logProductId.value = ''
  }
  selectedBatchId.value = batchId
  detailsError.value = ''
  selectedBatch.value = null
  batchAccounts.value = []
  runLogs.value = []
  detailsLoading.value = Boolean(batchId)
  if (!batchId) return
  try {
    const result = await runRecovery(['batch', 'logs', '--batch-id', batchId, '--account-summary']) as unknown as BatchDetailsResult
    if (requestId !== detailsRequest) return
    selectedBatch.value = result.batch
    batchAccounts.value = result.accounts ?? []
    runLogs.value = result.runLogs ?? []
  } catch (error) {
    if (requestId === detailsRequest) detailsError.value = error instanceof Error ? error.message : String(error)
  } finally {
    if (requestId === detailsRequest) detailsLoading.value = false
  }
}

async function loadBatches(): Promise<void> {
  if (!databasePath || !databaseAvailable.value || listLoading.value) return
  listLoading.value = true
  pageError.value = ''
  const args = ['batch', 'list', '--limit', String(pageSize), '--offset', String((currentPage.value - 1) * pageSize)]
  if (filters.value.accountId) args.push('--account-id', filters.value.accountId)
  if (filters.value.state) args.push('--state', filters.value.state)
  if (filters.value.startDate) args.push('--start-date', filters.value.startDate)
  if (filters.value.endDate) args.push('--end-date', filters.value.endDate)
  try {
    const result = await runRecovery(args) as unknown as BatchListResult
    batches.value = result.items ?? []
    accountOptions.value = result.accountOptions ?? []
    total.value = Number(result.total ?? 0)
    const stillVisible = batches.value.some((batch) => batch.batchId === selectedBatchId.value)
    if (!stillVisible) await loadBatchDetails(batches.value[0]?.batchId ?? '')
    else if (selectedBatchId.value) await loadBatchDetails(selectedBatchId.value)
  } catch (error) {
    pageError.value = error instanceof Error ? error.message : String(error)
    batches.value = []
    total.value = 0
    await loadBatchDetails('')
  } finally {
    listLoading.value = false
  }
}

function search(): void {
  currentPage.value = 1
  void loadBatches()
}

function resetFilters(): void {
  filters.value = { accountId: '', state: '', startDate: '', endDate: '' }
  currentPage.value = 1
  void loadBatches()
}

function changePage(nextPage: number): void {
  if (nextPage < 1 || nextPage > pageCount.value || nextPage === currentPage.value) return
  currentPage.value = nextPage
  void loadBatches()
}

useAppRefresh(() => loadBatches())
onMounted(async () => {
  try {
    const paths = await window.api.appPaths.get()
    databasePath = paths.databasePath
    databaseAvailable.value = paths.databaseExists
    if (databaseAvailable.value) await loadBatches()
  } catch (error) {
    pageError.value = error instanceof Error ? error.message : String(error)
  }
})

onUnmounted(() => {
  detailsRequest += 1
})
</script>

<template>
  <section class="logs-page">
    <header class="page-header">
      <div>
        <h1>选品记录</h1>
        <p>查看各批次的确认加车、发布结果和异常。</p>
      </div>
      <button class="btn" type="button" :disabled="listLoading || !databaseAvailable" @click="loadBatches">刷新</button>
    </header>

    <section class="filters-card" data-workspace-section="selection-log-filter">
      <label>账号
        <select v-model="filters.accountId" :disabled="listLoading">
          <option value="">全部账号</option>
          <option v-for="account in accountOptions" :key="account.accountId" :value="String(account.accountId)">
            {{ account.accountName }}（ID {{ account.accountId }}）
          </option>
        </select>
      </label>
      <label>批次状态
        <select v-model="filters.state" :disabled="listLoading">
          <option value="">全部状态</option>
          <option value="in_progress">处理中</option>
          <option value="needs_retry">待恢复</option>
          <option value="completed">已完成</option>
          <option value="failed">失败结束</option>
          <option value="abandoned">已结束</option>
        </select>
      </label>
      <label>开始日期<input v-model="filters.startDate" type="date" :disabled="listLoading"></label>
      <label>结束日期<input v-model="filters.endDate" type="date" :disabled="listLoading"></label>
      <div class="filter-actions">
        <button class="btn primary" type="button" :disabled="listLoading" @click="search">筛选</button>
        <button class="btn" type="button" :disabled="listLoading" @click="resetFilters">重置</button>
      </div>
    </section>

    <p v-if="pageError" class="error-banner">{{ userMessage(pageError) }}</p>
    <details v-if="pageError && diagnosticMessage(pageError)"><summary>查看诊断详情</summary><pre>{{ diagnosticMessage(pageError) }}</pre></details>
    <p v-else-if="databaseAvailable === false" class="empty-state">本机还没有选品日志数据库。完成一次选品后，历史批次会显示在这里。</p>

    <div v-else class="logs-layout">
      <section class="batch-panel" data-workspace-section="selection-log-batches">
        <div class="panel-title"><strong>历史批次</strong><span>{{ total }} 个批次</span></div>
        <div v-if="listLoading" class="panel-message">正在读取历史批次…</div>
        <div v-else-if="!batches.length" class="panel-message">没有符合条件的选品批次</div>
        <button
          v-for="batch in batches"
          :key="batch.batchId"
          class="batch-item"
          :class="{ selected: selectedBatchId === batch.batchId }"
          type="button"
          @click="loadBatchDetails(batch.batchId)"
        >
          <span class="batch-item-head">
            <b>{{ formatDateTime(batch.createdAt) }}</b>
            <i class="state-pill" :class="'is-' + stateTone(batch.state)">{{ stateLabel(batch.state) }}</i>
          </span>
          <span class="batch-item-accounts">{{ batch.accountNames || '账号信息缺失' }}</span>
          <span class="batch-item-meta">{{ batch.accountCount }} 个账号 · {{ batch.logCount }} 条日志</span>
          <small class="batch-id">{{ batch.batchId }}</small>
        </button>
        <div v-if="total > pageSize" class="pagination">
          <button class="btn" type="button" :disabled="listLoading || currentPage <= 1" @click="changePage(currentPage - 1)">上一页</button>
          <span>第 {{ currentPage }} / {{ pageCount }} 页</span>
          <button class="btn" type="button" :disabled="listLoading || currentPage >= pageCount" @click="changePage(currentPage + 1)">下一页</button>
        </div>
      </section>

      <section class="detail-panel" data-workspace-section="selection-log-detail">
        <div v-if="detailsLoading" class="panel-message">正在读取批次详情…</div>
        <div v-else-if="detailsError">
          <p class="error-banner">{{ userMessage(detailsError) }}</p>
          <details v-if="diagnosticMessage(detailsError)"><summary>查看诊断详情</summary><pre>{{ diagnosticMessage(detailsError) }}</pre></details>
        </div>
        <div v-else-if="selectedBatch" class="batch-detail">
          <header class="detail-header">
            <div>
              <div class="detail-title"><h2>批次详情</h2><i class="state-pill" :class="'is-' + stateTone(selectedBatch.state)">{{ stateLabel(selectedBatch.state) }}</i></div>
              <p>{{ selectedBatch.batchId }}</p>
              <small>创建：{{ formatDateTime(selectedBatch.createdAt) }}　最近更新：{{ formatDateTime(selectedBatch.updatedAt) }}</small>
            </div>
          </header>

          <section class="accounts-section">
            <dl v-if="accountSummaries.length" class="batch-metrics" aria-label="本批账号结果">
              <div><dt>已确认加车</dt><dd>{{ batchOverview.cart ?? '—' }}</dd></div>
              <div><dt>抖音确认发布</dt><dd>{{ batchOverview.published ?? '—' }}</dd></div>
              <div><dt>待恢复账号</dt><dd :class="{ 'attention-count': batchOverview.retry > 0 }">{{ batchOverview.retry }}</dd></div>
            </dl>
            <h3>账号处理情况</h3>
            <div v-if="accountSummaries.length" class="account-table-wrap" role="region" aria-label="本批账号结果，可横向滚动" tabindex="0">
              <table class="account-results">
                <thead>
                  <tr><th scope="col">账号</th><th scope="col">当前状态</th><th scope="col">确认加车</th><th scope="col">确认发布</th></tr>
                </thead>
                <tbody>
                  <template v-for="account in accountSummaries" :key="account.accountId">
                    <tr class="account-summary-row" :class="{ 'account-result-selected': expandedAccountId === account.accountId }"
                      @click="toggleAccountDetails(account.accountId)">
                      <th scope="row">
                        <button class="account-detail-toggle" type="button"
                          :aria-expanded="expandedAccountId === account.accountId"
                          :aria-controls="expandedAccountId === account.accountId ? 'selection-account-' + account.accountId : undefined"
                          @click.stop="toggleAccountDetails(account.accountId)">
                          <strong>{{ account.accountName }}</strong>
                          <small>ID {{ account.accountId }} · {{ expandedAccountId === account.accountId ? '收起' : '展开' }}</small>
                        </button>
                      </th>
                      <td>
                        <span class="state-pill" :class="'is-' + stateTone(account.state)">{{ stateLabel(account.state) }}</span>
                        <small class="account-stage">{{ accountStageLabel(account.stage) }}</small>
                      </td>
                      <td class="account-number">{{ account.progress?.cartCount ?? '—' }}</td>
                      <td class="account-number">
                        <b>{{ account.progress?.publishedCount ?? '—' }}</b>
                        <template v-if="account.progress && account.progress.target !== null"> / {{ account.progress.target }}</template>
                      </td>
                    </tr>
                    <tr v-if="expandedAccountId === account.accountId" :id="'selection-account-' + account.accountId" class="account-detail-row">
                      <td colspan="4">
                        <p v-if="account.exception" class="account-exception"><strong>最近异常</strong> {{ logActionLabel(account.exception) }} · {{ userMessage(account.exception.message) }}</p>
                        <p v-else-if="account.state === 'failed' && account.error" class="account-exception"><strong>最近异常</strong> {{ userMessage(account.error) }}</p>
                        <p v-if="account.nextAction" class="account-next">{{ account.nextAction }}</p>
                        <details v-if="account.error" class="account-detail">
                          <summary>技术细节</summary>
                          <pre>{{ account.error }}</pre>
                        </details>
                        <div class="account-footer">
                          <small>更新于 {{ formatDateTime(account.updatedAt) }}</small>
                          <button class="account-log-link" type="button" @click="showAccountLogs(account.accountId)">查看此账号过程日志</button>
                        </div>
                      </td>
                    </tr>
                  </template>
                </tbody>
              </table>
            </div>
            <p v-else class="panel-message">此批次没有账号处理记录。</p>
          </section>

          <details class="batch-settings diagnostic-copy">
            <summary>排障摘要</summary>
            <div v-if="diagnosticSummary" class="diagnostic-copy-body">
              <label for="diagnostic-summary-text">分享前预览 · 随下方账号和商品筛选更新</label>
              <textarea id="diagnostic-summary-text" ref="diagnosticPreview" :value="diagnosticSummary" rows="9" readonly></textarea>
              <div class="diagnostic-copy-actions">
                <button class="btn primary" type="button" @click="copyDiagnosticSummary">复制排障摘要</button>
                <span role="status">{{ copyNotice }}</span>
              </div>
            </div>
            <p v-else class="diagnostic-copy-hint">请输入完整商品 ID，或清空商品筛选查看摘要。</p>
          </details>

          <details class="batch-settings">
            <summary>本批实际设置</summary>
            <template v-if="batchSettings">
              <dl class="settings-grid">
                <div><dt>候选池模式</dt><dd>{{ batchSettings.poolMode === 'quota' ? '按来源与品类配额' : batchSettings.poolMode === 'total' ? '按总量' : '未保存' }}</dd></div>
                <div><dt>本批候选池</dt><dd>已保存 {{ batchSettings.savedCount ?? '—' }} 件 · 目标 {{ batchSettings.poolTarget ?? '—' }} 件</dd></div>
                <div><dt>启动门槛</dt><dd>{{ startupThreshold }}</dd></div>
                <div><dt>候选池佣金区间</dt><dd>{{ commissionLabel(batchSettings.commission) }}</dd></div>
                <div class="settings-wide"><dt>采集账号</dt>
                  <dd v-if="batchSettings.collectorIds.length">
                    {{ batchSettings.collectorIds.map((id) => batchAccounts.find((account) => account.accountId === id)?.accountName || `ID ${id}`).join('、') }}
                  </dd>
                  <dd v-else>未保存</dd>
                </div>
                <div class="settings-wide">
                  <dt>所选历史候选池</dt>
                  <dd><code v-if="batchSettings.selectedPoolId">{{ batchSettings.selectedPoolId }}</code><span v-else>未指定</span></dd>
                </div>
                <div class="settings-wide">
                  <dt>本批池中保留的复用候选</dt>
                  <dd>{{ batchSettings.savedCount === null ? '未保存候选池' : `${reusedCandidateCount} 件` }}</dd>
                  <details v-if="batchSettings.reuseOrigins.length" class="settings-origins">
                    <summary>查看来源批次</summary>
                    <ul>
                      <li v-for="item in batchSettings.reuseOrigins" :key="item.batchId">
                        <code>{{ item.batchId }}</code> · {{ item.count }} 件
                      </li>
                    </ul>
                  </details>
                </div>
                <div v-if="latestPoolImport" class="settings-wide">
                  <dt>最近导入记录</dt><dd>{{ latestPoolImport.message }}</dd>
                </div>
                <div class="settings-wide">
                  <dt>采集来源</dt>
                  <dd><ul class="settings-tags">
                    <li v-for="source in batchSettings.sources" :key="source.key">
                      {{ poolSourceLabels[source.key] || source.key }} ·
                      {{ source.enabled === null ? '未保存开关' : source.enabled ? '开启' : '关闭' }}<template v-if="source.collected !== null"> · 已存 {{ source.collected }} 件</template>
                    </li>
                  </ul></dd>
                </div>
                <div class="settings-wide">
                  <dt>候选池排除类目</dt>
                  <dd v-if="batchSettings.exclusions === null">未保存</dd>
                  <dd v-else-if="!batchSettings.exclusions.length">未设置</dd>
                  <dd v-else><ul class="settings-tags">
                    <li v-for="(category, index) in batchSettings.exclusions" :key="index" :title="`类目 ID ${category.id}`">
                      {{ category.level }} 级 · {{ category.label }}
                    </li>
                  </ul></dd>
                </div>
                <div v-if="batchAccounts.length" class="settings-wide">
                  <dt>各账号目标</dt>
                  <dd><ul class="settings-tags">
                    <li v-for="account in batchAccounts" :key="account.accountId">
                      {{ account.accountName }} · {{ account.selectionTarget == null ? '未保存' : `${account.selectionTarget} 件` }}
                    </li>
                  </ul></dd>
                </div>
              </dl>
              <details v-if="batchSettings.quotaRules.length" class="settings-quotas">
                <summary>查看来源与品类配额</summary>
                <ul>
                  <li v-for="(rule, index) in batchSettings.quotaRules" :key="index">
                    <strong>{{ poolSourceLabels[rule.source] || rule.source }}<template v-if="rule.source === 'allianceRank' && rule.rankBoard"> · {{ rule.rankBoard }}</template></strong>
                    <span>{{ rule.category || '全部允许类目' }}</span>
                    <span>原配额 {{ rule.target ?? '—' }} 件<template v-if="rule.effectiveTarget !== null && rule.effectiveTarget !== rule.target"> · 调整后 {{ rule.effectiveTarget }} 件</template> · 已存 {{ rule.collected ?? '—' }} 件</span>
                  </li>
                </ul>
              </details>
            </template>
            <p v-else class="panel-message">本批次没有保存设置快照。</p>
          </details>

          <section ref="timelineSection" class="timeline-section">
            <div class="timeline-header">
              <div><h3>过程记录</h3><span>{{ visibleLogs.length }} 条</span></div>
              <div class="timeline-filters">
                <label v-if="batchAccounts.length">账号
                  <select v-model="logAccountId">
                    <option value="">全部账号</option>
                    <option v-for="account in batchAccounts" :key="account.accountId" :value="String(account.accountId)">
                      {{ account.accountName }}（ID {{ account.accountId }}）
                    </option>
                  </select>
                </label>
                <label>商品 ID
                  <input v-model.trim="logProductId" type="search" inputmode="numeric" autocomplete="off" placeholder="输入完整商品 ID">
                </label>
              </div>
            </div>
            <p v-if="!visibleLogs.length" class="panel-message">当前筛选下没有过程日志。旧批次可能没有保存成功事件。</p>
            <div ref="logList" class="product-list-scroll" role="region" aria-label="选品过程记录" tabindex="0">
            <details v-for="entry in pageLogs" :key="entry.id" class="log-entry product-list-lazy-row">
              <summary>
                <span class="log-entry-head">
                  <strong>{{ entry.accountId === 0 ? '批次' : entry.accountName }}<span v-if="entry.productTitle"> · {{ entry.productTitle }}</span></strong>
                  <time>{{ formatDateTime(entry.createdAt) }}</time>
                </span>
                <span class="log-action">
                  <i class="log-level" :class="'is-' + logLevel(entry)">{{ logLevelLabel(entry) }}</i>
                  <b>{{ logActionLabel(entry) }}</b>
                  <span v-if="entry.productId">商品 ID {{ entry.productId }}</span>
                </span>
              </summary>
              <div class="log-detail">
                <p class="log-message" :class="'is-' + logLevel(entry)">{{ userMessage(entry.message) }}</p>
                <details v-if="entry.detail || entry.code || diagnosticMessage(entry.message)">
                  <summary>查看技术细节 · {{ entry.code }}</summary>
                  <pre>{{ entry.detail || diagnosticMessage(entry.message) || '没有附加技术信息。' }}</pre>
                </details>
              </div>
            </details>
            </div>
            <ProductListPageSize label="选品过程记录" v-bind="logPager" @update:size="logPage.setSize" @update:page="logPage.setPage" />
          </section>
        </div>
        <div v-else class="panel-message">选择左侧批次查看账号状态和过程记录。</div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.logs-page { display: flex; flex: 1; flex-direction: column; min-width: 0; min-height: 0; gap: 12px; overflow: auto; color: var(--text); }
.page-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; }
.page-header h1 { margin: 0; font-size: 20px; }
.page-header p { margin: 5px 0 0; color: var(--text-muted); font-size: 12px; }
.filters-card { display: grid; grid-template-columns: repeat(4, minmax(130px, 1fr)) auto; align-items: end; gap: 10px; padding: 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); box-shadow: var(--shadow-card); }
.filters-card label, .timeline-header label { display: flex; flex-direction: column; gap: 5px; color: var(--text-muted); font-size: 11px; }
.filters-card input, .filters-card select, .timeline-header select, .timeline-header input { width: 100%; min-width: 0; height: 32px; padding: 0 8px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); color: var(--text); }
.filter-actions { display: flex; gap: 7px; }
.btn { min-height: 32px; padding: 0 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); color: var(--text); cursor: pointer; }
.btn.primary { border-color: var(--brand); background: var(--brand); color: #fff; }
.btn:disabled { cursor: default; opacity: .5; }
.logs-layout { display: grid; flex: 1; grid-template-columns: minmax(240px, 300px) minmax(0, 1fr); gap: 12px; min-height: 420px; }
.batch-panel, .detail-panel { min-width: 0; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); box-shadow: var(--shadow-card); }
.batch-panel { display: flex; flex-direction: column; align-self: start; max-height: 100%; overflow: auto; }
.panel-title { display: flex; justify-content: space-between; padding: 12px; border-bottom: 1px solid var(--border); font-size: 13px; }
.panel-title span, .timeline-header > div > span { color: var(--text-muted); font-size: 11px; }
.batch-item { display: flex; flex-direction: column; align-items: stretch; gap: 5px; padding: 11px 12px; border-bottom: 1px solid var(--border); background: transparent; color: var(--text); text-align: left; cursor: pointer; }
.batch-item:hover, .batch-item.selected { background: var(--brand-soft); }
.batch-item.selected { box-shadow: inset 3px 0 var(--brand); font-weight: 600; }
.batch-item-head, .log-entry-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.batch-item-head b, .log-entry-head strong { min-width: 0; overflow-wrap: anywhere; font-size: 12px; }
.batch-item-accounts { color: var(--text); font-size: 12px; }
.batch-item-meta, .batch-id, .account-footer small, .log-entry time { color: var(--text-muted); font-size: 10px; }
.batch-id { overflow-wrap: anywhere; }
.state-pill, .log-level { display: inline-flex; flex: 0 0 auto; align-items: center; min-height: 19px; padding: 1px 7px; border: 0; border-radius: 10px; font-size: 10px; font-style: normal; font-weight: 500; }
.state-pill.is-success, .log-level.is-success { background: #e7f6ee; color: #087443; }
.state-pill.is-info, .log-level.is-info { background: var(--brand-soft); color: var(--brand); }
.state-pill.is-warning, .log-level.is-warning { background: #fff4dc; color: #9a6700; }
.log-level.is-error { background: #fdecea; color: #a33125; }
.pagination { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 10px; }
.pagination span { color: var(--text-muted); font-size: 11px; }
.pagination .btn { min-height: 28px; padding: 0 8px; font-size: 11px; }
.detail-panel { min-height: 420px; overflow: auto; }
.batch-detail { padding: 14px; }
.detail-header { padding-bottom: 12px; border-bottom: 1px solid var(--border); }
.detail-title { display: flex; align-items: center; gap: 9px; }
.detail-title h2 { margin: 0; font-size: 16px; }
.detail-header p { margin: 6px 0; overflow-wrap: anywhere; font: 11px Consolas, monospace; color: var(--text-muted); }
.detail-header small { color: var(--text-muted); font-size: 10px; }
.batch-settings { margin-top: 12px; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); font-size: 12px; }
.batch-settings > summary { color: var(--text); font-weight: 600; cursor: pointer; }
.diagnostic-copy-body { display: grid; gap: 8px; margin-top: 10px; }
.diagnostic-copy-body label, .diagnostic-copy-hint { color: var(--text-muted); font-size: 11px; }
.diagnostic-copy-hint { margin: 10px 0 0; }
.diagnostic-copy-body textarea { box-sizing: border-box; width: 100%; min-height: 100px; padding: 9px 10px; resize: vertical; border: 1px solid var(--border); border-radius: var(--radius-control); background: var(--bg-panel); color: var(--text); font: 12px/1.5 Consolas, monospace; }
.diagnostic-copy-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; color: var(--text-muted); font-size: 11px; }
.settings-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 18px; margin: 12px 0 0; }
.settings-grid .settings-wide { grid-column: 1 / -1; }
.settings-grid dt { margin-bottom: 4px; color: var(--text-muted); font-size: 11px; }
.settings-grid dd { margin: 0; overflow-wrap: anywhere; }
.settings-tags { display: flex; flex-wrap: wrap; gap: 5px; margin: 0; padding: 0; list-style: none; }
.settings-tags li { padding: 3px 7px; border: 1px solid var(--border); border-radius: 5px; background: var(--bg-panel); }
.settings-origins, .settings-quotas { margin-top: 5px; color: var(--text-muted); }
.settings-origins summary, .settings-quotas summary { cursor: pointer; }
.settings-origins ul, .settings-quotas ul { display: grid; gap: 5px; margin: 6px 0 0; padding-left: 18px; overflow-wrap: anywhere; }
.settings-quotas li span { margin-left: 8px; }
.accounts-section, .timeline-section { padding-top: 12px; }
.accounts-section h3, .timeline-section h3 { margin: 0; font-size: 13px; }
.batch-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin: 0 0 12px; }
.batch-metrics > div { padding: 7px 10px; border: 1px solid var(--border); border-radius: var(--radius-control); }
.batch-metrics dt { color: var(--text-muted); font-size: 11px; }
.batch-metrics dd { margin: 4px 0 0; font-size: 17px; font-weight: 600; font-variant-numeric: tabular-nums; }
.batch-metrics .attention-count { color: var(--warning); }
.account-table-wrap { margin-top: 7px; overflow: auto; border: 1px solid var(--border); border-radius: var(--radius-control); }
.account-results { width: 100%; min-width: 470px; border-collapse: collapse; text-align: left; font-size: 12px; }
.account-results th, .account-results td { padding: 7px 9px; border-bottom: 1px solid var(--border); }
.account-results tr:last-child > * { border-bottom: 0; }
.account-results thead { background: var(--surface-muted); color: var(--text-muted); white-space: nowrap; }
.account-results tbody th { width: 39%; text-align: left; }
.account-summary-row { cursor: pointer; }
.account-summary-row:hover, .account-result-selected { background: var(--brand-soft); }
.account-detail-toggle { display: flex; flex-direction: column; align-items: flex-start; gap: 3px; width: 100%; padding: 0; border: 0; background: transparent; text-align: left; color: var(--text); overflow-wrap: anywhere; }
.account-detail-toggle small, .account-stage { color: var(--text-muted); font-size: 10px; }
.account-stage { display: block; margin-top: 3px; }
.account-number { white-space: nowrap; font-variant-numeric: tabular-nums; }
.account-detail-row td { background: var(--bg-app); }
.account-exception, .account-next { margin: 5px 0 0; font-size: 11px; line-height: 1.5; overflow-wrap: anywhere; }
.account-exception strong { margin-right: 6px; color: var(--warning); }
.account-next { color: var(--brand); }
.account-footer { display: flex; align-items: baseline; flex-wrap: wrap; margin-top: 5px; gap: 5px 12px; color: var(--text-muted); font-size: 11px; }
.account-log-link { padding: 3px 0; border: 0; background: transparent; color: var(--brand); font: inherit; cursor: pointer; text-decoration: underline; text-underline-offset: 2px; }
.account-detail { margin-top: 4px; color: var(--text-muted); font-size: 11px; }
.account-detail summary { cursor: pointer; }
.timeline-header { display: flex; align-items: end; justify-content: space-between; flex-wrap: wrap; gap: 12px; padding-bottom: 7px; border-bottom: 1px solid var(--border); }
.timeline-header > div { display: flex; align-items: baseline; gap: 8px; }
.timeline-filters { flex: 1 1 320px; justify-content: flex-end; flex-wrap: wrap; }
.timeline-filters label { flex: 1 1 140px; max-width: 220px; }
.log-entry { padding: 10px 0; border-bottom: 1px solid var(--border); }
.log-entry-head strong { color: var(--text); }
.log-entry time { white-space: nowrap; }
.log-action { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; margin-top: 6px; color: var(--text-muted); font-size: 10px; }
.log-action b { color: var(--text); font-size: 11px; }
.log-message { margin: 5px 0; font-size: 11px; line-height: 1.5; overflow-wrap: anywhere; }
.log-message.is-success { color: #087443; }
.log-message.is-info { color: var(--text); }
.log-message.is-warning { color: #8a5b00; }
.log-message.is-error { color: #a33125; }
.log-detail { margin-top: 6px; padding-left: 12px; border-left: 2px solid var(--border); }
.log-entry details { color: var(--text-muted); font-size: 10px; }
.log-entry summary { cursor: pointer; }
.log-entry pre, .account-detail pre { max-height: 240px; margin: 6px 0 0; padding: 8px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; border-radius: var(--radius); background: var(--bg-app); font: 10px/1.45 Consolas, monospace; }
.panel-message, .empty-state { padding: 20px 12px; color: var(--text-muted); text-align: center; font-size: 12px; }
.empty-state, .error-banner { margin: 0; padding: 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); }
.error-banner { color: #a33125; background: #fdecea; font-size: 12px; }
@media (max-width: 1200px) {
  .filters-card { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .filter-actions { grid-column: 1 / -1; }
}
@media (max-width: 1050px) {
  .logs-layout { grid-template-columns: 1fr; }
  .batch-panel { max-height: 235px; }
  .detail-panel { min-height: 300px; }
}
@media (max-width: 600px) { .batch-metrics { grid-template-columns: repeat(auto-fit, minmax(88px, 1fr)); } }
.logs-page { gap: 14px; }
.page-header h1 { font-size: 24px; letter-spacing: -.03em; }
.filters-card { gap: 10px; padding: 14px; }
.filters-card input, .filters-card select, .timeline-header select, .timeline-header input { min-height: 32px; border-radius: var(--radius-control); background: var(--bg-panel); }
.btn { min-height: 32px; border-radius: var(--radius-control); }
.logs-layout { gap: 14px; }
.panel-title { padding: 14px; font-weight: 600; }
.batch-item { padding: 11px 14px; }
.batch-detail { padding: 16px; }
</style>
