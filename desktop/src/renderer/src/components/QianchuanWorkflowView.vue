<script setup lang="ts">
import ProductListPageSize, { parseProductListPageSize, useProductListPage } from './ProductListPageSize.vue'
import ProductSummary from './ProductSummary.vue'
import MaterialPipelineProgress from './MaterialPipelineProgress.vue'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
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
interface MaterialReviewProgress {
  targetCount?: number
  uploadedCount: number
  pendingReviewCount: number
  approvedCount: number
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
  canSchedule: boolean
  existingPlanId?: number
  existingPlanStatus?: string
  platformExistingPlan?: boolean
  existingPlanRunnable?: boolean
  planReviewRequired?: boolean
  reason?: string
  materialCount?: number
  materialReviewProgress?: MaterialReviewProgress | null
  dailyBudgetYuan?: number
  commissionRate?: number
  roiTarget?: number
  videoSource?: string
  deliveryMode?: string
  dateIssue?: string
  scheduleState?: string
  scheduledAt?: string
}
interface WorkflowJob {
  id: number
  accountId?: number
  qianchuanAccountId?: number
  principalAccountId?: number
  advertiserId?: string
  productId: string
  status: string
  scheduledDate?: string
  nextRetryAt?: string | null
  remoteMaterialId?: string
  stage?: string
  reason?: string
  updatedAt?: string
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
  principalAccountId?: number | null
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
  roi_target: number
  strategy_snapshot_json?: string
  execution_strategy_json?: string
  status: string
  schedule_state?: string
  remote_plan_id?: string
  plan_name?: string
  creation_source?: string
  reason?: string
}

interface PlanStrategy {
  delivery_mode: string
  video_source: string
  review_before_publish?: number
  daily_budget_yuan: number
  roi_target: number
  long_running: number
  delivery_start_date: string
  delivery_end_date: string
  smart_coupon: number
  aigc_enabled?: number
  roi_override?: number
  home_visibility: string
}

function planStrategy(plan: WorkflowPlanJob): PlanStrategy {
  if (!plan.execution_strategy_json) throw new Error('计划缺少确认所需的投放参数，请刷新后继续')
  return JSON.parse(plan.execution_strategy_json) as PlanStrategy
}

async function plansNeedBudgetConfirmation(plans: WorkflowPlanJob[], strategies: Map<number, PlanStrategy>): Promise<boolean> {
  let manualConfirmation = false
  const saved = new Map<number, Record<string, unknown>>()
  const fields = ['delivery_mode', 'video_source', 'daily_budget_yuan', 'long_running', 'delivery_start_date',
    'delivery_end_date', 'smart_coupon', 'aigc_enabled', 'home_visibility', 'roi_override', 'review_before_publish'] as const
  const textFields = new Set<string>(['delivery_mode', 'video_source', 'delivery_start_date', 'delivery_end_date', 'home_visibility'])
  for (const plan of plans) {
    // 手动计划及来源不明的旧任务仍走原预算确认，不扩大为自动授权。
    if (plan.creation_source !== 'auto') { manualConfirmation = true; continue }
    const strategy = strategies.get(plan.id)
    if (!strategy) throw new Error('计划缺少已锁定的投放参数，请刷新后继续')
    let settings = saved.get(plan.qianchuan_account_id)
    if (!settings) {
      const result = checked(await window.api.qianchuan.planSettings(plan.qianchuan_account_id))
      settings = result.settings as Record<string, unknown> | undefined
      if (!settings || settings.qianchuan_account_id !== plan.qianchuan_account_id ||
          ![1, true].includes(settings.enabled as number | boolean) || !settings.activated_at) {
        throw new Error(`千川账号 ${plan.qianchuan_account_id} 尚未保存并开启自动发布，原计划已保留`)
      }
      saved.set(plan.qianchuan_account_id, settings)
    }
    if (fields.some(key => {
      const fallback = textFields.has(key) ? '' : 0
      return (settings![key] ?? fallback) !== (strategy[key] ?? fallback)
    })) throw new Error(`千川账号 ${plan.qianchuan_account_id} 的自动投放配置已变化，请核对原计划后继续`)
  }
  return manualConfirmation
}

function describePlanStrategy(strategy: PlanStrategy): string {
  const usesCost = strategy.delivery_mode === '控成本投放'
  const material = ({
    smart: '仅智能优选', uploaded: '智能优选 + 自选上传视频',
    my_video: '智能优选 + 自选已发布视频', both: '智能优选 + 自选上传与已发布视频'
  } as Record<string, string>)[strategy.video_source] ?? '素材方式待确认'
  const period = strategy.long_running ? '长期投放' : `${strategy.delivery_start_date} 至 ${strategy.delivery_end_date}`
  const coupon = usesCost ? ` · 净成交 ROI ${strategy.roi_target.toFixed(2)} · 智能优惠券${strategy.smart_coupon ? '开启' : '关闭'}` : ''
  const visible = strategy.video_source === 'smart' ? '' : ` · 主页可见性${strategy.home_visibility === 'first'
    ? '仅首次展示可见' : strategy.home_visibility === 'always' ? '始终可见' : '沿用平台默认'}`
  const review = strategy.review_before_publish ? ' · 审核后投放' : ''
  return `${strategy.delivery_mode} · ${material}${review} · 日预算 ${strategy.daily_budget_yuan} 元 · ${period}${coupon}${visible}`
}

function usesUploadedMaterials(candidate: WorkflowCandidate): boolean {
  return ['uploaded', 'both'].includes(candidate.videoSource ?? 'uploaded')
}

interface ExecutionBinding extends WorkflowBinding {
  qianchuan_account_id: number
  principal_account_id: number
  qc_id: string
}
const executionStages = {
  prepare: '准备素材',
  upload: '上传并回读',
  confirm: '确认投放设置',
  publish: '发布并回读'
} as const
type ExecutionStage = keyof typeof executionStages
const existingPlanSkipLabel = '已跳过 · 已有投放计划'
const executionStates = {
  waiting: '待处理',
  batch_wait: '等待抖音批次',
  receipt: '计划回执待核查',
  review: '等待素材审核',
  running: '处理中',
  ready: '待确认',
  blocked: '已阻塞',
  skipped: existingPlanSkipLabel,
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
  materialReviewProgress?: MaterialReviewProgress | null
  lastMaterialId?: string
  remotePlanId?: string
  upload?: {
    queued: number
    uploading: number
    needsReview: number
    failed: number
    issues: Array<{ status: 'needs_review' | 'failed'; stage: string; reason: string; count: number }>
  }
  downloadIssue?: string
}
interface PreviewProduct {
  candidate: WorkflowCandidate
  state: 'ready' | 'material' | 'review' | 'existing' | 'scheduled' | 'blocked' | 'skipped'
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
  ready: '可投放 · 按保存设置执行',
  material: '需准备素材',
  review: '等待素材审核',
  existing: '已有发布计划',
  skipped: existingPlanSkipLabel,
  scheduled: '独立定时处理',
  blocked: '需要处理'
}

const emit = defineEmits<{
  (event: 'navigate', value: string): void
  (event: 'open-qianchuan-accounts'): void
}>()

type SettingsTab = 'plan' | 'upload' | 'limits'
type WorkflowView = 'plans' | 'execution'
const settingsDialogOpen = ref(false)
const settingsTab = ref<SettingsTab>('plan')
const workflowView = ref<WorkflowView>('plans')
const executionPanels = ref<HTMLElement | null>(null)
const materialsDialogOpen = ref(false)
const planView = ref<InstanceType<typeof QianchuanPlansView>>()
const planActionBusy = ref(false)

