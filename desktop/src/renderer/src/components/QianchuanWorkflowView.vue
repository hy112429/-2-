<script setup lang="ts">
import ProductListPageSize, { useProductListPage } from './ProductListPageSize.vue'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import QianchuanOverviewView from './QianchuanOverviewView.vue'
import QianchuanPlansView from './QianchuanPlansView.vue'
import { useAppRefresh } from '../utils/app_refresh'

interface WorkflowBinding {
  account_id: number
  account_name: string
  account_status?: string
  qianchuan_account_id: number | null
  qc_name: string | null
  qc_id: string | null
  principal_account_id: number | null
  principal_name?: string | null
  target_ready?: boolean
  target_error?: string
}
interface WorkflowCandidate {
  publishQueueId: number
  accountId: number
  qianchuanAccountId: number
  principalAccountId: number
  productId: string
  productName: string
  advertiserId: string
  canCreate: boolean
  existingPlanId?: number
  existingPlanStatus?: string
  existingPlanRunnable?: boolean
  planReviewRequired?: boolean
  reason?: string
  materialCount?: number
  dailyBudgetYuan?: number
  commissionRate?: number
  roiTarget?: number
  videoSource?: string
  scheduleState?: string
  scheduledAt?: string
}
interface WorkflowJob {
  id: number
  accountId?: number
  qianchuanAccountId?: number
  productId: string
  status: string
  scheduledDate?: string
  nextRetryAt?: string | null
  remoteMaterialId?: string
}
interface WorkflowRun {
  publishQueueId: number
  accountId: number
  productId: string
  productName?: string
  assetIds?: number[]
  uploadJobIds?: number[]
  status: string
  reason?: string
  qianchuanAccountId?: number | null
  advertiserId?: string
  cartDownload?: { status: string; uniqueCount: number; error?: string; nextRetryAt?: string }
}
interface CartDownloadCheckpoint {
  status: string
  nextRetryAt: string
  uniqueCount: number
}
interface WorkflowPlanJob {
  id: number
  publish_queue_id: number
  account_id: number
  qianchuan_account_id: number
  advertiser_id: string
  product_id: string
  product_name?: string
  daily_budget_yuan: number
  commission_rate: number
  roi_target: number
  status: string
  schedule_state?: string
  remote_plan_id?: string
  plan_name?: string
  reason?: string
}

interface ExecutionBinding extends WorkflowBinding {
  qianchuan_account_id: number
  principal_account_id: number
  qc_id: string
}
interface ExecutionAccountOption {
  id: number
  name: string
  bindings: ExecutionBinding[]
}
const executionStages = {
  prepare: '准备素材',
  upload: '上传并回读',
  confirm: '确认预算与 ROI',
  publish: '发布并回读'
} as const
type ExecutionStage = keyof typeof executionStages
const executionStates = {
  waiting: '待处理',
  running: '处理中',
  ready: '待确认',
  blocked: '待处理原因',
  scheduled: '已排期或保留草稿',
  existing: '已有已发布计划',
  published: '已回读计划 ID'
} as const
type ExecutionState = keyof typeof executionStates
interface ExecutionProduct {
  queueId: number
  accountId: number
  productId: string
  name: string
  stage: ExecutionStage
  state: ExecutionState
  reason: string
  materialCount: number
  lastMaterialId?: string
  remotePlanId?: string
}
interface PreviewProduct {
  candidate: WorkflowCandidate
  state: 'ready' | 'material' | 'existing' | 'scheduled' | 'blocked'
  reason: string
}
interface PreviewAdvertiser {
  binding: ExecutionBinding
  products: Array<PreviewProduct & { binding: ExecutionBinding }>
  readyCount: number
  materialCount: number
  estimatedDailyBudget: number
}
const previewStates: Record<PreviewProduct['state'], string> = {
  ready: '本地建计划条件已齐',
  material: '待准备素材',
  existing: '已有发布计划',
  scheduled: '独立定时处理',
  blocked: '暂不可建计划'
}

const emit = defineEmits<{
  (event: 'navigate', value: string): void
  (event: 'open-qianchuan-accounts'): void
}>()

type SettingsTab = 'plan' | 'upload' | 'limits'
const settingsDialogOpen = ref(false)
const settingsTab = ref<SettingsTab>('plan')
const workflowView = ref<'plans' | 'candidates' | 'execution'>('plans')
const materialsDialogOpen = ref(false)
function openSettingsDialog(): void {
  executionPreview.value = null
  materialsDialogOpen.value = false
  settingsTab.value = 'plan'
  settingsDialogOpen.value = true
}
function closeSettingsDialog(): void {
  settingsDialogOpen.value = false
}
function openMaterialsDialog(): void {
  settingsDialogOpen.value = false
  materialsDialogOpen.value = true
}

const workflowBusy = ref(false)
const waitingForWorkflowLogin = ref(false)
let resolveWorkflowLogin: ((proceed: boolean) => void) | undefined
let workflowViewClosed = false
const workflowProgress = ref('')
const workflowMessage = ref('')
const productSearch = ref('')
const bindingReady = ref(false)
const bindingMessage = ref('正在检查千川 ID 绑定…')
const executionOptions = ref<ExecutionAccountOption[]>([])
const chosenTargets = ref<Record<number, number>>({})
const executionTargets = ref<ExecutionBinding[]>([])
const executionProducts = ref<Record<number, ExecutionProduct>>({})
const executionPreview = ref<{ scopeKey: string; advertisers: PreviewAdvertiser[] } | null>(null)
const previewLoading = ref(false)
const previewError = ref('')
const activeQueueId = ref<number>()
const activeProduct = computed(() => activeQueueId.value === undefined ? undefined : executionProducts.value[activeQueueId.value])
const chosenAccounts = computed(() => executionOptions.value.filter((account) => account.id in chosenTargets.value))
const executionGroups = computed(() => {
  const byAccount = new Map<number, ExecutionProduct[]>()
  for (const item of Object.values(executionProducts.value)) {
    const products = byAccount.get(item.accountId) ?? []
    products.push(item)
    byAccount.set(item.accountId, products)
  }
  return executionTargets.value.map((binding) => {
    const products = byAccount.get(binding.account_id) ?? []
    return {
      binding, products,
      published: products.filter((product) => product.state === 'published').length,
      blocked: products.filter((product) => product.state === 'blocked').length
    }
  })
})
const readyToStart = computed(() => chosenAccounts.value.length > 0 && chosenAccounts.value.every(
  (account) => account.bindings.some((binding) => binding.qianchuan_account_id === chosenTargets.value[account.id])
))
const selectedBindings = computed(() => chosenAccounts.value.flatMap((account) =>
  account.bindings.filter((binding) => binding.qianchuan_account_id === chosenTargets.value[account.id])
))
const executionScopeKey = computed(() => JSON.stringify([
  productSearch.value.trim(), readyToStart.value, selectedBindings.value.map(targetOf)
]))
const currentPreview = computed(() => executionPreview.value?.scopeKey === executionScopeKey.value ? executionPreview.value : null)
const previewPage = useProductListPage(computed(() => currentPreview.value?.advertisers.flatMap(group => group.products) ?? []))
const executionPage = useProductListPage(computed(() => executionGroups.value.flatMap(group => group.products)))
const { bind: previewPager, list: previewList } = previewPage
const { bind: executionPager, list: executionList } = executionPage
const previewItems = computed(() => new Set(previewPage.items.value))
const executionItems = computed(() => new Set(executionPage.items.value))
watch(currentPreview, () => previewPage.setPage(1))
const canStartPreviewedRun = computed(() => readyToStart.value && currentPreview.value?.advertisers.some(
  (advertiser) => advertiser.products.length > 0
))
watch(executionScopeKey, () => {
  executionPreview.value = null
  previewError.value = ''
})

function checked(data: Record<string, unknown>): Record<string, unknown> {
  if (data.ok === false) throw new Error(String(data.error ?? '操作失败'))
  return data
}
function rows<T>(data: Record<string, unknown>): T[] {
  return Array.isArray(data.rows) ? data.rows as T[] : []
}
function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}
function today(): string {
  const now = new Date()
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
}

function candidateMatchesBinding(candidate: WorkflowCandidate, binding: ExecutionBinding, productId: string): boolean {
  return ![38, 39].includes(candidate.publishQueueId) && candidate.accountId === binding.account_id &&
    candidate.qianchuanAccountId === binding.qianchuan_account_id &&
    candidate.principalAccountId === binding.principal_account_id &&
    String(candidate.advertiserId ?? '').trim() === binding.qc_id &&
    (!productId || candidate.productId === productId)
}

function targetOf(binding: ExecutionBinding) {
  return { accountId: binding.account_id, qianchuanAccountId: binding.qianchuan_account_id,
    principalAccountId: binding.principal_account_id, advertiserId: binding.qc_id }
}

async function readExecutionCandidates(binding: ExecutionBinding, productId: string): Promise<WorkflowCandidate[]> {
  const result = checked(await window.api.qianchuan.planCandidates(targetOf(binding)))
  return rows<WorkflowCandidate>(result).filter((item) => candidateMatchesBinding(item, binding, productId))
}

function finishWorkflowLoginWait(proceed: boolean): void {
  const resolve = resolveWorkflowLogin
  resolveWorkflowLogin = undefined
  waitingForWorkflowLogin.value = false
  resolve?.(proceed)
}

async function openWorkflowWorkbench(binding: ExecutionBinding): Promise<boolean> {
  const target = targetOf(binding)
  let tabId: string | undefined
  while (!workflowViewClosed) {
    workflowProgress.value = `正在打开千川并核对广告主 · ${binding.qc_name || binding.account_name}`
    const result = await window.api.qianchuan.openLogin(target.accountId, {
      advertiserId: target.advertiserId, principalAccountId: target.principalAccountId, tabId
    })
    if (workflowViewClosed) return false
    if (result.ok) return true
    if (!result.loginRequired || !result.workflowTabId) {
      throw new Error(result.error ?? '共享千川浏览器未确认目标广告主')
    }
    tabId = result.workflowTabId
    workflowProgress.value = `${binding.qc_name || binding.account_name} · ${result.error ?? '请完成千川登录或验证'}`
    waitingForWorkflowLogin.value = true
    const proceed = await new Promise<boolean>((resolve) => { resolveWorkflowLogin = resolve })
    if (!proceed) return false
  }
  return false
}

function toggleExecutionAccount(account: ExecutionAccountOption, selected: boolean): void {
  if (selected) chosenTargets.value[account.id] = account.bindings.length === 1 ? account.bindings[0].qianchuan_account_id : 0
  else delete chosenTargets.value[account.id]
}

function setExecutionProduct(
  queueId: number, stage: ExecutionStage, state: ExecutionState, reason = '', remotePlanId?: string
): void {
  const product = executionProducts.value[queueId]
  if (!product || product.state === 'published') return
  Object.assign(product, { stage, state, reason, remotePlanId })
  if (state === 'running' || state === 'ready') activeQueueId.value = queueId
}

async function targetConflicts(binding: ExecutionBinding, queueIds: number[]): Promise<Map<number, string>> {
  if (!queueIds.length) return new Map()
  const result = checked(await window.api.qianchuan.checkPostPublishTargets(queueIds, targetOf(binding)))
  return new Map(rows<{ publishQueueId: number; reason: string }>(result).map((item) => [item.publishQueueId, item.reason]))
}

async function candidateTargetConflicts(binding: ExecutionBinding, candidates: WorkflowCandidate[]): Promise<Map<number, string>> {
  const queueIds = candidates
    .filter((item) => item.existingPlanStatus !== 'published' && (!item.scheduleState || item.scheduleState === 'cancelled'))
    .map((item) => item.publishQueueId)
  try {
    return await targetConflicts(binding, queueIds)
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error)
    return new Map(queueIds.map((id) => [id, reason]))
  }
}

function waitsForUploadMaterial(candidate: WorkflowCandidate): boolean {
  return !candidate.reason || /等待新增可用素材|没有可用的已上传素材/.test(candidate.reason)
}

function previewProduct(candidate: WorkflowCandidate, conflict?: string): PreviewProduct {
  if (candidate.existingPlanStatus === 'published') return { candidate, state: 'existing', reason: '可以继续已入队的素材' }
  if (candidate.scheduleState && candidate.scheduleState !== 'cancelled') {
    return { candidate, state: 'scheduled', reason: candidate.scheduleState === 'confirm_required'
      ? '定时设置待重新确认' : (candidate.scheduledAt ?? '').replace('T', ' ') }
  }
  if (conflict || candidate.planReviewRequired) {
    return { candidate, state: 'blocked', reason: conflict || candidate.reason || '该广告主有计划结果待核查' }
  }
  if (candidate.canCreate || candidate.existingPlanRunnable) return { candidate, state: 'ready', reason: '' }
  if (candidate.videoSource !== 'my_video' && waitsForUploadMaterial(candidate)) {
    const budgetReady = (candidate.dailyBudgetYuan ?? 0) >= 50
    const roiReady = (candidate.roiTarget ?? 0) > 0
    if (budgetReady && roiReady) return { candidate, state: 'material', reason: candidate.reason || '' }
    return { candidate, state: 'blocked', reason: !budgetReady ? '计划日预算未设置或不足 50 元' : '缺少有效佣金率，无法计算保本 ROI' }
  }
  return { candidate, state: 'blocked', reason: candidate.reason || '请到计划管理查看处理状态' }
}

async function loadExecutionPreview(): Promise<void> {
  if (workflowBusy.value || previewLoading.value || !readyToStart.value) return
  const scopeKey = executionScopeKey.value
  const productId = productSearch.value.trim()
  previewLoading.value = true
  previewError.value = ''
  executionPreview.value = null
  try {
    await refreshBindingGate()
    if (!bindingReady.value || scopeKey !== executionScopeKey.value) throw new Error('账号或广告主绑定已变化，请重新选择范围。')
    const advertisers = new Map<string, PreviewAdvertiser>()
    for (const binding of selectedBindings.value) {
      const candidates = await readExecutionCandidates(binding, productId)
      const conflicts = await candidateTargetConflicts(binding, candidates)
      const advertiser: PreviewAdvertiser = advertisers.get(binding.qc_id) ?? {
        binding, products: [], readyCount: 0, materialCount: 0, estimatedDailyBudget: 0
      }
      for (const candidate of candidates) {
        const product = previewProduct(candidate, conflicts.get(candidate.publishQueueId))
        advertiser.products.push({ ...product, binding })
        if (product.state === 'ready') advertiser.readyCount++
        if (product.state === 'material') advertiser.materialCount++
        if (product.state === 'ready' || product.state === 'material') {
          advertiser.estimatedDailyBudget += candidate.dailyBudgetYuan ?? 0
        }
      }
      advertisers.set(binding.qc_id, advertiser)
    }
    if (scopeKey === executionScopeKey.value && !settingsDialogOpen.value) {
      executionPreview.value = { scopeKey, advertisers: [...advertisers.values()] }
    }
  } catch (error) {
    previewError.value = error instanceof Error ? error.message : String(error)
  } finally {
    previewLoading.value = false
  }
}

async function requireTarget(binding: ExecutionBinding, queueId: number): Promise<void> {
  const reason = (await targetConflicts(binding, [queueId])).get(queueId)
  if (reason) throw new Error(reason)
}

const overviewTab = ref<'pending' | 'published'>('pending')
const overviewLoading = ref(false)
const overviewError = ref('')
const overviewPlans = ref<WorkflowPlanJob[]>([])
const overviewPublished = ref<WorkflowPlanJob[]>([])
const overviewRuns = ref<WorkflowRun[]>([])
const overviewAccountNames = ref<Record<number, string>>({})
const overviewStatuses: Record<string, string> = {
  ready: '待发布',
  submitting: '发布中',
  published: '待核验计划 ID',
  blocked: '发布前停止',
  needs_review: '待核查',
  waiting_selection: '等待选品批次完成',
  enqueued: '等待抖音回执',
  running: '素材处理中',
  disabled: '已关闭自动取素材',
  blocked_auth: '等待千川授权',
  blocked_binding: '等待账号绑定',
  awaiting_upload: '等待素材上传',
  needs_fill: '补充素材中',
  candidate_exhausted: '素材候选已耗尽',
  skipped_no_video: '暂无可下载视频',
  skipped_quota: '素材额度已用完',
  failed_query: '素材查询失败',
  failed_download: '素材下载失败',
  completed: '素材已备齐'
}

function hasVerifiedPlan(plan: WorkflowPlanJob): boolean {
  return plan.status === 'published' && Boolean(plan.remote_plan_id?.trim())
}

const overviewRows = computed(() => {
  const plans = overviewTab.value === 'published'
    ? overviewPublished.value.filter(hasVerifiedPlan)
    : overviewPlans.value.filter(plan => !hasVerifiedPlan(plan))
  const items = plans.map(plan => ({
    key: 'plan-' + plan.id,
    name: plan.product_name || plan.plan_name || plan.product_id,
    identity: [plan.product_id, overviewAccountNames.value[plan.account_id] || '账号 ' + plan.account_id,
      plan.advertiser_id && '广告主 ' + plan.advertiser_id].filter(Boolean).join(' · '),
    state: hasVerifiedPlan(plan) ? '已发布' : plan.schedule_state === 'scheduled'
      ? '已排期' : overviewStatuses[plan.status] || plan.status,
    detail: hasVerifiedPlan(plan) ? '计划 ID ' + plan.remote_plan_id : plan.reason || '',
    metrics: Number(plan.daily_budget_yuan) > 0
      ? '日预算 ' + plan.daily_budget_yuan + ' 元 · ROI ' + Number(plan.roi_target).toFixed(2) : ''
  }))
  if (overviewTab.value === 'published') return items

  const existingPlans = new Set<string>()
  for (const plan of overviewPlans.value) {
    const key = `${plan.publish_queue_id}:${plan.account_id}`
    existingPlans.add(key)
    existingPlans.add(`${key}:${plan.qianchuan_account_id}`)
  }
  for (const run of overviewRuns.value) {
    const key = `${run.publishQueueId}:${run.accountId}`
    if (existingPlans.has(run.qianchuanAccountId ? `${key}:${run.qianchuanAccountId}` : key)) continue
    items.push({
      key: 'run-' + run.publishQueueId,
      name: run.productName || run.productId,
      identity: [run.productId, overviewAccountNames.value[run.accountId] || '账号 ' + run.accountId,
        run.advertiserId && '广告主 ' + run.advertiserId].filter(Boolean).join(' · '),
      state: overviewStatuses[run.status] || run.status,
      detail: run.reason || '',
      metrics: '素材 ' + (run.assetIds?.length ?? 0) + ' 条 · 上传任务 ' + (run.uploadJobIds?.length ?? 0) + ' 条'
    })
  }
  return items
})