function selectWorkflowView(view: WorkflowView): void {
  if (planActionBusy.value || (workflowBusy.value && view !== 'execution')) return
  settingsDialogOpen.value = false
  materialsDialogOpen.value = false
  workflowView.value = view
  if (view === 'execution') {
    void nextTick(() => { if (executionPanels.value) executionPanels.value.scrollTop = 0 })
  }
}
function openSettingsDialog(): void {
  if (workflowBusy.value || planActionBusy.value || previewLoading.value) return
  executionPreview.value = null
  draftTargets.value = [...savedTargets.value]
  executionSettingsMessage.value = ''
  materialsDialogOpen.value = false
  settingsTab.value = 'plan'
  settingsDialogOpen.value = true
  void refreshBindingGate()
}
function closeSettingsDialog(): void {
  settingsDialogOpen.value = false
}
function openMaterialsDialog(): void {
  if (workflowBusy.value || planActionBusy.value) return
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
const bindingError = ref('')
const bindingRows = ref<WorkflowBinding[]>([])
const executionOptions = ref<ExecutionBinding[]>([])
const savedTargets = ref<QianchuanExecutionTarget[]>([])
const draftTargets = ref<QianchuanExecutionTarget[]>([])
const executionSettingsLoading = ref(false)
const executionSettingsSaving = ref(false)
const executionSettingsError = ref('')
const executionSettingsMessage = ref('')
const executionTargets = ref<ExecutionBinding[]>([])
const executionProducts = ref<Record<number, ExecutionProduct>>({})
const executionPreview = ref<{ scopeKey: string; advertisers: PreviewAdvertiser[] } | null>(null)
const previewLoading = ref(false)
const previewError = ref('')
const activeQueueId = ref<number>()
const activeProduct = computed(() => activeQueueId.value === undefined ? undefined : executionProducts.value[activeQueueId.value])
const uploadStepLabels: Record<string, string> = {
  file_input: '选择上传文件', upload_wait: '等待上传完成', verify: '回读素材 ID',
  product_authorization: '商品投放授权', video_spec: '视频规格检查', local_quality: '本地素材质量检查'
}
function hasExecutionIssue(product: ExecutionProduct): boolean {
  return product.state !== 'published' && product.state !== 'skipped' &&
    (product.state === 'blocked' || Boolean(product.upload?.issues.length || product.downloadIssue))
}
const executionStopSummary = computed(() => {
  const products = Object.values(executionProducts.value)
  return {
    issues: products.filter(hasExecutionIssue).length,
    review: products.filter((item) => item.state === 'review').length,
    queued: products.filter((item) => Boolean(item.upload?.queued)).length,
    confirmation: products.filter((item) => item.state === 'ready').length
  }
})
const selectedBindings = computed(() => savedTargets.value.flatMap((target) => {
  const binding = executionOptions.value.find((item) => matchesSavedBinding(item, target))
  return binding ? [binding] : []
}))
const unavailableSavedTargets = computed(() => savedTargets.value.filter((target) =>
  !selectedBindings.value.some((binding) => binding.account_id === target.accountId)))
const unavailableDraftTargets = computed(() => draftTargets.value.filter((target) =>
  !executionOptions.value.some((binding) => matchesSavedBinding(binding, target))))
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
      blocked: products.filter(hasExecutionIssue).length,
      awaitingReview: products.filter((product) => product.state === 'review').length,
      awaitingBatch: products.filter((product) => product.state === 'batch_wait').length,
      awaitingReceipt: products.filter((product) => product.state === 'receipt').length,
      skipped: products.filter((product) => product.state === 'skipped').length
    }
  })
})
const executionScopeKey = computed(() => JSON.stringify([
  productSearch.value.trim(), selectedBindings.value.map(targetOf)
]))
const currentPreview = computed(() => executionPreview.value?.scopeKey === executionScopeKey.value ? executionPreview.value : null)
const previewProducts = computed(() => currentPreview.value?.advertisers.flatMap(({ products }) => products) ?? [])
const previewPage = useProductListPage(previewProducts)
const executionPage = useProductListPage(computed(() => executionGroups.value.flatMap(group => group.products)))
const { bind: previewPager, list: previewList } = previewPage
const { bind: executionPager, list: executionList } = executionPage
const previewItems = computed(() => new Set(previewPage.items.value))
const executionItems = computed(() => new Set(executionPage.items.value))
watch(currentPreview, (preview) => {
  previewPage.setPage(1)
  if (preview && executionPanels.value) executionPanels.value.scrollTop = 0
})
const canStartPreviewedRun = computed(() => previewProducts.value.some((product) =>
  canExecuteProduct(product) || product.state === 'existing'))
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

function matchesSavedBinding(binding: ExecutionBinding, saved: QianchuanExecutionTarget): boolean {
  return binding.account_id === saved.accountId && binding.qianchuan_account_id === saved.qianchuanAccountId &&
    binding.principal_account_id === saved.principalAccountId && binding.qc_id === saved.advertiserId
}

function unavailableTargetReason(target: QianchuanExecutionTarget): string {
  if (bindingError.value) return bindingError.value
  const account = bindingRows.value.find((item) => item.account_id === target.accountId)
  if (!account) return '找不到已保存的账号'
  if (account.account_status !== 'active') return '账号已停用'
  return account.target_error || '千川绑定已变更，请在发布设置重新勾选'
}

function canExecuteProduct(product: PreviewProduct): boolean {
  return product.state === 'ready' || product.state === 'material'
}

async function readExecutionCandidates(
  binding: ExecutionBinding, productId: string, queueIds?: ReadonlySet<number>
): Promise<WorkflowCandidate[]> {
  const candidates: WorkflowCandidate[] = []
  const remaining = queueIds && new Set(queueIds)
  let beforePublishQueueId: number | undefined
  while (!remaining || remaining.size > 0) {
    const result = checked(await window.api.qianchuan.planCandidates({ ...targetOf(binding), beforePublishQueueId }))
    for (const item of rows<WorkflowCandidate>(result)) {
      if (candidateMatchesBinding(item, binding, productId) && (!remaining || remaining.delete(item.publishQueueId))) {
        candidates.push(item)
      }
    }
    const next = result.nextBeforePublishQueueId ?? 0
    if (next === 0) break
    if (typeof next !== 'number' || !Number.isSafeInteger(next) || next < 1 ||
      (beforePublishQueueId !== undefined && next >= beforePublishQueueId)) {
      throw new Error('千川商品列表分页未向前推进，请刷新后重试。')
    }
    beforePublishQueueId = next
  }
  return candidates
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

function removeDraftTarget(accountId: number): void {
  draftTargets.value = draftTargets.value.filter((target) => target.accountId !== accountId)
  executionSettingsMessage.value = ''
}

function toggleExecutionAccount(binding: ExecutionBinding, selected: boolean): void {
  if (!selected) {
    removeDraftTarget(binding.account_id)
    return
  }
  const target = { ...targetOf(binding), accountName: binding.account_name }
  const index = draftTargets.value.findIndex((item) => item.accountId === target.accountId)
  if (index === -1) draftTargets.value.push(target)
  else draftTargets.value.splice(index, 1, target)
  executionSettingsMessage.value = ''
}

async function loadExecutionSettings(): Promise<void> {
  if (executionSettingsLoading.value || executionSettingsSaving.value) return
  executionSettingsLoading.value = true
  executionSettingsError.value = ''
  try {
    savedTargets.value = await window.api.qianchuan.executionTargets()
    if (settingsDialogOpen.value) draftTargets.value = [...savedTargets.value]
  } catch (error) {
    executionSettingsError.value = `读取执行账号失败：${error instanceof Error ? error.message : String(error)}`
  } finally {
    executionSettingsLoading.value = false
  }
}

async function saveExecutionSettings(): Promise<void> {
  if (executionSettingsSaving.value || executionSettingsLoading.value || workflowBusy.value || planActionBusy.value) return
  executionSettingsSaving.value = true
  executionSettingsError.value = ''
  executionSettingsMessage.value = ''
  try {
    // contextBridge 会先克隆实参，需在渲染进程中去掉 Vue 的响应式代理。
    const targets = draftTargets.value.map(({ accountId, accountName, qianchuanAccountId, principalAccountId, advertiserId }) => ({
      accountId, accountName, qianchuanAccountId, principalAccountId, advertiserId
    })).sort((left, right) => left.accountId - right.accountId)
    savedTargets.value = await window.api.qianchuan.saveExecutionTargets(targets)
    draftTargets.value = [...savedTargets.value]
    executionPreview.value = null
    executionSettingsMessage.value = `已保存 ${savedTargets.value.length} 个执行账号。`
  } catch (error) {
    executionSettingsError.value = `保存执行账号失败：${error instanceof Error ? error.message : String(error)}`
  } finally {
    executionSettingsSaving.value = false
  }
}

function setExecutionProduct(
  queueId: number, stage: ExecutionStage, state: ExecutionState, reason = '', remotePlanId?: string
): void {
  const product = executionProducts.value[queueId]
  if (!product || product.state === 'published') return
  Object.assign(product, { stage, state, reason, remotePlanId })
  if (state === 'running' || state === 'ready') activeQueueId.value = queueId
}

function showUploadProgress(jobs: WorkflowJob[]): ExecutionProduct['upload'] {
  if (!jobs.length) return undefined
  const byRecent = (left: WorkflowJob, right: WorkflowJob): number =>
    String(right.updatedAt ?? '').localeCompare(String(left.updatedAt ?? '')) || right.id - left.id
  const review = jobs.filter((job) => job.status === 'needs_review' ||
    (job.status === 'succeeded' && !/^\d{8,20}$/.test(String(job.remoteMaterialId ?? ''))))
  const failed = jobs.filter((job) => job.status === 'failed' || job.status === 'rejected_quality')
  const groups = new Map<string, NonNullable<ExecutionProduct['upload']>['issues'][number]>()
  for (const [status, items] of [['needs_review', review], ['failed', failed]] as const) {
    for (const job of items.sort(byRecent)) {
      const stage = job.stage ?? ''
      const reason = job.reason || (status === 'needs_review' ? '上传回执待核查' : '上传未完成')
      const key = JSON.stringify([status, stage, reason])
      const issue = groups.get(key)
      if (issue) issue.count += 1
      else groups.set(key, { status, stage, reason, count: 1 })
    }
  }
  return {
    queued: jobs.filter((job) => job.status === 'queued').length,
    uploading: jobs.filter((job) => job.status === 'uploading').length,
    needsReview: review.length, failed: failed.length,
    issues: [...groups.values()]
  }
}

async function targetConflicts(binding: ExecutionBinding, queueIds: number[]): Promise<Map<number, string>> {
  const conflicts = new Map<number, string>()
  for (let offset = 0; offset < queueIds.length; offset += 500) {
    const result = checked(await window.api.qianchuan.checkPostPublishTargets(queueIds.slice(offset, offset + 500), targetOf(binding)))
    for (const item of rows<{ publishQueueId: number; reason: string }>(result)) {
      conflicts.set(item.publishQueueId, item.reason)
    }
  }
  return conflicts
}

async function candidateTargetConflicts(binding: ExecutionBinding, candidates: WorkflowCandidate[]): Promise<Map<number, string>> {
  const queueIds = candidates
    .filter((item) => !item.platformExistingPlan && usesUploadedMaterials(item) && item.existingPlanStatus !== 'published'
      && (!item.scheduleState || item.scheduleState === 'cancelled'))
    .map((item) => item.publishQueueId)
  try {
    return await targetConflicts(binding, queueIds)
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error)
    return new Map(queueIds.map((id) => [id, reason]))
  }
}