const overviewPage = useProductListPage(overviewRows)
const { items: visibleOverviewRows, bind: overviewPager, list: overviewList } = overviewPage
watch(overviewTab, () => overviewPage.setPage(1))

async function loadOverview(): Promise<void> {
  if (overviewLoading.value) return
  overviewLoading.value = true
  overviewError.value = ''
  try {
    const [plans, runs] = await Promise.all([
      window.api.qianchuan.planJobs({ allRows: true }),
      window.api.qianchuan.postPublishRuns(true)
    ])
    const loadedPlans = rows<WorkflowPlanJob>(checked(plans))
    const loadedRuns = rows<WorkflowRun>(checked(runs))
    overviewPlans.value = loadedPlans
    overviewPublished.value = loadedPlans.filter(hasVerifiedPlan)
    overviewRuns.value = loadedRuns
  } catch (error) {
    overviewError.value = error instanceof Error ? error.message : String(error)
  } finally {
    overviewLoading.value = false
  }
}

watch(workflowView, (view) => { if (view === 'execution') void loadOverview() })
watch(workflowBusy, (busy, wasBusy) => {
  if (!busy && wasBusy && workflowView.value === 'execution') void loadOverview()
})

async function refreshBindingGate(): Promise<void> {
  try {
    const result = checked(await window.api.qianchuan.uploadTargets())
    const bindings = rows<WorkflowBinding>(result)
    overviewAccountNames.value = Object.fromEntries(bindings.map(row => [row.account_id, row.account_name]))
    const active = bindings.filter((row) => row.account_status === 'active')
    const bound = active.filter((row) => Number(row.qianchuan_account_id) > 0)
    const grouped = new Map<number, ExecutionAccountOption>()
    for (const row of bound.filter((item) => item.target_ready === true)) {
      const advertiserId = String(row.qc_id ?? '').trim()
      if (!/^\d{8,20}$/.test(advertiserId) || !Number.isSafeInteger(Number(row.principal_account_id)) || Number(row.principal_account_id) < 1) continue
      const account = grouped.get(row.account_id) ?? { id: row.account_id, name: row.account_name, bindings: [] }
      if (!account.bindings.some((item) => item.qianchuan_account_id === row.qianchuan_account_id)) {
        account.bindings.push({ ...row, qianchuan_account_id: Number(row.qianchuan_account_id),
          principal_account_id: Number(row.principal_account_id), qc_id: advertiserId })
      }
      grouped.set(row.account_id, account)
    }
    executionOptions.value = [...grouped.values()]
    for (const id of Object.keys(chosenTargets.value)) {
      if (!grouped.has(Number(id))) delete chosenTargets.value[Number(id)]
    }
    bindingReady.value = executionOptions.value.length > 0
    bindingMessage.value = bindingReady.value
      ? `${executionOptions.value.length} 个抖音账号可选。开始前请确认本轮执行账号与广告主。`
      : bound.length
        ? `已关联千川广告主，但绑定未就绪：${bound.find((row) => row.target_error)?.target_error || '请在账号管理补齐主体千川账号并核对唯一性。'}`
        : active.length
          ? '启用中的抖音账号尚未绑定千川账户；请在账号管理绑定后刷新。'
          : '当前没有启用中的抖音账号；请在账号管理核对账号状态后刷新。'
  } catch (error) {
    executionOptions.value = []
    bindingReady.value = false
    bindingMessage.value = `无法确认千川 ID 绑定状态：${error instanceof Error ? error.message : String(error)}`
  }
}

const retryableDownloadStatuses = new Set([
  'disabled', 'blocked_auth', 'blocked_binding', 'skipped_no_video', 'skipped_quota',
  'failed_query', 'failed_download', 'needs_review', 'needs_fill', 'candidate_exhausted'
])

function canRetryBaiyingSearchNow(error: string | undefined): boolean {
  const message = error ?? ''
  return /\b11001\b/.test(message) &&
    !/平台明确提示频控|HTTP\s*429|请求频繁|访问频繁|操作频繁|验证码|扫码|安全验证|登录|未授权|无权限/.test(message)
}

async function runWorkflow(): Promise<void> {
  const preview = currentPreview.value
  if (workflowBusy.value || previewLoading.value || !canStartPreviewedRun.value || !preview) return
  const requestedAccounts = selectedBindings.value
  const previewQueueIds = new Set(preview.advertisers.flatMap(({ products }) => products.map(({ candidate }) => candidate.publishQueueId)))
  const productId = productSearch.value.trim()
  executionPreview.value = null
  workflowBusy.value = true
  workflowMessage.value = ''
  workflowProgress.value = '正在核对已发布商品、千川账户和计划配置…'
  const createdQueueIds = new Set<number>()
  const resumablePlanIds = new Set<number>()
  const blocked: string[] = []
  const blockedCandidates = new Map<string, string>()
  const scopeErrors = new Map<number, string>()
  const scheduledProducts = new Set<string>()
  const publishedPlanIds = new Set<string>()
  const blockProduct = (binding: ExecutionBinding, queueId: number, productName: string, reason: string): void => {
    const key = `${binding.qianchuan_account_id}:${queueId}`
    blockedCandidates.set(key, `${binding.account_name} / ${productName} · ${reason}`)
    setExecutionProduct(queueId, executionProducts.value[queueId]?.stage ?? 'prepare', 'blocked', reason)
  }
  const blockCandidate = (binding: ExecutionBinding, candidate: WorkflowCandidate, reason: string): void =>
    blockProduct(binding, candidate.publishQueueId, candidate.productName || candidate.productId, reason)
  try {
    await refreshBindingGate()
    if (!bindingReady.value) {
      workflowMessage.value = bindingMessage.value
      return
    }
    const bindings: ExecutionBinding[] = []
    for (const requested of requestedAccounts) {
      const option = executionOptions.value.find((account) => account.id === requested.account_id)
      const binding = option?.bindings.find((item) => item.qianchuan_account_id === requested.qianchuan_account_id &&
        item.qc_id === requested.qc_id && item.principal_account_id === requested.principal_account_id)
      if (!binding) throw new Error(`「${requested.account_name}」所选广告主的绑定已变化，请重新预览。`)
      bindings.push(binding)
    }
    if (!bindings.length) throw new Error('请勾选本轮执行账号。')

    activeQueueId.value = undefined
    executionProducts.value = {}
    executionTargets.value = bindings
    const videoSources = new Map<number, string>()
    const startupAccounts = new Set<number>()
    for (const binding of bindings) {
      const target = targetOf(binding)
      if (!videoSources.has(target.qianchuanAccountId)) {
        const config = checked(await window.api.qianchuan.planSettings(target.qianchuanAccountId))
        const settings = config.settings as Record<string, unknown> | undefined
        videoSources.set(target.qianchuanAccountId, String(settings?.video_source ?? 'uploaded'))
      }
      const candidates = (await readExecutionCandidates(binding, productId)).filter((item) => previewQueueIds.has(item.publishQueueId))
      const conflicts = await candidateTargetConflicts(binding, candidates)
      for (const candidate of candidates) {
        const queueId = candidate.publishQueueId
        executionProducts.value[queueId] = {
          queueId, accountId: target.accountId, productId: candidate.productId,
          name: candidate.productName || candidate.productId, stage: 'prepare', state: 'waiting',
          reason: '', materialCount: candidate.materialCount ?? 0
        }
        const reason = conflicts.get(queueId)
        if (reason) scopeErrors.set(queueId, reason)
        else if ((!candidate.scheduleState || candidate.scheduleState === 'cancelled') &&
          (!candidate.planReviewRequired || candidate.existingPlanStatus === 'published')) {
          startupAccounts.add(target.accountId)
        }
      }
    }
    if (!Object.keys(executionProducts.value).length) {
      workflowMessage.value = '本轮所选范围没有已确认抖音发布的商品。'
      return
    }
    const firstBinding = bindings.find((binding) => startupAccounts.has(binding.account_id))
    if (firstBinding && !(await openWorkflowWorkbench(firstBinding))) {
      workflowMessage.value = '本轮已停在千川账户核对前，商品任务已保留。'
      return
    }
    const needsUploadedVideos = bindings.some((binding) => videoSources.get(binding.qianchuan_account_id) !== 'my_video')
    const deadline = Date.now() + 10 * 60 * 1000
    const attemptedPlanIds = new Set<number>()
    const attemptedUploadIds = new Set<number>()
    const preparedAtDownloadCount = new Map<number, number>()
    const manualDownloads = new Map<number, { number: 1 | 2; checkpoint?: CartDownloadCheckpoint }>()
    const preparationErrors = new Map<number, string>()
    const pausedUploadProducts = new Set<string>()
    const materialWaits = new Map<number, string>()
    let pendingAtExit = 0
    while (Date.now() < deadline) {
      const readyCandidates: WorkflowCandidate[] = []
      let nextUpload: { binding: ExecutionBinding; candidate: WorkflowCandidate; jobs: WorkflowJob[] } | undefined
      let nextPreparation: {
        binding: ExecutionBinding; candidate: WorkflowCandidate; downloadCount: number; retryImmediately?: boolean
      } | undefined
      let pendingActivity = ''
      resumablePlanIds.clear()
      blockedCandidates.clear()
      let pending = 0
      const nowLocal = new Date().toLocaleString('sv-SE').replace(' ', 'T')
      const todayLocal = today()
      const currentRuns = new Map(needsUploadedVideos
        ? rows<WorkflowRun>(checked(await window.api.qianchuan.postPublishRuns()))
          .map((run) => [run.publishQueueId, run] as const)
        : [])
      for (const binding of bindings) {
        const qcId = Number(binding.qianchuan_account_id)
        const usesUploadedVideo = videoSources.get(qcId) !== 'my_video'
        const candidates = (await readExecutionCandidates(binding, productId)).filter((item) =>
          Boolean(executionProducts.value[item.publishQueueId]))
        const jobs = usesUploadedVideo
          ? rows<WorkflowJob>(checked(await window.api.qianchuan.uploadJobs(binding.account_id))) : []
        const currentCandidateIds = new Set(candidates.map((item) => item.publishQueueId))
        for (const item of Object.values(executionProducts.value)) {
          if (item.accountId === binding.account_id && !currentCandidateIds.has(item.queueId) &&
              !['published', 'existing', 'scheduled'].includes(item.state)) {
            blockProduct(binding, item.queueId, item.name, '商品已离开本轮可执行范围，请核对发布状态或账号绑定')
          }
        }
        for (const candidate of candidates) {
          const queueId = candidate.publishQueueId
          executionProducts.value[queueId].materialCount = candidate.materialCount ?? 0
          if (candidate.scheduleState && candidate.scheduleState !== 'cancelled') {
            scheduledProducts.add(`${candidate.qianchuanAccountId}:${candidate.productId}`)
            setExecutionProduct(queueId, 'confirm', 'scheduled', candidate.scheduledAt ?? '')
            continue
          }
          const scopeError = scopeErrors.get(queueId)
          if (scopeError) {
            blockCandidate(binding, candidate, scopeError)
            continue
          }
          const alreadyPublished = candidate.existingPlanStatus === 'published'
          if (alreadyPublished) {
            setExecutionProduct(queueId, 'publish', 'existing', `本地计划 #${candidate.existingPlanId ?? '—'}`)
          }
          if (!alreadyPublished && attemptedPlanIds.has(Number(candidate.existingPlanId))) continue
          if (!alreadyPublished && candidate.planReviewRequired) {
            blockCandidate(binding, candidate, candidate.reason || '同一广告主有计划提交结果待核查')
            continue
          }
          if (!alreadyPublished && candidate.existingPlanRunnable && Number(candidate.existingPlanId) > 0) {
            resumablePlanIds.add(Number(candidate.existingPlanId))
            setExecutionProduct(queueId, 'confirm', 'ready', '待确认预算与保本 ROI')
            continue
          }
          if (!alreadyPublished && candidate.canCreate) {
            readyCandidates.push(candidate)
            setExecutionProduct(queueId, 'confirm', 'waiting', '具备创建待发布计划的条件')
            continue
          }
          const productJobs = jobs.filter((job) => job.productId === candidate.productId && Number(job.qianchuanAccountId) === qcId)
          const productKey = `${candidate.qianchuanAccountId}:${candidate.productId}`
          const dueJobs = productJobs.filter((job) => !pausedUploadProducts.has(productKey) &&
            job.status === 'queued' && !attemptedUploadIds.has(job.id) &&
            (!job.scheduledDate || job.scheduledDate <= todayLocal) &&
            (!job.nextRetryAt || job.nextRetryAt <= nowLocal)).slice(0, 10)
          if (dueJobs.length) {
            nextUpload ??= { binding, candidate, jobs: dueJobs }
            setExecutionProduct(queueId, 'upload', 'waiting', `${dueJobs.length} 条视频待上传`)
            continue
          }
          const productLabel = candidate.productName || candidate.productId
          if (productJobs.some((job) => job.status === 'uploading')) {
            pending += 1
            pendingActivity ||= `${productLabel}正在上传或回读素材`
            setExecutionProduct(queueId, 'upload', 'running', '正在上传或回读远端素材')
            continue
          }
          const laterUpload = productJobs.find((job) => job.status === 'queued')
          if (laterUpload) {
            const retryAt = laterUpload.nextRetryAt || laterUpload.scheduledDate
            const reason = retryAt && retryAt > nowLocal.slice(0, retryAt.length)
              ? `素材上传排期 ${retryAt.replace('T', ' ')}`
              : '素材已保留在上传队列，等待共享千川窗口或下次执行'
            setExecutionProduct(queueId, 'upload', 'waiting', reason)
            blockedCandidates.set(`${qcId}:${queueId}`, `${productLabel} · ${reason}`)
            continue
          }
          if (alreadyPublished) continue
          if (!usesUploadedVideo || !waitsForUploadMaterial(candidate)) {
            if (candidate.reason) blockCandidate(binding, candidate, candidate.reason)
            continue
          }

          const run = currentRuns.get(queueId)
          if (run?.qianchuanAccountId && (run.qianchuanAccountId !== qcId || run.advertiserId !== binding.qc_id)) {
            blockCandidate(binding, candidate, `原素材任务属于广告主 ${run.advertiserId}，请按原目标继续`)
            continue
          }
          const cart = run?.cartDownload
          const downloadCount = cart?.uniqueCount ?? 0
          const priorCount = preparedAtDownloadCount.get(queueId)
          const error = preparationErrors.get(queueId)
          if (error) {
            blockCandidate(binding, candidate, error)
            continue
          }
          const canStart = priorCount === undefined &&
            (!run || run.status === 'enqueued' || run.status === 'awaiting_upload' || retryableDownloadStatuses.has(run.status))
          const newFiles = priorCount !== undefined && downloadCount > priorCount &&
            Boolean(run && ['needs_fill', 'awaiting_upload', 'candidate_exhausted'].includes(run.status))
          const backoff = cart?.nextRetryAt && cart.nextRetryAt > nowLocal ? cart.nextRetryAt : ''
          const downloadInProgress = cart?.status === 'running' || (cart?.status === 'queued' && !backoff)
          const manual = manualDownloads.get(queueId)
          const checkpoint = manual?.checkpoint
          const manualInProgress = checkpoint && (downloadInProgress || !cart ||
            (cart.status === checkpoint.status && String(cart.nextRetryAt ?? '') === checkpoint.nextRetryAt &&
              downloadCount === checkpoint.uniqueCount))
          const retryableSearch = cart?.status === 'failed' && canRetryBaiyingSearchNow(cart.error)
          const retryImmediately = manual?.number === 1 && !manualInProgress && retryableSearch && !newFiles
          if (run?.status === 'running' || manualInProgress) {
            pending += 1
            const message = manual && manualInProgress
              ? `百应素材下载第 ${manual.number}/2 次，正在等待本次结果`
              : '正在核对本地素材和上传目标'
            pendingActivity ||= `${productLabel} · ${message}`
            setExecutionProduct(queueId, 'prepare', 'running', message)
          } else if (retryImmediately || newFiles || (canStart && (!backoff || downloadCount > 0 || retryableSearch))) {
            nextPreparation ??= { binding, candidate, downloadCount, retryImmediately }
            setExecutionProduct(queueId, 'prepare', 'waiting', retryImmediately ? '准备立即重试百应下载' : '等待准备同商品素材')
          } else if (downloadInProgress) {
            pending += 1
            pendingActivity ||= `${productLabel}正在下载或等候百应下载`
            setExecutionProduct(queueId, 'prepare', 'running', '正在下载或等候百应下载')
          } else {
            const reason = manual?.number === 2 && checkpoint && cart?.status === 'failed'
              ? `本轮两次下载仍失败 · ${cart.error || run?.reason || '没有取得可用素材'}`
              : backoff
                ? `百应下载等待退避至 ${backoff.replace('T', ' ')}${cart?.error ? `（${cart.error}）` : ''}`
                : cart?.error || run?.reason || candidate.reason || '当前没有可用素材'
            blockCandidate(binding, candidate, reason)
          }
        }
      }

      for (const candidate of readyCandidates) {
        if (createdQueueIds.has(candidate.publishQueueId)) continue
        try {
          setExecutionProduct(candidate.publishQueueId, 'confirm', 'running', '正在生成本机待发布计划')
          workflowProgress.value = `正在为 ${candidate.productName || candidate.productId} 创建本机待发布计划…`
          const result = checked(await window.api.qianchuan.createManualPlan({
            publishQueueId: candidate.publishQueueId,
            qianchuanAccountId: candidate.qianchuanAccountId
          }))
          const id = Number((result.job as Record<string, unknown> | undefined)?.id)
          if (!Number.isSafeInteger(id) || id <= 0) throw new Error('未回读到本机待发布计划')
          createdQueueIds.add(candidate.publishQueueId)
          resumablePlanIds.add(id)
          setExecutionProduct(candidate.publishQueueId, 'confirm', 'ready', '待确认预算与保本 ROI')
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          if (!/已有计划任务/.test(message)) {
            createdQueueIds.add(candidate.publishQueueId)
            setExecutionProduct(candidate.publishQueueId, 'confirm', 'blocked', message)
            blocked.push(`${candidate.productName || candidate.productId} · ${message}`)
          }
        }
      }

      pendingAtExit = pending
      const plans: WorkflowPlanJob[] = []
      if (resumablePlanIds.size) {
        for (let offset = 0; ; offset += 200) {
          const planResult = checked(await window.api.qianchuan.planJobs({ status: 'ready', offset, limit: 200 }))
          const page = rows<WorkflowPlanJob>(planResult)
          plans.push(...page.filter((job) =>
            (!job.schedule_state || job.schedule_state === 'cancelled') && resumablePlanIds.has(job.id) &&
            executionProducts.value[job.publish_queue_id]?.productId === job.product_id &&
            bindings.some((binding) => binding.account_id === job.account_id &&
              binding.qianchuan_account_id === job.qianchuan_account_id && binding.qc_id === job.advertiser_id)))
          if (page.length < 200) break
        }
      }
      plans.sort((left, right) =>
        bindings.findIndex((binding) => binding.account_id === left.account_id && Number(binding.qianchuan_account_id) === left.qianchuan_account_id) -
        bindings.findIndex((binding) => binding.account_id === right.account_id && Number(binding.qianchuan_account_id) === right.qianchuan_account_id) || left.id - right.id)
      if (plans.length) {
        const summary = plans.map((job) => {
          const binding = bindings.find((row) => row.account_id === job.account_id && row.qianchuan_account_id === job.qianchuan_account_id)
          return `${binding?.account_name} / 广告主 ${job.advertiser_id} · ${job.product_name || job.product_id} · 日预算 ${job.daily_budget_yuan} 元 · 保本 ROI ${Number(job.roi_target).toFixed(2)}`
        }).join('\n')
        workflowProgress.value = '正在确认千川计划预算和 ROI…'
        if (!window.confirm(`以下商品已具备计划发布条件：\n\n${summary}\n\n确认预算和 ROI 后现在发布？`)) {
          workflowProgress.value = ''
          workflowMessage.value = `已保留 ${plans.length} 个待发布计划，已暂停在预算确认前。`
          return
        }
        for (const plan of plans) {
          attemptedPlanIds.add(plan.id)
          const binding = bindings.find((item) => item.account_id === plan.account_id &&
            item.qianchuan_account_id === plan.qianchuan_account_id && item.qc_id === plan.advertiser_id)
          if (!binding) continue
          try {
            await requireTarget(binding, plan.publish_queue_id)
          } catch (error) {
            const reason = error instanceof Error ? error.message : String(error)
            scopeErrors.set(plan.publish_queue_id, reason)
            setExecutionProduct(plan.publish_queue_id, 'publish', 'blocked', reason)
            continue
          }
          setExecutionProduct(plan.publish_queue_id, 'publish', 'running', '正在提交并回读千川计划')
          workflowProgress.value = `正在为 ${binding.account_name} 发布 ${plan.product_name || plan.product_id}…`
          const result = await window.api.qianchuan.runPlan(plan.id, plan.daily_budget_yuan)
          const outcome = result.job as Record<string, unknown> | undefined
          const remotePlanId = String(outcome?.remote_plan_id ?? '')
          if (result.ok === false || outcome?.status !== 'published' || !/^\d{8,20}$/.test(remotePlanId)) {
            const reason = `${plan.product_name || plan.product_id}：${String(result.error ?? outcome?.reason ?? '尚未回读到唯一千川计划 ID')}`
            if (outcome?.status === 'ready' && /^千川页面尚未允许提交，等待新增可用素材/.test(String(outcome.reason ?? ''))) {
              attemptedPlanIds.delete(plan.id)
              materialWaits.set(plan.id, reason)
              setExecutionProduct(plan.publish_queue_id, 'prepare', 'waiting', String(outcome.reason))
            } else {
              setExecutionProduct(plan.publish_queue_id, 'publish', 'blocked', reason)
              blocked.push(reason)
            }
          } else if (publishedPlanIds.has(remotePlanId)) {
            const reason = `计划 ID ${remotePlanId} 已出现在本轮其他商品，请核对平台回执`
            scopeErrors.set(plan.publish_queue_id, reason)
            setExecutionProduct(plan.publish_queue_id, 'publish', 'blocked', reason)
          } else {
            materialWaits.delete(plan.id)
            publishedPlanIds.add(remotePlanId)
            setExecutionProduct(plan.publish_queue_id, 'publish', 'published', '', remotePlanId)
          }
        }
        continue
      }

      if (nextUpload) {
        const { binding, candidate, jobs } = nextUpload
        const jobIds = jobs.map((job) => job.id)
        jobIds.forEach((id) => attemptedUploadIds.add(id))
        try {
          await requireTarget(binding, candidate.publishQueueId)
        } catch (error) {
          const reason = error instanceof Error ? error.message : String(error)
          scopeErrors.set(candidate.publishQueueId, reason)
          setExecutionProduct(candidate.publishQueueId, 'upload', 'blocked', reason)
          continue
        }
        const uploadLabel = `本批 ${jobs.length} 条视频`
        setExecutionProduct(candidate.publishQueueId, 'upload', 'running', uploadLabel)
        workflowProgress.value = `正在计划页为 ${binding.account_name} 上传 ${jobs.length} 条视频…`
        const result = await (jobIds.length > 1
          ? window.api.qianchuan.runUploadBatch(jobIds)
          : window.api.qianchuan.runUpload(jobIds[0]))
        const uploadStatus = String(result.status ?? '')
        const uploadError = String(result.error ?? '上传器未返回成功状态')
        if (result.manualActionRequired === true || (result.ok === false &&
          !['retry_wait', 'needs_review', 'deferred', 'queued', 'rejected_quality'].includes(uploadStatus))) {
          throw new Error(`${binding.account_name} / ${candidate.productName || candidate.productId} · ${uploadError}`)
        }
        const items = Array.isArray(result.items) ? result.items as Array<Record<string, unknown>> : [result]
        const confirmed = items.filter((item) => item.status === 'succeeded' && /^\d{8,20}$/.test(String(item.remoteMaterialId ?? '')))
        const reviewCount = items.filter((item) => item.status === 'needs_review').length
        if (confirmed.length) {
          executionProducts.value[candidate.publishQueueId].lastMaterialId = String(confirmed[confirmed.length - 1].remoteMaterialId ?? '')
        }
        if (reviewCount || uploadStatus === 'rejected_quality') {
          const reason = reviewCount
            ? `本批 ${confirmed.length} 条已回读、${reviewCount} 条待核查`
            : uploadError
          setExecutionProduct(candidate.publishQueueId, 'upload', 'blocked', reason)
          blocked.push(`${candidate.productName || candidate.productId} · ${reason}`)
        }
        if (['deferred', 'queued'].includes(uploadStatus)) {
          pausedUploadProducts.add(`${candidate.qianchuanAccountId}:${candidate.productId}`)
        }
        // 批次结束后重新查看计划资格，让已就绪的计划先于余量执行。
        continue
      }

      if (nextPreparation) {
        const { binding, candidate, downloadCount, retryImmediately } = nextPreparation
        const queueId = candidate.publishQueueId
        const previous = manualDownloads.get(queueId)
        if (retryImmediately && previous) manualDownloads.set(queueId, { number: 2 })
        preparedAtDownloadCount.set(queueId, downloadCount)
        setExecutionProduct(queueId, 'prepare', 'running', retryImmediately ? '百应素材下载第 2/2 次' : '正在准备同账号、同商品素材')
        workflowProgress.value = `正在为 ${binding.account_name} 准备素材 · ${candidate.productName || candidate.productId}`
        try {
          const result = checked(await window.api.qianchuan.retryPostPublishRun(queueId, targetOf(binding)))
          const checkpoint = result.manualDownloadCheckpoint as CartDownloadCheckpoint | undefined
          if (checkpoint && (retryImmediately || !previous)) {
            manualDownloads.set(queueId, { number: retryImmediately ? 2 : 1, checkpoint })
          }
        } catch (error) {
          preparationErrors.set(queueId, error instanceof Error ? error.message : String(error))
        }
        // 先回读上传和计划资格，再启动下一个商品的素材编排。
        continue
      }

      if (pending === 0) break
      workflowProgress.value = `${pendingActivity} · ${pending} 个商品处理中`
      await sleep(5000)
    }

    workflowProgress.value = ''
    blocked.push(...blockedCandidates.values(), ...materialWaits.values())
    if (pendingAtExit) blocked.push(`另有 ${pendingAtExit} 个商品仍在准备素材`)
    const publishedCount = publishedPlanIds.size
    if (attemptedPlanIds.size || publishedCount) {
      workflowMessage.value = blocked.length
        ? `已发布 ${publishedCount} 个计划；${blocked.slice(0, 3).join('；')}`
        : `已回读 ${publishedCount} 个千川计划 ID，计划发布完成。`
    } else {
      workflowMessage.value = blocked.length
        ? blocked.slice(0, 3).join('；')
        : scheduledProducts.size
          ? `${scheduledProducts.size} 个商品已有定时或保留草稿；请在计划列表查看时间和状态。`
          : '当前没有可提交的计划，请查看素材状态。'
    }
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error)
    const current = activeProduct.value
    if (current?.state === 'running') setExecutionProduct(current.queueId, current.stage, 'blocked', reason)
    workflowMessage.value = reason
  } finally {
    workflowProgress.value = ''
    workflowBusy.value = false
  }
}
useAppRefresh(async () => {
  await Promise.all([
    refreshBindingGate(),
    workflowView.value === 'execution' ? loadOverview() : Promise.resolve()
  ])
})
onMounted(() => { void refreshBindingGate() })
onBeforeUnmount(() => {
  workflowViewClosed = true
  finishWorkflowLoginWait(false)
})
</script>