function waitsForUploadMaterial(candidate: WorkflowCandidate): boolean {
  return !candidate.reason || /等待新增可用素材|没有可用的已上传素材|等待第一阶段素材准备/.test(candidate.reason)
}

function reviewProgressText(progress: MaterialReviewProgress): string {
  const uploaded = progress.targetCount ? `${progress.uploadedCount}/${progress.targetCount}` : progress.uploadedCount
  return `已上传 ${uploaded} 条 · 待审核 ${progress.pendingReviewCount} 条 · 可投放 ${progress.approvedCount} 条`
}

function previewProduct(candidate: WorkflowCandidate, conflict?: string): PreviewProduct {
  if (candidate.platformExistingPlan) return { candidate, state: 'skipped', reason: '' }
  if (candidate.existingPlanStatus === 'published') return { candidate, state: 'existing', reason: '可在工作区继续已入队的素材' }
  if (candidate.scheduleState && candidate.scheduleState !== 'cancelled') {
    return { candidate, state: 'scheduled', reason: candidate.scheduleState === 'confirm_required'
      ? '定时设置待重新确认' : (candidate.scheduledAt ?? '').replace('T', ' ') }
  }
  if (conflict || candidate.planReviewRequired) {
    return { candidate, state: 'blocked', reason: conflict || candidate.reason || '该广告主有计划结果待核查' }
  }
  if (candidate.canCreate || candidate.existingPlanRunnable) return { candidate, state: 'ready', reason: '' }
  if (candidate.materialReviewProgress && candidate.reason?.startsWith('等待素材审核')) {
    return { candidate, state: 'review', reason: candidate.reason }
  }
  if (usesUploadedMaterials(candidate) && waitsForUploadMaterial(candidate)) {
    const budgetReady = (candidate.dailyBudgetYuan ?? 0) >= 50
    const roiReady = candidate.deliveryMode === '放量投放' || (candidate.roiTarget ?? 0) > 0
    if (budgetReady && roiReady) return { candidate, state: 'material', reason: candidate.reason || '' }
    return { candidate, state: 'blocked', reason: !budgetReady ? '计划日预算未设置或不足 50 元' : '缺少有效佣金率，无法计算保本 ROI' }
  }
  return { candidate, state: 'blocked', reason: candidate.reason || '请到计划管理查看处理状态' }
}

function planProductBinding(accountId: number, qianchuanAccountId: number) {
  return (binding: ExecutionBinding) => binding.account_id === accountId && binding.qianchuan_account_id === qianchuanAccountId
}

async function loadPlanProducts(accountId: number, qianchuanAccountId: number) {
  const matches = planProductBinding(accountId, qianchuanAccountId)
  if (!executionOptions.value.some(matches)) await refreshBindingGate()
  const binding = executionOptions.value.find(matches)
  if (!binding) throw new Error(bindingError.value || '当前账号的千川绑定已变更，请刷新。')
  const candidates = await readExecutionCandidates(binding, '')
  const conflicts = await candidateTargetConflicts(binding, candidates)
  return candidates.map(candidate => {
    const { state, reason } = previewProduct(candidate, conflicts.get(candidate.publishQueueId))
    return { ...candidate, state, reason, materialProgress: candidate.materialReviewProgress ? reviewProgressText(candidate.materialReviewProgress) : '' }
  })
}

function canExecutePlanProduct(accountId: number, qianchuanAccountId: number): boolean {
  return !workflowBusy.value && !planActionBusy.value && !previewLoading.value &&
    selectedBindings.value.some(planProductBinding(accountId, qianchuanAccountId))
}

async function executePlanProduct(queueId: number, accountId: number, qianchuanAccountId: number, productId: string): Promise<void> {
  if (!canExecutePlanProduct(accountId, qianchuanAccountId)) return
  selectWorkflowView('execution')
  productSearch.value = productId
  await loadExecutionPreview()
  if (workflowView.value !== 'execution') return
  if (previewProducts.value.some(item => item.candidate.publishQueueId === queueId && canExecuteProduct(item))) {
    await runWorkflow(queueId)
  } else if (!previewError.value) {
    workflowMessage.value = '该商品的执行条件已变化，请查看本轮预览。'
  }
}

async function loadExecutionPreview(): Promise<void> {
  if (workflowBusy.value || planActionBusy.value || previewLoading.value || executionSettingsLoading.value) return
  const productId = productSearch.value.trim()
  previewLoading.value = true
  previewError.value = ''
  executionPreview.value = null
  try {
    await refreshBindingGate()
    if (bindingError.value) throw new Error(bindingError.value)
    if (!selectedBindings.value.length) throw new Error('没有可执行的已保存账号，请检查发布设置及绑定状态。')
    const scopeKey = executionScopeKey.value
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
    if (!workflowViewClosed && scopeKey === executionScopeKey.value && workflowView.value !== 'plans') {
      executionPreview.value = { scopeKey, advertisers: [...advertisers.values()] }
    }
  } catch (error) {
    previewError.value = error instanceof Error ? error.message : String(error)
  } finally {
    previewLoading.value = false
  }
}

async function executeSavedScope(): Promise<void> {
  if (workflowBusy.value) {
    selectWorkflowView('execution')
    return
  }
  if (previewLoading.value || planActionBusy.value || executionSettingsLoading.value || executionSettingsSaving.value) return
  if (!savedTargets.value.length) {
    openSettingsDialog()
    executionSettingsMessage.value = '请勾选并保存参与执行的账号。'
    return
  }
  selectWorkflowView('execution')
  workflowMessage.value = ''
  productSearch.value = ''
  await loadExecutionPreview()
  if (workflowViewClosed || workflowView.value !== 'execution') return
  if (previewProducts.value.some(canExecuteProduct)) await runWorkflow(undefined, true)
  else if (currentPreview.value) {
    const skipped = previewProducts.value.filter((item) => item.state === 'skipped').length
    const waiting = previewProducts.value.filter((item) => item.state === 'review').length
    const notices = [
      waiting ? `${waiting} 件商品等待千川素材审核。` : '',
      skipped ? `已跳过 ${skipped} 件已有投放计划的商品。` : ''
    ]
    workflowMessage.value = notices.filter(Boolean).join(' ') || '本轮没有符合条件的待发计划，可在预览查看各商品状态。'
  }
}

async function requireTarget(binding: ExecutionBinding, queueId: number): Promise<void> {
  const reason = (await targetConflicts(binding, [queueId])).get(queueId)
  if (reason) throw new Error(reason)
}

type OverviewTab = 'pending' | 'published'
const overviewTab = ref<OverviewTab>('pending')
const overviewLoading = ref(false)
const overviewError = ref('')
const overviewPlans = ref<WorkflowPlanJob[]>([])
const overviewPublished = ref<WorkflowPlanJob[]>([])
const overviewRuns = ref<WorkflowRun[]>([])
const overviewUpdatedAt = ref('')
const pipelineSummary = computed(() => ({
  products: overviewRuns.value.length,
  processing: overviewRuns.value.filter(run => ['enqueued', 'running', 'needs_fill', 'awaiting_upload'].includes(run.status)).length,
  materialsReady: overviewRuns.value.filter(run => run.status === 'completed').length,
  confirmedPlans: overviewPlans.value.filter(hasVerifiedPlan).length
}))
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
  return plan.status === 'published' && /^\d{8,20}$/.test(plan.remote_plan_id?.trim() ?? '')
}

function overviewPlanMetrics(plan: WorkflowPlanJob): string {
  if (Number(plan.daily_budget_yuan) <= 0) return ''
  const strategy = JSON.parse(plan.execution_strategy_json ?? plan.strategy_snapshot_json ?? '{}') as Partial<PlanStrategy>
  const budget = `${strategy.delivery_mode || '控成本投放'} · 日预算 ${plan.daily_budget_yuan} 元`
  return strategy.delivery_mode === '放量投放' ? budget : `${budget} · 净成交 ROI ${Number(plan.roi_target || 0).toFixed(2)}`
}

const overviewRows = computed(() => {
  const plans = overviewTab.value === 'published'
    ? overviewPublished.value.filter(hasVerifiedPlan)
    : overviewPlans.value.filter(plan => !hasVerifiedPlan(plan))
  const items = plans.map(plan => ({
    key: 'plan-' + plan.id,
    productId: plan.product_id,
    productTitle: plan.product_name,
    name: plan.product_name || plan.plan_name || plan.product_id,
    identity: [plan.product_id, overviewAccountNames.value[plan.account_id] || '账号 ' + plan.account_id,
      plan.advertiser_id && '广告主 ' + plan.advertiser_id].filter(Boolean).join(' · '),
    state: hasVerifiedPlan(plan) ? '已发布' : plan.schedule_state === 'scheduled'
      ? '已排期' : overviewStatuses[plan.status] || plan.status,
    detail: hasVerifiedPlan(plan) ? '计划 ID ' + plan.remote_plan_id : plan.reason || '',
    metrics: overviewPlanMetrics(plan)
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
      productId: run.productId,
      productTitle: run.productName,
      name: run.productName || run.productId,
      identity: [run.productId, overviewAccountNames.value[run.accountId] || '账号 ' + run.accountId,
        run.advertiserId && '广告主 ' + run.advertiserId].filter(Boolean).join(' · '),
      state: overviewStatuses[run.status] || run.status,
      detail: [run.reason, run.cartDownload?.error,
        run.cartDownload?.nextRetryAt && '下次补素材 ' + run.cartDownload.nextRetryAt.replace('T', ' ')].filter(Boolean).join('；'),
      metrics: (run.cartDownload ? '已下载 ' + run.cartDownload.uniqueCount + ' 条 · ' : '') +
        '可用素材 ' + (run.assetIds?.length ?? 0) + ' 条 · 上传任务 ' + (run.uploadJobIds?.length ?? 0) + ' 条'
    })
  }
  return items
})

const overviewPageSizeKey = 'touguang.qianchuanOverviewPageSize.'
const overviewPageSizes: Record<OverviewTab, number> = {
  pending: readOverviewPageSize('pending'),
  published: readOverviewPageSize('published')
}
const overviewPage = useProductListPage(overviewRows, overviewPageSizes[overviewTab.value])
const { items: visibleOverviewRows, bind: overviewPager, list: overviewList } = overviewPage
watch(overviewTab, (tab) => overviewPage.setSize(overviewPageSizes[tab]))

function readOverviewPageSize(tab: OverviewTab): number {
  try { return parseProductListPageSize(window.localStorage.getItem(overviewPageSizeKey + tab) ?? '') ?? 20 }
  catch { return 20 }
}

function applyOverviewPageSize(size: number): void {
  const tab = overviewTab.value
  overviewPageSizes[tab] = size
  overviewPage.setSize(size)
  try { window.localStorage.setItem(overviewPageSizeKey + tab, String(size)) }
  catch { /* 本次设置仍然生效。 */ }
}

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
    overviewUpdatedAt.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
  } catch (error) {
    overviewError.value = error instanceof Error ? error.message : String(error)
  } finally {
    overviewLoading.value = false
  }
}

watch(workflowView, (view) => { if (view === 'execution') void loadOverview() })
watch(workflowBusy, (busy, wasBusy) => {
  if (busy && executionPanels.value) executionPanels.value.scrollTop = 0
  if (!busy && wasBusy && workflowView.value === 'execution') void loadOverview()
})