<template>
  <section class="qianchuan-workflow">
    <header class="workflow-heading">
      <div>
        <h1>千川投放</h1>
      </div>
      <div class="workflow-actions">
        <button class="btn" type="button" data-workspace-section-trigger="qc-publish-settings" data-workspace-section-stage="0" @click="openSettingsDialog">发布设置</button>
        <button class="btn" type="button" @click="emit('navigate', '千川日志')">发布日志</button>
        <button class="btn" type="button" @click="emit('open-qianchuan-accounts')">账号与登录</button>
      </div>
    </header>

    <div class="workflow-actions workflow-views" role="group" aria-label="千川工作区">
      <button class="btn" type="button" :aria-pressed="workflowView === 'plans'"
        data-workspace-section-trigger="qc-plan-list" data-workspace-section-stage="0"
        @click="workflowView = 'plans'">计划列表</button>
      <button class="btn" type="button" :aria-pressed="workflowView === 'candidates'"
        data-workspace-section-trigger="qc-new-plan" data-workspace-section-stage="0"
        @click="workflowView = 'candidates'">待建计划商品</button>
      <button class="btn" type="button" :aria-pressed="workflowView === 'execution'"
        data-workspace-section-trigger="qc-scope" data-workspace-section-stage="0"
        @click="workflowView = 'execution'">本轮执行{{ waitingForWorkflowLogin ? '（等待登录）' : workflowBusy ? '（进行中）' : '' }}</button>
      <button class="btn" type="button" data-workspace-section-trigger="qc-upload-records qc-manual-assets" data-workspace-section-stage="0"
        @click="openMaterialsDialog">素材与上传</button>
    </div>

    <div v-show="workflowView === 'execution'" class="qc-execution-workspace">
      <div v-if="!bindingReady" class="binding-gate">
        <strong>账号与广告主绑定</strong>
        <span>{{ bindingMessage }}</span>
        <button class="btn" type="button" @click="emit('open-qianchuan-accounts')">去绑定千川 ID</button>
      </div>

      <section v-if="bindingReady" class="execution-panel" aria-label="千川本轮执行范围" data-workspace-section="qc-scope">
        <header class="execution-head">
          <details class="execution-scope-menu">
            <summary>账号与广告主（已选 {{ chosenAccounts.length }}）</summary>
            <div class="execution-options">
              <div v-for="account in executionOptions" :key="account.id" class="execution-option">
                <label class="execution-account">
                  <input
                    type="checkbox" :checked="account.id in chosenTargets" :disabled="workflowBusy || previewLoading"
                    @change="toggleExecutionAccount(account, ($event.target as HTMLInputElement).checked)"
                  />
                  <strong>{{ account.name }}</strong>
                </label>
                <label class="execution-advertiser">
                  <span>千川广告主</span>
                  <select v-model.number="chosenTargets[account.id]" :disabled="workflowBusy || previewLoading || !(account.id in chosenTargets)">
                    <option :value="account.id in chosenTargets ? 0 : undefined" disabled>请选择广告主</option>
                    <option v-for="binding in account.bindings" :key="binding.qianchuan_account_id" :value="binding.qianchuan_account_id">
                      {{ binding.qc_name || '千川账户' }} · {{ binding.qc_id }}
                    </option>
                  </select>
                </label>
              </div>
            </div>
          </details>
          <span v-if="readyToStart && selectedBindings.length === 1" class="execution-scope-label">
            {{ selectedBindings[0].account_name }} · {{ selectedBindings[0].qc_id }}
          </span>
          <div class="workflow-actions">
            <label class="product-search">限定商品 ID
              <input v-model="productSearch" :disabled="workflowBusy || previewLoading" inputmode="numeric" maxlength="20" placeholder="留空处理所选账号的商品" @input="productSearch = productSearch.replace(/\D/g, '').slice(0, 20)" />
            </label>
            <button class="btn" :class="{ primary: !currentPreview }" type="button" :disabled="workflowBusy || previewLoading || !readyToStart" @click="loadExecutionPreview">
              {{ previewLoading ? '正在读取预览…' : currentPreview ? '刷新预览' : '预览本轮' }}
            </button>
            <button v-if="currentPreview || workflowBusy" class="btn primary" type="button" :disabled="workflowBusy || previewLoading || !canStartPreviewedRun" @click="runWorkflow">
              {{ workflowBusy ? '本轮执行中…' : '开始执行本轮' }}
            </button>
          </div>
        </header>
        <p v-if="previewError" class="preview-error" role="alert">{{ previewError }}</p>
      </section>

      <div v-if="workflowProgress || workflowMessage" class="workflow-feedback" aria-live="polite">
        <strong v-if="workflowProgress">{{ workflowProgress }}</strong>
        <span v-if="workflowMessage">{{ workflowMessage }}</span>
        <div v-if="waitingForWorkflowLogin" class="workflow-actions">
          <button class="btn primary" type="button" @click="finishWorkflowLoginWait(true)">登录后继续</button>
          <button class="btn" type="button" @click="finishWorkflowLoginWait(false)">结束本轮</button>
        </div>
      </div>

      <div class="qc-execution-list" role="region" aria-label="本轮商品列表" tabindex="0">
        <p v-if="!currentPreview && !executionGroups.length && bindingReady" class="execution-empty">选择账号与广告主后，点击「预览本轮」查看商品。</p>
        <section v-if="currentPreview" class="execution-panel" aria-labelledby="qc-preview-title">
          <header class="execution-head">
            <div>
              <h2 id="qc-preview-title">本轮执行预览</h2>
              <small>预计金额为当前可建和待素材商品的计划日预算合计。实际提交前会再次列出计划、预算和 ROI 供确认。</small>
            </div>
          </header>
          <div ref="previewList" class="product-list-scroll" role="region" aria-label="本轮预览商品列表" tabindex="0">
          <details v-for="advertiser in currentPreview.advertisers.filter(group => !group.products.length || group.products.some(item => previewItems.has(item)))" :key="advertiser.binding.qc_id" class="execution-group" :open="currentPreview.advertisers.length === 1">
            <summary>
              <strong>{{ advertiser.binding.qc_name || '千川广告主' }} · {{ advertiser.binding.qc_id }}</strong>
              <span>{{ advertiser.products.length }} 件商品 · {{ advertiser.readyCount }} 件已具备本地条件 · {{ advertiser.materialCount }} 件待素材</span>
              <span>预计 {{ advertiser.readyCount + advertiser.materialCount }} 条计划 · 日预算合计 {{ advertiser.estimatedDailyBudget.toLocaleString('zh-CN') }} 元</span>
            </summary>
            <p v-if="!advertiser.products.length" class="execution-empty">所选范围内没有已确认抖音发布的商品。</p>
            <div v-for="item in advertiser.products.filter(product => previewItems.has(product))" :key="item.candidate.publishQueueId" class="execution-product product-list-lazy-row">
              <div>
                <strong>{{ item.candidate.productName || item.candidate.productId }}</strong>
                <small>商品 ID {{ item.candidate.productId }} · {{ item.binding.account_name }} · 千川主体 {{ item.binding.principal_name || '#' + item.binding.principal_account_id }}</small>
              </div>
              <div>
                <span class="execution-status" :class="item.state">{{ previewStates[item.state] }}</span>
                <small v-if="item.state === 'ready' || item.state === 'material'">
                  计划日预算 {{ item.candidate.dailyBudgetYuan }} 元 · 保本 ROI {{ Number(item.candidate.roiTarget).toFixed(2) }}
                </small>
                <small v-if="item.reason">{{ item.reason }}</small>
              </div>
            </div>
          </details>
          </div>
          <ProductListPageSize label="本轮执行预览" v-bind="previewPager" @update:size="previewPage.setSize" @update:page="previewPage.setPage" />
        </section>

        <section v-if="executionGroups.length" class="execution-panel" aria-label="千川本轮执行进度">
          <header class="execution-head">
            <div>
              <h2>本轮执行进度</h2>
              <small v-if="activeProduct && workflowBusy">{{ activeProduct.name }} · {{ executionStages[activeProduct.stage] }}</small>
            </div>
            <strong>已回读 {{ executionGroups.reduce((sum, group) => sum + group.published, 0) }} 个计划 ID</strong>
          </header>
          <ol class="execution-stages" aria-label="执行阶段">
            <li v-for="(name, stage) in executionStages" :key="stage" :class="{ current: workflowBusy && activeProduct?.stage === stage }">
              {{ name }}
            </li>
          </ol>
          <div ref="executionList" class="product-list-scroll" role="region" aria-label="本轮执行商品列表" tabindex="0">
          <details v-for="group in executionGroups.filter(group => !group.products.length || group.products.some(item => executionItems.has(item)))" :key="group.binding.account_id" class="execution-group">
            <summary>
              <strong>{{ group.binding.account_name }}</strong>
              <span>{{ group.binding.qc_name || '千川账户' }} · {{ group.binding.qc_id }}</span>
              <span>{{ group.products.length }} 件商品 · 本轮发布 {{ group.published }} · 有阻断 {{ group.blocked }}</span>
            </summary>
            <p v-if="!group.products.length" class="execution-empty">本轮范围内没有可处理商品。</p>
            <div v-for="item in group.products.filter(product => executionItems.has(product))" :key="item.queueId" class="execution-product product-list-lazy-row">
              <div>
                <strong>{{ item.name }}</strong>
                <small>商品 ID {{ item.productId }} · 发布队列 #{{ item.queueId }}</small>
                <small v-if="item.materialCount || item.lastMaterialId">
                  可用素材 {{ item.materialCount }} 条<template v-if="item.lastMaterialId"> · 本轮素材 ID {{ item.lastMaterialId }}</template>
                </small>
              </div>
              <div>
                <span class="execution-status" :class="item.state">{{ executionStages[item.stage] }} · {{ executionStates[item.state] }}</span>
                <small v-if="item.remotePlanId">千川计划 ID {{ item.remotePlanId }}</small>
                <small v-else-if="item.reason">{{ item.reason }}</small>
              </div>
            </div>
          </details>
          </div>
          <ProductListPageSize label="本轮执行进度" v-bind="executionPager" @update:size="executionPage.setSize" @update:page="executionPage.setPage" />
        </section>

        <section class="execution-panel qc-overview" aria-labelledby="qc-overview-title">
          <header class="execution-head qc-overview-head">
            <h2 id="qc-overview-title">本机商品与计划</h2>
            <div class="workflow-actions" role="group" aria-label="商品与计划状态">
              <button class="btn" type="button" :aria-pressed="overviewTab === 'pending'" @click="overviewTab = 'pending'">待投放商品</button>
              <button class="btn" type="button" :aria-pressed="overviewTab === 'published'" @click="overviewTab = 'published'">已发布计划</button>
              <button class="btn" type="button" :disabled="overviewLoading" @click="loadOverview">{{ overviewLoading ? '读取中…' : '刷新列表' }}</button>
            </div>
          </header>
          <p v-if="overviewError" class="preview-error" role="alert">读取本机商品与计划失败：{{ overviewError }}</p>
          <p v-else-if="!overviewRows.length" class="execution-empty" role="status">
            {{ overviewLoading ? '正在读取本机记录…' : overviewTab === 'pending' ? '暂无本机待投放记录。' : '暂无已回读计划 ID 的记录。' }}
          </p>
          <ul v-if="overviewRows.length" ref="overviewList" class="qc-overview-rows product-list-scroll" tabindex="0" :aria-label="overviewTab === 'pending' ? '待投放商品列表' : '已发布计划列表'">
            <li v-for="row in visibleOverviewRows" :key="row.key" class="execution-product qc-overview-row product-list-lazy-row">
              <div>
                <strong :title="row.name">{{ row.name }}</strong>
                <small>{{ row.identity }}</small>
              </div>
              <div>
                <div class="qc-overview-state">
                  <span class="execution-status" :class="{ published: overviewTab === 'published' }">{{ row.state }}</span>
                  <span v-if="row.metrics" class="qc-overview-metrics">{{ row.metrics }}</span>
                </div>
                <small v-if="row.detail">{{ row.detail }}</small>
              </div>
            </li>
          </ul>
          <ProductListPageSize :label="overviewTab === 'pending' ? '待投放商品' : '已发布计划'" v-bind="overviewPager" @update:size="overviewPage.setSize" @update:page="overviewPage.setPage" />
        </section>
      </div>
    </div>

    <Teleport to="body">
      <div v-show="settingsDialogOpen" class="qc-settings-backdrop" @click.self="closeSettingsDialog" />
      <section
        v-show="settingsDialogOpen"
        class="qc-settings-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="qc-settings-title"
        tabindex="-1"
        @keydown.esc.window.stop="closeSettingsDialog"
      >
        <header class="qc-settings-dialog-head">
          <div><h2 id="qc-settings-title">千川发布设置</h2><p>计划、上传与额度配置集中管理；实际素材准备和计划发布仍按原流程执行。</p></div>
          <button class="qc-settings-close" type="button" aria-label="关闭发布设置" @click="closeSettingsDialog">×</button>
        </header>
        <nav class="qc-settings-tabs" aria-label="千川发布设置分组">
          <button type="button" :class="{ active: settingsTab === 'plan' }" :aria-pressed="settingsTab === 'plan'" @click="settingsTab = 'plan'">计划设置</button>
          <button type="button" :class="{ active: settingsTab === 'upload' }" :aria-pressed="settingsTab === 'upload'" @click="settingsTab = 'upload'">上传设置</button>
          <button type="button" :class="{ active: settingsTab === 'limits' }" :aria-pressed="settingsTab === 'limits'" @click="settingsTab = 'limits'">额度与间隔</button>
        </nav>
        <div id="qianchuan-settings-content" class="qc-settings-content" data-workspace-section="qc-publish-settings">
          <p v-if="settingsTab === 'plan' && !bindingReady" class="qc-settings-empty">请先在账号管理绑定千川 ID，再设置计划。</p>
        </div>
      </section>
    </Teleport>

    <QianchuanPlansView v-show="workflowView !== 'execution'" :show-candidates="workflowView === 'candidates'"
      :settings-dialog-open="settingsDialogOpen" :settings-tab="settingsTab"
      @open-qianchuan-accounts="emit('open-qianchuan-accounts')" />

    <Teleport to="body">
      <div v-show="materialsDialogOpen" class="qc-detail-backdrop" @click.self="materialsDialogOpen = false" />
      <section v-show="materialsDialogOpen" class="qc-detail-dialog" role="dialog" aria-modal="true"
        aria-labelledby="qc-material-detail-title" tabindex="-1" @keydown.esc.window.stop="materialsDialogOpen = false">
        <header class="qc-detail-dialog-head">
          <h2 id="qc-material-detail-title">素材获取与上传</h2>
          <div class="qc-detail-dialog-actions">
            <button class="btn" type="button" @click="openSettingsDialog">发布设置</button>
            <button class="qc-settings-close" type="button" aria-label="关闭素材工作区" @click="materialsDialogOpen = false">×</button>
          </div>
        </header>
        <div class="qc-detail-dialog-content">
          <QianchuanOverviewView :settings-dialog-open="settingsDialogOpen" :settings-tab="settingsTab" @navigate="emit('navigate', $event)" @open-qianchuan-accounts="emit('open-qianchuan-accounts')" />
        </div>
      </section>
    </Teleport>
  </section>
</template>

<style scoped>
.qianchuan-workflow { display:flex; flex:1 1 auto; flex-direction:column; gap:10px; width:100%; height:100%; min-width:0; min-height:0; overflow:hidden; padding:2px 2px 14px; color:var(--text); }
.workflow-heading { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
.workflow-heading h1 { margin:0; font-size:21px; }
.workflow-heading, .workflow-views { flex:0 0 auto; }
.workflow-views .btn[aria-pressed="true"] { color:var(--brand); border-color:var(--brand); background:var(--brand-soft); }
.qc-execution-workspace { display:flex; flex:1 1 auto; flex-direction:column; min-height:0; min-width:0; gap:7px; }
.qc-execution-workspace > :not(.qc-execution-list) { flex-shrink:0; }
.qc-execution-list { display:flex; flex:1 1 auto; flex-direction:column; min-height:0; gap:8px; overflow:auto; overscroll-behavior:contain; scrollbar-gutter:stable; }
.qc-execution-list > * { flex-shrink:0; }
.execution-scope-menu { position:relative; z-index:5; }
.execution-scope-menu summary { cursor:pointer; padding:6px 9px; border:1px solid var(--border); border-radius:var(--radius-control); font-size:12px; }
.execution-scope-menu .execution-options { position:absolute; top:calc(100% + 4px); left:0; width:min(420px, 68vw); max-height:45vh; overflow:auto; padding:8px; border:1px solid var(--border); border-radius:var(--radius); background:var(--bg-panel); box-shadow:var(--shadow-float); }
.execution-scope-label { margin-right:auto; color:var(--text-muted); font-size:12px; }
.workflow-actions { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.product-search { display:flex; align-items:center; gap:6px; color:var(--text-muted); font-size:12px; }
.product-search input { width:170px; min-height:30px; border:1px solid var(--border); border-radius:5px; padding:4px 8px; color:var(--text); background:#fff; }
.workflow-feedback { display:flex; flex-direction:column; gap:4px; flex:0 0 auto; padding:9px 11px; border:1px solid #c9dcff; border-radius:7px; background:#f3f7ff; color:#285bad; font-size:12px; line-height:1.45; }
.binding-gate { display:flex; align-items:center; flex-wrap:wrap; gap:8px; padding:9px 11px; border:1px solid #f0c5c0; border-radius:7px; background:#fff4f2; color:#a23d35; font-size:12px; line-height:1.45; }
.binding-gate span { color:inherit; opacity:.9; }
.execution-panel { display:grid; gap:10px; min-width:0; padding:12px 14px; border:1px solid var(--border); border-radius:var(--radius); background:#fff; }
.execution-head { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px 14px; }
.execution-head h2 { margin:0; font-size:15px; }
.execution-head small, .execution-product small { display:block; margin-top:3px; color:var(--text-muted); font-size:11px; line-height:1.45; }
.execution-options { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr)); gap:6px 10px; }
.execution-option { display:flex; align-items:center; flex-wrap:wrap; justify-content:space-between; gap:5px 10px; min-width:0; border:1px solid var(--border); border-radius:var(--radius-control); padding:6px 9px; }
.execution-account, .execution-advertiser { display:flex; align-items:center; gap:6px; min-width:0; font-size:12px; }
.execution-account input { accent-color:var(--brand); }
.execution-advertiser span { white-space:nowrap; color:var(--text-muted); }
.execution-advertiser select { min-width:0; max-width:100%; background:#fff; color:var(--text); border:1px solid var(--border); border-radius:var(--radius-control); padding:4px 6px; }
.execution-advertiser select:disabled { color:var(--text-muted); }
.execution-stages { list-style:none; display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:6px; margin:0; padding:0; }
.execution-stages li { padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-control); font-size:12px; color:var(--text-muted); }
.execution-stages .current { background:var(--brand-soft); color:var(--brand); font-weight:600; }
.execution-group { border:1px solid var(--border); border-radius:var(--radius-control); }
.execution-group summary { padding:7px 10px; cursor:pointer; overflow-wrap:anywhere; }
.execution-group summary > span { margin-inline-start:9px; font-size:12px; color:var(--text-muted); }
.execution-product { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:9px; padding:7px 10px; border-top:1px solid var(--border); font-size:12px; overflow-wrap:anywhere; }
.execution-status { color:var(--text); }
.execution-status.running, .execution-status.ready, .execution-status.published { color:var(--brand); }
.execution-status.blocked { color:#a6382f; }
.execution-empty { margin:0; padding:6px 10px 9px; color:var(--text-muted); font-size:12px; }
.preview-error { margin:0; color:#a6382f; font-size:12px; }
@media (max-width:640px) {
  .execution-stages { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .execution-product { grid-template-columns:minmax(0,1fr); }
}
.qc-detail-backdrop { position:fixed; inset:0; z-index:1278; background:rgb(29 29 31 / 42%); }
.qc-detail-dialog { position:fixed; inset:4vh 16px; z-index:1279; display:flex; flex-direction:column; width:min(1680px,calc(100vw - 32px)); height:min(92vh,900px); max-height:calc(100vh - 20px); min-height:0; margin:auto; overflow:hidden; border:1px solid var(--border); border-radius:var(--radius); background:var(--bg-panel); color:var(--text); box-shadow:0 24px 72px rgb(15 23 42 / 30%); }
.qc-detail-dialog-head { display:flex; flex:0 0 auto; align-items:flex-start; justify-content:space-between; gap:16px; padding:15px 18px 12px; border-bottom:1px solid var(--border); }
.qc-detail-dialog-head h2 { margin:0; font-size:18px; }
.qc-detail-dialog-head p { margin:4px 0 0; color:var(--text-muted); font-size:12px; line-height:1.45; }
.qc-detail-dialog-actions { display:flex; flex:0 0 auto; align-items:center; gap:8px; }
.qc-detail-dialog-content { display:flex; flex:1 1 auto; min-width:0; min-height:0; overflow:hidden; }
.qc-detail-dialog-content > :deep(.qc-page) { flex:1 1 auto; height:100%; min-height:0; overflow:hidden; padding:7px 10px 10px; }
@media(max-width:760px){.qc-detail-dialog{inset:2vh 8px;width:calc(100vw - 16px);height:96vh}}
.btn { min-height:32px; border:1px solid var(--border); border-radius:6px; padding:5px 11px; background:#fff; color:var(--text); cursor:pointer; font-size:12px; }
.btn.primary { border-color:var(--brand); background:var(--brand); color:#fff; }
.btn:disabled { opacity:.55; cursor:not-allowed; }
.btn:hover { border-color:var(--brand); color:var(--brand); }
.qc-settings-backdrop { position:fixed; inset:0; z-index:1298; background:rgb(29 29 31 / 40%); }
.qc-settings-dialog { position:fixed; z-index:1299; top:50%; left:50%; display:flex; flex-direction:column; width:min(1680px,calc(100vw - 32px)); height:min(92vh,900px); max-height:calc(100vh - 20px); min-height:0; transform:translate(-50%,-50%); overflow:hidden; border:1px solid var(--border); border-radius:var(--radius); background:var(--bg-panel); color:var(--text); box-shadow:0 24px 72px rgb(15 23 42 / 30%); }
.qc-settings-dialog-head { display:flex; flex:0 0 auto; align-items:flex-start; justify-content:space-between; gap:16px; padding:17px 20px 14px; border-bottom:1px solid var(--border); }
.qc-settings-dialog-head h2 { margin:0; font-size:18px; }
.qc-settings-dialog-head p { margin:5px 0 0; color:var(--text-muted); font-size:12px; line-height:1.5; }
.qc-settings-close { flex:0 0 auto; width:34px; height:34px; border:1px solid var(--border); border-radius:var(--radius-control); background:var(--bg-panel); color:var(--text-muted); font-size:22px; line-height:1; cursor:pointer; }
.qc-settings-close:hover { border-color:var(--brand); color:var(--brand); }
.qc-settings-tabs { display:flex; flex:0 0 auto; gap:7px; padding:9px 18px; border-bottom:1px solid var(--border); background:var(--bg-app); }
.qc-settings-tabs button { min-height:30px; padding:4px 12px; border:1px solid transparent; border-radius:var(--radius-control); background:transparent; color:var(--text-muted); cursor:pointer; font:inherit; font-size:12px; }
.qc-settings-tabs button:hover { color:var(--brand); background:var(--brand-soft); }
.qc-settings-tabs button.active { border-color:var(--brand); background:var(--brand-soft); color:var(--brand); font-weight:600; }
.qc-settings-content { display:flex; flex:1 1 auto; flex-direction:column; min-height:0; overflow:auto; padding:14px 18px 18px; }
.qc-settings-empty { margin:0; padding:14px; border:1px solid var(--border); border-radius:var(--radius); background:var(--bg-app); color:var(--text-muted); font-size:13px; }
.qianchuan-workflow { gap:6px; padding:2px 4px 6px; }
.workflow-heading, .workflow-actions { gap:6px; }
.workflow-heading h1 { line-height:1.25; }
.workflow-heading .btn, .workflow-views .btn, .binding-gate .btn, .execution-head .btn { min-height:28px; padding:3px 9px; }
.qc-execution-workspace { gap:5px; }
.qc-overview { grid-template-columns:minmax(0,1fr); padding:0; }
.qc-overview-head {
  position:sticky; top:0; z-index:1; padding:6px 9px; background:var(--bg-panel);
}
.qc-overview-head .btn[aria-pressed="true"] { color:var(--brand); background:var(--brand-soft); border-color:var(--brand); }
.qc-overview > .preview-error { padding:0 9px 6px; overflow-wrap:anywhere; }
.qc-overview-rows { margin:0; padding:0; list-style:none; }
.qc-overview-row { padding:6px 9px; }
.qc-overview-row > div { min-width:0; }
.qc-overview-row strong { display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
.qc-overview-state { display:flex; flex-wrap:wrap; gap:2px 8px; }
.qc-overview-metrics { color:var(--text-muted); }
.workflow-heading h1 { font-size: 21px; letter-spacing: -.02em; }
.workflow-feedback { border-color: var(--border); border-radius: var(--radius-control); background: var(--brand-soft); color: var(--brand); }
.execution-panel { gap:6px; padding:6px 9px; }
.execution-panel.qc-overview { gap:0; padding:0; }
.binding-gate { padding:4px 8px; }
.btn { min-height:30px; border-radius:var(--radius-control); }
.btn.primary:hover:not(:disabled) { border-color: var(--brand-hover); background: var(--brand-hover); color: #fff; }
</style>