async function refreshBindingGate(): Promise<void> {
  try {
    const result = checked(await window.api.qianchuan.uploadTargets())
    bindingRows.value = rows<WorkflowBinding>(result)
    overviewAccountNames.value = Object.fromEntries(bindingRows.value.map(row => [row.account_id, row.account_name]))
    const active = bindingRows.value.filter((row) => row.account_status === 'active')
    const bound = active.filter((row) => Number(row.qianchuan_account_id) > 0)
    const ready: ExecutionBinding[] = []
    for (const row of bound) {
      if (row.target_ready !== true) continue
      const advertiserId = String(row.qc_id ?? '').trim()
      if (!/^\d{8,20}$/.test(advertiserId) || !Number.isSafeInteger(Number(row.principal_account_id)) || Number(row.principal_account_id) < 1) continue
      ready.push({ ...row, qianchuan_account_id: Number(row.qianchuan_account_id),
        principal_account_id: Number(row.principal_account_id), qc_id: advertiserId })
    }
    executionOptions.value = ready
    bindingError.value = ''
    bindingReady.value = ready.length > 0
    bindingMessage.value = bindingReady.value
      ? `${ready.length} 个抖音账号已绑定，可在发布设置选择。`
      : bound.length
        ? `已关联千川广告主，但绑定未就绪：${bound.find((row) => row.target_error)?.target_error || '请在账号管理补齐主体千川账号并核对唯一性。'}`
        : active.length
          ? '启用中的抖音账号尚未绑定千川账户；请在账号管理绑定后刷新。'
          : '当前没有启用中的抖音账号；请在账号管理核对账号状态后刷新。'
  } catch (error) {
    executionOptions.value = []
    bindingReady.value = false
    bindingError.value = `无法确认千川 ID 绑定状态：${error instanceof Error ? error.message : String(error)}`
    bindingMessage.value = bindingError.value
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

function reportScheduleMessage(message: string, saved: boolean): void {
  if (saved) executionPreview.value = null
  if (workflowView.value !== 'plans') workflowMessage.value = message
}

async function runWorkflow(queueId?: number, onlyPendingPlans = false): Promise<void> {
  if (workflowBusy.value || planActionBusy.value || previewLoading.value || !canStartPreviewedRun.value) return
  const products = previewProducts.value.filter((item) => canExecuteProduct(item) ||
    (queueId === undefined && item.state === 'skipped') ||
    (!onlyPendingPlans && queueId === undefined && item.state === 'existing'))
  const productId = productSearch.value.trim()
  const runnable = products.filter(canExecuteProduct)
  const single = queueId !== undefined
    ? runnable.find((item) => item.candidate.publishQueueId === queueId)
    : !onlyPendingPlans && productId && runnable.length === 1 && runnable[0].candidate.productId === productId
      ? runnable[0] : undefined
  if (queueId !== undefined && !single) return
  const previewQueueIds = new Map<number, Set<number>>()
  for (const { candidate } of single ? [single] : products) {
    const queueIds = previewQueueIds.get(candidate.accountId) ?? new Set<number>()
    queueIds.add(candidate.publishQueueId)
    previewQueueIds.set(candidate.accountId, queueIds)
  }
  const requestedAccounts = selectedBindings.value.filter((binding) => previewQueueIds.has(binding.account_id))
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
    if (bindingError.value) throw new Error(bindingError.value)
    const bindings: ExecutionBinding[] = []
    for (const requested of requestedAccounts) {
      const target = { ...targetOf(requested), accountName: requested.account_name }
      const binding = executionOptions.value.find((item) => matchesSavedBinding(item, target))
      if (binding) bindings.push(binding)
      else blocked.push(`${target.accountName}已跳过 · ${unavailableTargetReason(target)}`)
    }
    if (!bindings.length) throw new Error(blocked.join('；') || '本轮没有可执行的账号。')

    activeQueueId.value = undefined
    executionProducts.value = {}
    executionTargets.value = bindings
    let needsUploadedVideos = false
    const startupAccounts = new Set<number>()
    for (const binding of bindings) {
      const target = targetOf(binding)
      const candidates = await readExecutionCandidates(binding, productId, previewQueueIds.get(binding.account_id))
      needsUploadedVideos ||= candidates.some((item) => !item.platformExistingPlan && usesUploadedMaterials(item))
      const conflicts = await candidateTargetConflicts(binding, candidates)
      for (const candidate of candidates) {
        const queueId = candidate.publishQueueId
        executionProducts.value[queueId] = {
          queueId, accountId: target.accountId, productId: candidate.productId,
          name: candidate.productName || candidate.productId, stage: 'prepare',
          state: candidate.platformExistingPlan ? 'skipped' : 'waiting',
          reason: '', materialCount: candidate.materialCount ?? 0, materialReviewProgress: candidate.materialReviewProgress
        }
        if (candidate.platformExistingPlan) continue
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
    const deadline = Date.now() + 10 * 60 * 1000
    const attemptedPlanIds = new Set<number>()
    const attemptedUploadIds = new Set<number>()
    const preparedAtDownloadCount = new Map<number, number>()
    const manualDownloads = new Map<number, { number: 1 | 2; checkpoint?: CartDownloadCheckpoint }>()
    const preparationErrors = new Map<number, string>()
    const pausedUploadProducts = new Set<string>()
    const uploadWaitReasons = new Map<number, string>()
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
        const candidates = (await readExecutionCandidates(binding, productId, previewQueueIds.get(binding.account_id))).filter((item) =>
          Boolean(executionProducts.value[item.publishQueueId]))
        const jobs = candidates.some((item) => !item.platformExistingPlan &&
          executionProducts.value[item.publishQueueId].state !== 'skipped' && usesUploadedMaterials(item))
          ? rows<WorkflowJob>(checked(await window.api.qianchuan.uploadJobs(binding.account_id))) : []
        const currentCandidateIds = new Set(candidates.map((item) => item.publishQueueId))
        for (const item of Object.values(executionProducts.value)) {
          if (item.accountId === binding.account_id && !currentCandidateIds.has(item.queueId) &&
              !['published', 'existing', 'scheduled', 'skipped'].includes(item.state)) {
            blockProduct(binding, item.queueId, item.name, '商品已离开本轮可执行范围，请核对发布状态或账号绑定')
          }
        }
        for (const candidate of candidates) {
          const queueId = candidate.publishQueueId
          const product = executionProducts.value[queueId]
          product.materialCount = candidate.materialCount ?? 0
          product.materialReviewProgress = candidate.materialReviewProgress
          if (product.state === 'skipped') continue
          const productJobs = jobs.filter((job) => job.productId === candidate.productId && Number(job.qianchuanAccountId) === qcId)
          const run = currentRuns.get(queueId)
          product.upload = showUploadProgress(productJobs.filter((job) =>
            job.accountId === binding.account_id && job.principalAccountId === binding.principal_account_id &&
            job.advertiserId === binding.qc_id))
          product.downloadIssue = run?.qianchuanAccountId === qcId && run.principalAccountId === binding.principal_account_id &&
            run.advertiserId === binding.qc_id &&
            retryableDownloadStatuses.has(run.status) && run.reason ? run.reason : undefined
          if (candidate.platformExistingPlan) {
            product.upload = undefined
            product.downloadIssue = undefined
            materialWaits.delete(Number(candidate.existingPlanId))
            setExecutionProduct(queueId, 'prepare', 'skipped')
            continue
          }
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
            const reason = candidate.reason || '同一广告主有计划提交结果待核查'
            blockCandidate(binding, candidate, reason)
            setExecutionProduct(queueId, 'publish', 'blocked', reason)
            continue
          }
          if (!alreadyPublished && candidate.existingPlanRunnable && Number(candidate.existingPlanId) > 0) {
            resumablePlanIds.add(Number(candidate.existingPlanId))
            setExecutionProduct(queueId, 'confirm', 'ready', '待确认投放设置')
            continue
          }
          if (!alreadyPublished && candidate.canCreate) {
            readyCandidates.push(candidate)
            setExecutionProduct(queueId, 'confirm', 'waiting', '具备创建待发布计划的条件')
            continue
          }
          if (!usesUploadedMaterials(candidate) || candidate.dateIssue) {
            if (!alreadyPublished && candidate.reason) blockCandidate(binding, candidate, candidate.reason)
            continue
          }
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
            const reason = uploadWaitReasons.get(queueId) ?? (retryAt && retryAt > nowLocal.slice(0, retryAt.length)
              ? `素材上传排期 ${retryAt.replace('T', ' ')}`
              : '素材已保留在上传队列，等待共享千川窗口或下次执行')
            setExecutionProduct(queueId, 'upload', 'waiting', reason)
            blockedCandidates.set(`${qcId}:${queueId}`, `${productLabel} · ${reason}`)
            continue
          }
          if (alreadyPublished) continue
          if (candidate.materialReviewProgress && candidate.reason?.startsWith('等待素材审核')) {
            setExecutionProduct(queueId, 'confirm', 'review', candidate.reason)
            continue
          }
          if (!waitsForUploadMaterial(candidate)) {
            if (candidate.reason) blockCandidate(binding, candidate, candidate.reason)
            continue
          }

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
            (!run || run.status === 'running' || run.status === 'enqueued' || run.status === 'awaiting_upload' || retryableDownloadStatuses.has(run.status) ||
              (run.status === 'completed' && Boolean(candidate.materialReviewProgress) && waitsForUploadMaterial(candidate)))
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
          if ((run?.status === 'running' && !canStart) || manualInProgress) {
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
          setExecutionProduct(candidate.publishQueueId, 'confirm', 'ready', '待确认投放设置')
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          if (message.includes(existingPlanSkipLabel)) {
            setExecutionProduct(candidate.publishQueueId, 'confirm', 'skipped')
            continue
          }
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
        workflowProgress.value = '正在核对千川投放设置…'
        const strategies = new Map<number, PlanStrategy>()
        const summary = plans.map((job) => {
          const strategy = planStrategy(job)
          if (!Number.isSafeInteger(strategy.daily_budget_yuan) || strategy.daily_budget_yuan < 50) {
            throw new Error(`广告主 ${job.advertiser_id} 的计划日预算不足 50 元`)
          }
          strategies.set(job.id, strategy)
          const binding = bindings.find((row) => row.account_id === job.account_id && row.qianchuan_account_id === job.qianchuan_account_id)
          const product = job.product_name ? `${job.product_name}（${job.product_id}）` : job.product_id
          return `${binding?.account_name} / 广告主 ${job.advertiser_id} · ${product} · ${describePlanStrategy(strategy)}`
        }).join('\n')
        workflowProgress.value = '正在确认千川投放设置…'
        const needsBudgetConfirmation = await plansNeedBudgetConfirmation(plans, strategies)
        if (workflowViewClosed) return
        if (needsBudgetConfirmation && !window.confirm(`本轮拟提交以下商品：\n\n${summary}\n\n确认后，符合条件的商品将在千川提交并启动付费投放。现在执行？`)) {
          workflowProgress.value = ''
          workflowMessage.value = `已保留 ${plans.length} 个待发布计划，已暂停在预算确认前。`
          return
        }
        workflowProgress.value = needsBudgetConfirmation ? '本轮预算已确认，正在执行…' : '已核对保存的自动投放设置，正在直接执行…'
        for (const plan of plans) {
          if (workflowViewClosed) return
          attemptedPlanIds.add(plan.id)
          const strategy = strategies.get(plan.id)
          const binding = bindings.find((item) => item.account_id === plan.account_id &&
            item.qianchuan_account_id === plan.qianchuan_account_id && item.qc_id === plan.advertiser_id)
          if (!binding || !strategy || !plan.execution_strategy_json) continue
          try {
            if (['uploaded', 'both'].includes(strategy.video_source)) await requireTarget(binding, plan.publish_queue_id)
          } catch (error) {
            const reason = error instanceof Error ? error.message : String(error)
            scopeErrors.set(plan.publish_queue_id, reason)
            setExecutionProduct(plan.publish_queue_id, 'publish', 'blocked', reason)
            continue
          }
          if (workflowViewClosed) return
          setExecutionProduct(plan.publish_queue_id, 'publish', 'running', '正在提交并回读千川计划')
          workflowProgress.value = `正在为 ${binding.account_name} 发布 ${plan.product_name || plan.product_id}…`
          const result = await window.api.qianchuan.runPlan(
            plan.id, strategy.daily_budget_yuan, plan.execution_strategy_json, single ? 'single' : 'batch')
          const outcome = result.job as Record<string, unknown> | undefined
          const remotePlanId = String(outcome?.remote_plan_id ?? '')
          const confirmedExistingPlan = outcome?.status === 'blocked' && Number(outcome.submit_attempted) === 0 &&
            !remotePlanId && outcome.reason === `product 阶段：商品 ${plan.product_id} 在当前抖音号已有千川全域计划，请核对原计划归属和计划 ID`
          if (confirmedExistingPlan || String(result.error ?? '').includes(existingPlanSkipLabel)) {
            materialWaits.delete(plan.id)
            setExecutionProduct(plan.publish_queue_id, 'publish', 'skipped')
            continue
          }
          if (result.ok === false || outcome?.status !== 'published' || !/^\d{8,20}$/.test(remotePlanId)) {
            const reason = `${plan.product_name || plan.product_id}：${String(result.error ?? outcome?.reason ?? '尚未回读到唯一千川计划 ID')}`
            if (result.stage === 'plan_release') {
              setExecutionProduct(plan.publish_queue_id, 'confirm', 'batch_wait', reason)
              blockedCandidates.set(`${binding.qianchuan_account_id}:${plan.publish_queue_id}`, reason)
            } else if (result.stage === 'plan_materials') {
              setExecutionProduct(plan.publish_queue_id, 'prepare', 'waiting', reason)
              materialWaits.set(plan.id, reason)
            } else if (outcome?.status === 'needs_review') {
              setExecutionProduct(plan.publish_queue_id, 'publish', 'receipt', reason)
              blocked.push(reason)
            } else if (outcome?.status === 'ready' && /^千川页面尚未允许提交，等待新增可用素材/.test(String(outcome.reason ?? ''))) {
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
        if (result.productScoped === true && (result.manualActionRequired === true || uploadStatus === 'failed')) {
          const productKey = `${candidate.qianchuanAccountId}:${candidate.productId}`
          pausedUploadProducts.add(productKey)
          uploadWaitReasons.set(candidate.publishQueueId, uploadError)
          setExecutionProduct(candidate.publishQueueId, 'upload', 'blocked', uploadError)
          blocked.push(`${candidate.productName || candidate.productId} · ${uploadError}`)
          continue
        }
        if (result.stage === 'product_existing_plan' || uploadError.includes(existingPlanSkipLabel)) {
          materialWaits.delete(Number(candidate.existingPlanId))
          setExecutionProduct(candidate.publishQueueId, 'upload', 'skipped')
          continue
        }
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
        if (Number(result.parkedUploadPages) > 0 && confirmed.length) {
          setExecutionProduct(candidate.publishQueueId, 'upload', 'waiting',
            `本批已回读 ${confirmed.length} 条，旧批结果保留待核查`)
        }
        if (reviewCount || uploadStatus === 'rejected_quality') {
          const reviewReason = items.find((item) => item.status === 'needs_review' && item.error)?.error
          const reason = reviewCount
            ? `本批 ${confirmed.length} 条已回读、${reviewCount} 条待核查${reviewReason ? ` · ${reviewReason}` : ''}`
            : uploadError
          setExecutionProduct(candidate.publishQueueId, 'upload', 'blocked', reason)
          blocked.push(`${candidate.productName || candidate.productId} · ${reason}`)
        }
        if (['deferred', 'queued', 'retry_wait'].includes(uploadStatus)) {
          pausedUploadProducts.add(`${candidate.qianchuanAccountId}:${candidate.productId}`)
          uploadWaitReasons.set(candidate.publishQueueId, uploadError)
          setExecutionProduct(candidate.publishQueueId, 'upload', 'waiting', uploadError)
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
          // 未取得旧 running 的租约时保留等待，并定期再问主进程；不要永远卡在界面。
          const returnedRun = result.run as { status?: string } | undefined
          if (result.status === 'running' || (result.started === false && returnedRun?.status === 'running')) {
            preparedAtDownloadCount.delete(queueId)
            await sleep(5000)
          }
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
    const skipped = executionGroups.value.reduce((sum, group) => sum + group.skipped, 0)
    const awaitingReview = Object.values(executionProducts.value).filter((product) => product.state === 'review').length
    if (publishedCount || (attemptedPlanIds.size && !skipped)) {
      workflowMessage.value = blocked.length
        ? `已发布 ${publishedCount} 个计划；${blocked.slice(0, 3).join('；')}`
        : `已回读 ${publishedCount} 个千川计划 ID，计划发布完成。`
    } else if (skipped || awaitingReview) {
      workflowMessage.value = blocked.slice(0, 3).join('；')
    } else {
      workflowMessage.value = blocked.length
        ? blocked.slice(0, 3).join('；')
        : scheduledProducts.size
          ? `${scheduledProducts.size} 个商品已有定时或保留草稿；请在计划列表查看时间和状态。`
          : '当前没有可提交的计划，请查看素材状态。'
    }
    if (skipped) {
      workflowMessage.value = [workflowMessage.value, `已跳过 ${skipped} 件已有投放计划的商品。`].filter(Boolean).join(' ')
    }
    if (awaitingReview) {
      workflowMessage.value = [workflowMessage.value, `${awaitingReview} 件商品等待千川素材审核。`].filter(Boolean).join(' ')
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
let overviewRefreshTimer: ReturnType<typeof setInterval> | undefined
onMounted(() => {
  void refreshBindingGate()
  void loadExecutionSettings()
  void loadOverview()
  overviewRefreshTimer = setInterval(() => {
    if (!workflowBusy.value && document.visibilityState === 'visible') void loadOverview()
  }, 30_000)
})
onBeforeUnmount(() => {
  if (overviewRefreshTimer) clearInterval(overviewRefreshTimer)
  workflowViewClosed = true
  finishWorkflowLoginWait(false)
})
</script>

<template>
  <section class="qianchuan-workflow">
    <header class="workflow-heading">
      <div>
        <h1>千川投放</h1>
        <p class="workflow-intro">选好商品，确认预算，自动完成素材准备、上传和建计划。</p>
      </div>
      <div class="workflow-actions">
        <button class="btn" type="button" data-workspace-section-trigger="qc-publish-settings" data-workspace-section-stage="0" :disabled="workflowBusy || planActionBusy || previewLoading" @click="openSettingsDialog">投放设置</button>
        <details class="workflow-tools">
          <summary>更多工具</summary>
          <div class="workflow-tools-menu">
            <button class="btn" type="button" :disabled="workflowBusy" data-workspace-section-trigger="qc-upload-records qc-manual-assets" data-workspace-section-stage="0" @click="openMaterialsDialog">素材与上传详情</button>
            <button class="btn" type="button" @click="emit('navigate', '千川日志')">诊断日志</button>
            <button class="btn" type="button" @click="emit('open-qianchuan-accounts')">账号与登录</button>
          </div>
        </details>
        <button v-if="workflowView === 'plans' || workflowBusy || !savedTargets.length" class="btn primary" type="button" :disabled="previewLoading || executionSettingsLoading || executionSettingsSaving || planActionBusy"
          @click="executeSavedScope">
          {{ waitingForWorkflowLogin ? '查看登录提示' : workflowBusy ? '查看投放进度' : previewLoading ? '正在核对商品…' : !savedTargets.length ? '设置投放账号' : '开始投放' }}
        </button>
        <button v-else-if="!currentPreview" class="btn primary" type="button" :disabled="previewLoading || executionSettingsLoading || executionSettingsSaving || planActionBusy" @click="loadExecutionPreview">
          {{ previewLoading ? '正在读取商品…' : '查看可投商品' }}
        </button>
        <button v-else class="btn primary" type="button" :disabled="planActionBusy || previewLoading || !canStartPreviewedRun" @click="runWorkflow()">继续投放所列商品</button>
      </div>
    </header>

    <MaterialPipelineProgress />
    <p v-if="overviewUpdatedAt" class="workflow-intro" role="status">
      本机千川记录：{{ pipelineSummary.products }} 个商品 · 素材处理中 {{ pipelineSummary.processing }} ·
      素材备齐 {{ pipelineSummary.materialsReady }} · 已核验计划 {{ pipelineSummary.confirmedPlans }}。
      更新于 {{ overviewUpdatedAt }}；素材备齐不代表计划已发布，自动计划按已保存并开启的预算设置执行。
    </p>
    <p v-if="overviewError" class="workflow-intro" role="alert">进度读取失败：{{ overviewError }}</p>
    <div class="workflow-actions workflow-views" role="group" aria-label="千川投放流程">
      <button class="btn" type="button" :aria-pressed="workflowView === 'plans'" :disabled="workflowBusy || planActionBusy"
        data-workspace-section-trigger="qc-plan-list" data-workspace-section-stage="0"
        @click="selectWorkflowView('plans')">商品与计划</button>
      <button class="btn" type="button" :aria-pressed="workflowView === 'execution'" :disabled="planActionBusy"
        data-workspace-section-trigger="qc-execution qc-scope" data-workspace-section-stage="0"
        @click="selectWorkflowView('execution')">进度与结果{{ waitingForWorkflowLogin ? '（等待登录）' : workflowBusy ? '（进行中）' : '' }}</button>
      <small class="execution-scope-label">
        <template v-if="executionSettingsLoading">正在读取已保存的投放账号…</template>
        <template v-else-if="savedTargets.length">已保存 {{ savedTargets.length }} 个账号 · 当前可执行 {{ selectedBindings.length }} 个；设置可重复使用</template>
        <template v-else>首次使用先保存投放账号和预算</template>
      </small>
    </div>

    <div v-if="workflowView === 'plans' && (workflowProgress || workflowMessage)" class="workflow-feedback" aria-live="polite">
      {{ workflowProgress || workflowMessage }}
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
          <div><h2 id="qc-settings-title">千川投放设置</h2><p>保存账号、广告主和预算并开启自动发布后直接执行；配置变化时停止，手动计划仍需确认预算。不会自动开启佣金直投。</p></div>
          <button class="qc-settings-close" type="button" aria-label="关闭发布设置" @click="closeSettingsDialog">×</button>
        </header>
        <nav class="qc-settings-tabs" aria-label="千川发布设置分组">
          <button type="button" :class="{ active: settingsTab === 'plan' }" :aria-pressed="settingsTab === 'plan'" @click="settingsTab = 'plan'">计划设置</button>
          <button type="button" :class="{ active: settingsTab === 'upload' }" :aria-pressed="settingsTab === 'upload'" @click="settingsTab = 'upload'">上传设置</button>
          <button type="button" :class="{ active: settingsTab === 'limits' }" :aria-pressed="settingsTab === 'limits'" @click="settingsTab = 'limits'">额度与间隔</button>
        </nav>
        <div id="qianchuan-settings-content" class="qc-settings-content" data-workspace-section="qc-publish-settings">
          <section v-if="settingsDialogOpen && settingsTab === 'plan'" class="execution-settings" aria-labelledby="qc-execution-settings-title">
            <header class="execution-head">
              <div>
                <h3 id="qc-execution-settings-title">执行账号</h3>
                <small>按列表顺序执行已保存的账号及其绑定广告主。</small>
              </div>
              <button class="btn primary" type="button" :disabled="executionSettingsLoading || executionSettingsSaving"
                @click="saveExecutionSettings">{{ executionSettingsSaving ? '保存中…' : '保存执行账号' }}</button>
            </header>
            <p v-if="!bindingReady" class="qc-settings-empty">{{ bindingMessage }}</p>
            <div v-if="executionOptions.length" class="execution-options">
              <label v-for="binding in executionOptions" :key="binding.account_id" class="execution-option">
                <span class="execution-account">
                  <input type="checkbox" :checked="draftTargets.some((target) => matchesSavedBinding(binding, target))"
                    :disabled="executionSettingsLoading || executionSettingsSaving"
                    @change="toggleExecutionAccount(binding, ($event.target as HTMLInputElement).checked)" />
                  <strong>{{ binding.account_name }}</strong>
                </span>
                <small>{{ binding.principal_name || '千川主体' }} · 广告主 {{ binding.qc_id }}</small>
              </label>
            </div>
            <div v-for="target in unavailableDraftTargets" :key="target.accountId" class="execution-option execution-target-warning">
              <span><strong>{{ target.accountName }}</strong> · {{ unavailableTargetReason(target) }}</span>
              <button class="btn" type="button" :disabled="executionSettingsLoading || executionSettingsSaving" @click="removeDraftTarget(target.accountId)">移除</button>
            </div>
            <p v-if="executionSettingsError" class="preview-error" role="alert">{{ executionSettingsError }}</p>
            <small v-else-if="executionSettingsMessage" role="status">{{ executionSettingsMessage }}</small>
          </section>
        </div>
      </section>
    </Teleport>

    <div v-show="workflowView === 'execution'" class="qc-execution-workspace" data-workspace-section="qc-execution">
      <div v-if="!bindingReady" class="binding-gate">
        <strong>账号与广告主绑定</strong>
        <span>{{ bindingMessage }}</span>
        <button class="btn" type="button" @click="emit('open-qianchuan-accounts')">去绑定千川 ID</button>
      </div>

      <details v-if="unavailableSavedTargets.length && !bindingError" class="execution-panel execution-target-warning" open>
        <summary>{{ unavailableSavedTargets.length }} 个已保存账号将跳过</summary>
        <ul>
          <li v-for="target in unavailableSavedTargets" :key="target.accountId">{{ target.accountName }} · {{ unavailableTargetReason(target) }}</li>
        </ul>
      </details>

      <section class="execution-panel" aria-label="千川本轮执行范围">
        <header class="execution-head">
          <div>
            <h3>本轮执行范围</h3>
            <small v-if="selectedBindings.length">{{ selectedBindings.map((binding) => binding.account_name).join('、') }}</small>
          </div>
          <div class="workflow-actions">
            <label class="product-search">限定商品 ID
              <input v-model="productSearch" :disabled="workflowBusy || previewLoading" inputmode="numeric" maxlength="20" placeholder="留空处理所选账号的商品" @input="productSearch = productSearch.replace(/\D/g, '').slice(0, 20)" />
            </label>
            <button class="btn" type="button" :disabled="workflowBusy || planActionBusy || previewLoading || executionSettingsLoading || !savedTargets.length" @click="loadExecutionPreview">
              {{ previewLoading ? '正在读取商品…' : currentPreview ? '刷新商品' : '读取限定商品' }}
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

      <p v-if="!currentPreview && !executionGroups.length && !workflowBusy" class="execution-empty">
        {{ selectedBindings.length ? '可在顶部查看可投商品，也可回到商品列表投放单件商品。' : '请先在投放设置保存可执行的账号。' }}
      </p>
      <div ref="executionPanels" class="qc-execution-list" role="region" aria-label="本轮执行和本机商品" tabindex="0">
        <section v-if="currentPreview" class="execution-panel execution-preview-panel" aria-labelledby="qc-preview-title">
          <header class="execution-head">
            <div>
              <h2 id="qc-preview-title">本轮商品与预算</h2>
              <small>预计金额为当前可建和待素材商品的计划日预算合计。提交前会再次显示本轮的投放设置。</small>
            </div>
          </header>
          <div ref="previewList" class="product-list-scroll" role="region" aria-labelledby="qc-preview-title" tabindex="0">
            <details v-for="advertiser in currentPreview.advertisers.filter(section => !section.products.length || section.products.some(item => previewItems.has(item)))" :key="advertiser.binding.qc_id" class="execution-group" :open="currentPreview.advertisers.length === 1">
              <summary>
                <strong>{{ advertiser.binding.qc_name || '千川广告主' }} · {{ advertiser.binding.qc_id }}</strong>
                <span>{{ advertiser.products.length }} 件商品 · {{ advertiser.readyCount }} 件已具备本地条件 · {{ advertiser.materialCount }} 件待素材</span>
                <span>预计 {{ advertiser.readyCount + advertiser.materialCount }} 条计划 · 日预算合计 {{ advertiser.estimatedDailyBudget.toLocaleString('zh-CN') }} 元</span>
              </summary>
              <p v-if="!advertiser.products.length" class="execution-empty">所选范围内没有已确认抖音发布的商品。</p>
              <div v-for="item in advertiser.products.filter(product => previewItems.has(product))" :key="item.candidate.publishQueueId" class="execution-product product-list-lazy-row">
                <div>
                  <ProductSummary :product-id="item.candidate.productId" :title="item.candidate.productName"
                    :account-name="item.binding.account_name" :source="`千川主体 ${item.binding.principal_name || '#' + item.binding.principal_account_id}`" />
                </div>
                <div>
                  <span class="execution-status" :class="item.state">{{ previewStates[item.state] }}</span>
                  <small v-if="item.state === 'ready' || item.state === 'material'">
                    {{ item.candidate.deliveryMode || '控成本投放' }} · {{ item.candidate.videoSource === 'smart' ? '仅智能优选' : '智能优选 + 自选' }} · 日预算 {{ item.candidate.dailyBudgetYuan }} 元<template v-if="item.candidate.deliveryMode !== '放量投放'"> · 净成交 ROI {{ Number(item.candidate.roiTarget ?? 0).toFixed(2) }}</template>
                  </small>
                  <small v-if="item.candidate.materialReviewProgress">{{ reviewProgressText(item.candidate.materialReviewProgress) }}</small>
                  <small v-if="item.reason">{{ item.reason }}</small>
                  <div v-if="item.candidate.canSchedule || item.state === 'ready' || item.state === 'material'" class="workflow-actions preview-product-actions">
                    <button v-if="item.candidate.canSchedule" class="btn" type="button" :disabled="workflowBusy || planActionBusy || previewLoading"
                      @click="planView?.openSchedule(item.candidate.publishQueueId, item.candidate.qianchuanAccountId)">定时执行</button>
                    <button v-if="item.state === 'ready' || item.state === 'material'" class="btn primary" type="button" :disabled="workflowBusy || planActionBusy || previewLoading"
                      @click="runWorkflow(item.candidate.publishQueueId)">执行此商品</button>
                  </div>
                </div>
              </div>
            </details>
          </div>
          <ProductListPageSize label="本轮执行预览"
            v-bind="previewPager" @update:size="previewPage.setSize" @update:page="previewPage.setPage" />
        </section>

        <section v-if="executionGroups.length" class="execution-panel execution-progress-panel" aria-label="千川本轮执行进度">
          <header class="execution-head">
            <div>
              <h2>投放进度与结果</h2>
              <small v-if="activeProduct && workflowBusy">{{ activeProduct.name }} · {{ executionStages[activeProduct.stage] }}</small>
            </div>
            <strong>已回读 {{ executionGroups.reduce((sum, group) => sum + group.published, 0) }} 个计划 ID</strong>
          </header>
          <div v-if="Object.values(executionStopSummary).some(Boolean)" class="execution-stops">
            <strong>当前卡点</strong>
            <span v-if="executionStopSummary.issues">{{ executionStopSummary.issues }} 件有异常</span>
            <span v-if="executionStopSummary.queued">{{ executionStopSummary.queued }} 件有素材待上传</span>
            <span v-if="executionStopSummary.review">{{ executionStopSummary.review }} 件等待素材审核</span>
            <span v-if="executionStopSummary.confirmation">{{ executionStopSummary.confirmation }} 件待确认投放设置</span>
          </div>
          <ol class="execution-stages" aria-label="执行阶段">
            <li v-for="(name, stage) in executionStages" :key="stage" :class="{ current: workflowBusy && activeProduct?.stage === stage }">
              {{ name }}
            </li>
          </ol>
          <div ref="executionList" class="product-list-scroll execution-progress-list" role="region" aria-label="本轮执行进度商品列表" tabindex="0">
            <details v-for="group in executionGroups.filter(section => !section.products.length || section.products.some(item => executionItems.has(item)))"
              :key="group.binding.account_id" class="execution-group"
              :open="group.blocked > 0 || group.awaitingReview > 0 || group.awaitingBatch > 0 || group.awaitingReceipt > 0 || group.binding.account_id === activeProduct?.accountId">
              <summary>
                <strong>{{ group.binding.account_name }}</strong>
                <span>{{ group.binding.qc_name || '千川账户' }} · {{ group.binding.qc_id }}</span>
                <span>{{ group.products.length }} 件商品 · 本轮发布 {{ group.published }}<template v-if="group.blocked"> · 有异常 {{ group.blocked }}</template><template v-if="group.awaitingReview"> · 待审核 {{ group.awaitingReview }}</template><template v-if="group.awaitingBatch"> · 等待批次 {{ group.awaitingBatch }}</template><template v-if="group.awaitingReceipt"> · 回执待核查 {{ group.awaitingReceipt }}</template><template v-if="group.skipped"> · 已跳过 {{ group.skipped }}</template></span>
              </summary>
              <p v-if="!group.products.length" class="execution-empty">本轮范围内没有可处理商品。</p>
              <div v-for="item in group.products.filter(product => executionItems.has(product))" :key="item.queueId" class="execution-product product-list-lazy-row">
                <div>
                  <ProductSummary :product-id="item.productId" :title="item.name === item.productId ? '' : item.name"
                    :account-name="group.binding.account_name">
                    <small>发布队列 #{{ item.queueId }}</small>
                  </ProductSummary>
                  <small v-if="item.materialReviewProgress || item.materialCount || item.lastMaterialId">
                    {{ item.materialReviewProgress ? reviewProgressText(item.materialReviewProgress) : `可用素材 ${item.materialCount} 条` }}<template v-if="item.lastMaterialId"> · 本轮素材 ID {{ item.lastMaterialId }}</template>
                  </small>
                </div>
                <div class="execution-product-status">
                  <span class="execution-status" :class="item.state"><template v-if="item.state !== 'skipped'">{{ executionStages[item.stage] }} · </template>{{ executionStates[item.state] }}</span>
                  <small v-if="item.remotePlanId">千川计划 ID {{ item.remotePlanId }}</small>
                  <small v-if="item.upload && (item.upload.queued || item.upload.uploading || item.upload.needsReview || item.upload.failed)">
                    <template v-if="item.upload.queued">待上传 {{ item.upload.queued }} 条 </template>
                    <template v-if="item.upload.uploading">上传中 {{ item.upload.uploading }} 条 </template>
                    <template v-if="item.upload.needsReview">待核查 {{ item.upload.needsReview }} 条 </template>
                    <template v-if="item.upload.failed">失败 {{ item.upload.failed }} 条</template>
                  </small>
                  <small v-if="item.state === 'review'">等待千川审核并回读结果</small>
                </div>
                <div v-if="(!item.remotePlanId && item.reason) || item.upload?.issues.length ||
                  (item.downloadIssue && !item.reason.includes(item.downloadIssue))" class="execution-product-details">
                  <p v-if="!item.remotePlanId && item.reason" :class="{ 'execution-issue': item.state === 'blocked' }">{{ item.reason }}</p>
                  <p v-for="(issue, index) in item.upload?.issues" :key="index" class="execution-issue">
                    <b>{{ uploadStepLabels[issue.stage] || '千川素材上传' }} · {{ issue.count }} 条{{ issue.status === 'needs_review' ? '待核查' : '失败' }}</b>
                    <span> · {{ issue.reason }}</span>
                    <small v-if="issue.status === 'needs_review'">先核查对应素材的千川回执</small>
                    <small v-else-if="issue.stage === 'product_authorization'">请在千川核对商品投放授权</small>
                  </p>
                  <p v-if="item.downloadIssue && !item.reason.includes(item.downloadIssue)" class="execution-issue">
                    <b>百应补素材</b> · {{ item.downloadIssue }}
                  </p>
                </div>
              </div>
            </details>
          </div>
          <ProductListPageSize label="本轮执行进度" v-bind="executionPager" @update:size="executionPage.setSize" @update:page="executionPage.setPage" />
        </section>
        <details class="execution-panel qc-overview" aria-labelledby="qc-overview-title">
          <summary>查看本机历史记录</summary>
          <header class="execution-head qc-overview-head">
            <h2 id="qc-overview-title">本机商品与计划</h2>
            <div class="workflow-actions" role="group" aria-label="商品与计划状态">
              <button class="btn" type="button" :aria-pressed="overviewTab === 'pending'" @click="overviewTab = 'pending'">待投放商品</button>
              <button class="btn" type="button" :aria-pressed="overviewTab === 'published'" @click="overviewTab = 'published'">已发布计划</button>
              <button class="btn" type="button" :disabled="overviewLoading" @click="loadOverview">{{ overviewLoading ? '读取中…' : '刷新列表' }}</button>
            </div>
          </header>
          <div ref="overviewList" class="qc-overview-list" role="region" :tabindex="overviewRows.length ? 0 : undefined"
            :aria-label="overviewTab === 'pending' ? '待投放商品列表' : '已发布计划列表'">
            <p v-if="overviewError" class="preview-error" role="alert">读取本机商品与计划失败：{{ overviewError }}</p>
            <p v-else-if="!overviewRows.length" class="execution-empty" role="status">
              {{ overviewLoading ? '正在读取本机记录…' : overviewTab === 'pending' ? '暂无本机待投放记录。' : '暂无已回读计划 ID 的记录。' }}
            </p>
            <ul v-if="overviewRows.length" class="qc-overview-rows">
              <li v-for="row in visibleOverviewRows" :key="row.key" class="execution-product qc-overview-row product-list-lazy-row">
                <div>
                  <ProductSummary :product-id="row.productId" :title="row.productTitle" :source="row.identity" />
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
          </div>
          <ProductListPageSize :key="overviewTab" class="qc-overview-pager" :label="overviewTab === 'pending' ? '待投放商品' : '已发布计划'"
            v-bind="overviewPager" @update:size="applyOverviewPageSize" @update:page="overviewPage.setPage" />
        </details>
      </div>
    </div>

    <QianchuanPlansView ref="planView" :show-history="workflowView === 'plans'"
      :settings-dialog-open="settingsDialogOpen" :settings-tab="settingsTab"
      :load-products="loadPlanProducts" :can-execute-product="canExecutePlanProduct"
      @run-product="executePlanProduct"
      @action-busy="planActionBusy = $event" @schedule-message="reportScheduleMessage"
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
.qianchuan-workflow :deep(.plans-list-panel > .product-list-pager) { margin-top:auto; }
.workflow-heading { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
.workflow-heading h1 { margin:0; font-size:21px; }
.workflow-heading, .workflow-views { flex:0 0 auto; }
.workflow-views .btn[aria-pressed="true"] { color:var(--brand); border-color:var(--brand); background:var(--brand-soft); }
.qc-execution-workspace { display:flex; flex:1 1 auto; flex-direction:column; min-height:0; min-width:0; gap:7px; }
.qc-execution-workspace > :not(.qc-execution-list) { flex-shrink:0; }
.qc-execution-list { display:flex; flex:1 1 0; flex-direction:column; min-height:0; gap:8px; overflow:auto; overscroll-behavior:contain; scrollbar-gutter:stable; }
.execution-preview-panel { flex:1 0 0; min-height:200px; grid-template-rows:auto minmax(0,1fr) auto; }
.execution-preview-panel > .product-list-scroll { max-height:none; }
.execution-progress-panel { display:flex; flex:3 0 0; flex-direction:column; min-height:300px; }
.execution-progress-panel > :not(.execution-progress-list) { flex-shrink:0; }
.execution-progress-list { flex:1 1 auto; max-height:none; }
.execution-progress-panel .execution-head > div { min-width:0; overflow-wrap:anywhere; }
.preview-product-actions { margin-top:5px; }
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
.execution-stops { display:flex; flex-wrap:wrap; gap:4px 12px; padding:6px 8px; border-radius:var(--radius-control); background:#fff4dc; color:#785000; font-size:12px; }
.execution-head small, .execution-product small { display:block; margin-top:3px; color:var(--text-muted); font-size:11px; line-height:1.45; }
.execution-options { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr)); gap:6px 10px; }
.execution-option { display:flex; align-items:center; flex-wrap:wrap; justify-content:space-between; gap:5px 10px; min-width:0; border:1px solid var(--border); border-radius:var(--radius-control); padding:6px 9px; }
.execution-account { display:flex; align-items:center; gap:6px; min-width:0; font-size:12px; }
.execution-account input { accent-color:var(--brand); }
.execution-stages { list-style:none; display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:6px; margin:0; padding:0; }
.execution-stages li { padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-control); font-size:12px; color:var(--text-muted); }
.execution-stages .current { background:var(--brand-soft); color:var(--brand); font-weight:600; }
.execution-group { border:1px solid var(--border); border-radius:var(--radius-control); }
.execution-group summary { padding:7px 10px; cursor:pointer; overflow-wrap:anywhere; }
.execution-group summary > span { margin-inline-start:9px; font-size:12px; color:var(--text-muted); }
.execution-product { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:9px; padding:7px 10px; border-top:1px solid var(--border); font-size:12px; overflow-wrap:anywhere; }
.execution-progress-panel .execution-product { grid-template-columns:minmax(0,1fr) minmax(130px,30%); row-gap:6px; }
.execution-progress-panel .execution-product > div { min-width:0; }
.execution-product-details { grid-column:1/-1; display:grid; gap:5px; font-size:13px; line-height:1.5; color:var(--text-muted); }
.execution-product-details > p { margin:0; white-space:pre-line; }
.execution-status { color:var(--text); }
.execution-status.running, .execution-status.ready, .execution-status.published { color:var(--brand); }
.execution-status.blocked { color:#a6382f; }
.execution-product-status { min-width:0; }
.execution-issue { margin:4px 0 0; color:#a6382f; line-height:1.45; }
.execution-empty { margin:0; padding:6px 10px 9px; color:var(--text-muted); font-size:12px; }
.preview-error { margin:0; color:#a6382f; font-size:12px; }
@media (max-width:640px) {
  .execution-stages { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .execution-product, .execution-progress-panel .execution-product { grid-template-columns:minmax(0,1fr); }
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
.qc-settings-content { display:flex; flex:1 1 auto; flex-direction:column; gap:10px; min-height:0; overflow:auto; padding:14px 18px 18px; }
.execution-settings { display:flex; flex:0 0 auto; flex-direction:column; gap:9px; padding:12px; border:1px solid var(--border); border-radius:var(--radius); background:var(--bg-panel); }
.execution-settings h3, .execution-head h3 { margin:0; font-size:14px; }
.execution-settings small { color:var(--text-muted); }
.execution-settings label { cursor:pointer; flex-wrap:wrap; }
.execution-target-warning { color:#a6382f; font-size:12px; }
.execution-target-warning ul { margin:7px 0 0; padding-left:18px; max-height:22vh; overflow:auto; }
.qc-settings-empty { margin:0; padding:14px; border:1px solid var(--border); border-radius:var(--radius); background:var(--bg-app); color:var(--text-muted); font-size:13px; }
.qianchuan-workflow { gap:6px; padding:2px 4px 6px; }
.workflow-heading, .workflow-actions { gap:6px; }
.workflow-heading h1 { line-height:1.25; }
.workflow-heading .btn, .workflow-views .btn, .binding-gate .btn, .execution-head .btn { min-height:28px; padding:3px 9px; }
.qc-execution-workspace { gap:5px; }
.qc-overview { flex:1 0 0; grid-template-columns:minmax(0,1fr); grid-template-rows:auto minmax(0,1fr) auto; min-height:116px; overflow:hidden; }
.qc-overview-head { padding:6px 9px; background:var(--bg-panel); }
.qc-overview-head .btn[aria-pressed="true"] { color:var(--brand); background:var(--brand-soft); border-color:var(--brand); }
.qc-overview-list { min-height:0; overflow:auto; overscroll-behavior:contain; }
.qc-overview-list .preview-error { padding:0 9px 6px; overflow-wrap:anywhere; }
.qc-overview-pager { border-top:1px solid var(--border); padding-inline:9px; }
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
.workflow-intro { margin:4px 0 0; color:var(--text-muted); font-size:12px; line-height:1.5; }
.workflow-tools { position:relative; }
.workflow-tools > summary { padding:5px 9px; font-size:12px; cursor:pointer; color:var(--text-muted); }
.workflow-tools-menu { position:absolute; top:100%; right:0; z-index:20; display:grid; gap:6px; width:180px; padding:10px; background:var(--bg-panel); border:1px solid var(--border); border-radius:var(--radius-control); box-shadow:0 6px 18px rgb(15 23 42 / 12%); }
.qc-overview > summary { cursor:pointer; color:var(--text-muted); padding:6px 9px; font-size:12px; }
.execution-panel.qc-overview:not([open]) { display:block; flex:0 0 auto; min-height:0; }
.execution-panel.qc-overview[open] { display:block; flex:0 0 auto; }
.qc-overview[open] > .qc-overview-list { max-height:300px; }
@media (max-width:640px) { .workflow-heading > div { min-width:0; } .workflow-heading > .workflow-actions { width:100%; } .workflow-heading > .workflow-actions > .primary { flex:1; } .workflow-tools-menu { right:auto; left:0; } }
</style>
