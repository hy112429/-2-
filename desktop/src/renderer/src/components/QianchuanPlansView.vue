<script setup lang="ts">
import ProductListPageSize from './ProductListPageSize.vue'
import ProductSummary from './ProductSummary.vue'
import { useProductListPage } from './ProductListPageSize.vue'
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useAppRefresh } from '../utils/app_refresh'

interface Target {
  account_id: number
  account_name: string
  account_status: string
  qianchuan_account_id: number | null
  principal_account_id: number | null
  target_ready?: boolean
  qc_name: string | null
  qc_id: string | null
}
interface PlanJob {
  id: number
  publish_queue_id: number
  submit_attempted: number
  scheduled_at: string
  schedule_state: string
  account_id: number
  qianchuan_account_id: number
  advertiser_id: string
  product_id: string
  product_name: string
  plan_name: string
  creation_source?: string
  daily_budget_yuan: number
  strategy_snapshot_json?: string
  execution_strategy_json?: string
  material_ids_json: string
  selected_material_ids_json: string
  status: string
  remote_plan_id: string
  commission_rate: number
  roi_target: number
  reason: string
  screenshot_path: string
  supplement_progress?: SupplementProgress
}
interface PlanSupplement {
  id: number
  remote_material_id: string
  status: string
  scheduled_at: string
  reason: string
  screenshot_path: string
}
interface SupplementProgress {
  target: number
  confirmed: number
  remaining: number
  latestUploadAt: string
  eligibleAt: string
  nextAt: string
  baselinePending: boolean
  state: string
  reason: string
  uploadedCount: number
  pendingUploadCount: number
  eligibleCount: number
  tasks: PlanSupplement[]
}

interface PlanProductCandidate {
  publishQueueId: number
  accountId: number
  qianchuanAccountId: number
  advertiserId: string
  productId: string
  productName: string
  state: 'ready' | 'material' | 'review' | 'existing' | 'scheduled' | 'blocked' | 'skipped'
  scheduleState?: string
  reason: string
  materialProgress: string
  dailyBudgetYuan?: number
  deliveryMode?: string
  roiTarget?: number
  canSchedule: boolean
}

const props = defineProps<{
  showHistory: boolean
  settingsDialogOpen: boolean
  settingsTab: 'plan' | 'upload' | 'limits'
  loadProducts: (accountId: number, qianchuanAccountId: number) => Promise<PlanProductCandidate[]>
  canExecuteProduct: (accountId: number, qianchuanAccountId: number) => boolean
}>()
const emit = defineEmits<{
  (event: 'open-qianchuan-accounts'): void
  (event: 'action-busy', active: boolean): void
  (event: 'schedule-message', message: string, saved: boolean): void
  (event: 'run-product', queueId: number, accountId: number, qianchuanAccountId: number, productId: string): void
}>()
const targets = ref<Target[]>([])
const accountId = ref(0)
const qianchuanAccountId = ref(0)
const plans = ref<PlanJob[]>([])
const candidateRows = ref<PlanProductCandidate[]>([])
const planStatus = ref('')
const planSearch = ref('')
const productLoading = ref(false)
const productError = ref('')
const supplementEnabled = ref<boolean | null>(null)
const loading = ref(false)
const busy = ref(false)
const message = ref('')
const refreshedAt = ref('')
const settingsDirty = ref(false)
interface PlanStrategy {
  delivery_mode: string
  video_source: string
  review_before_publish?: number
  daily_budget_yuan: number
  long_running: number
  smart_coupon: number
  home_visibility: string
  delivery_start_date: string
  delivery_end_date: string
  commission_rate: number
  roi_target: number
}
interface ScheduleSummary extends PlanStrategy {
  publish_queue_id: number
  qianchuan_account_id: number
  product_id: string
  advertiser_id: string
}
type StrategyKey = 'cost_custom' | 'cost_smart' | 'scale_custom' | 'scale_smart'
type BatchSettingsPayload = Parameters<typeof window.api.qianchuan.applyBatchPlanSettings>[0]
interface BatchSettingsAccount {
  id: number
  name: string
  advertiserId: string
  accountNames: string[]
  targets: BatchSettingsPayload['targets']
}
const activeStrategy = ref<StrategyKey>('cost_custom')
const editingStrategy = ref<StrategyKey>('cost_custom')
const savedEnabled = ref(false)
const profiles = ref<Partial<Record<StrategyKey, Record<string, unknown>>>>({})
const isCost = computed(() => editingStrategy.value.startsWith('cost_'))
const usesCustom = computed(() => editingStrategy.value.endsWith('_custom'))
const scheduleDialog = ref<{ snapshot: ScheduleSummary; confirmationJson: string; productName: string; accountName: string; qcName: string } | null>(null)
const scheduleTime = ref('')
const scheduleError = ref('')
const schedulePanel = ref<HTMLElement>()
const scheduleMinimum = ref('')
const batchSettingsDialog = ref<{
  accounts: BatchSettingsAccount[]
  parameters: Omit<BatchSettingsPayload, 'targets' | 'strategyKey'> & { strategyKey: StrategyKey }
} | null>(null)
const batchSettingsPanel = ref<HTMLElement>()
const batchSettingsSelected = ref<number[]>([])
const batchSettingsError = ref('')
const settings = reactive({
  enabled: false,
  dailyBudgetYuan: 0,
  videoSource: 'uploaded',
  reviewBeforePublish: false,
  longRunning: true,
  smartCoupon: true,
  aigcEnabled: false,
  roiOverride: '' as number | '',
  deliveryStartDate: '',
  deliveryEndDate: '',
  homeVisibility: ''
})

function keyOf(profile: Record<string, unknown>): StrategyKey {
  const mode = profile.delivery_mode === '放量投放' ? 'scale' : 'cost'
  const material = profile.video_source === 'smart' ? 'smart' : 'custom'
  return `${mode}_${material}`
}
function strategyName(key: StrategyKey): string {
  return `${key.startsWith('cost_') ? '控成本投放' : '放量投放'} · ${key.endsWith('_custom') ? '智能优选 + 自选' : '仅智能优选'}`
}
function strategyDate(strategy: PlanStrategy): string {
  return strategy.long_running ? '从执行日起长期投放' : `${strategy.delivery_start_date} 至 ${strategy.delivery_end_date}`
}
function applyProfile(key: StrategyKey): void {
  editingStrategy.value = key
  const profile = profiles.value[key] ?? {}
  settings.enabled = savedEnabled.value
  settings.dailyBudgetYuan = Number(profile.daily_budget_yuan ?? 0)
  settings.videoSource = ['uploaded', 'my_video', 'both'].includes(String(profile.video_source))
    ? String(profile.video_source) : 'uploaded'
  settings.reviewBeforePublish = Number(profile.review_before_publish ?? 0) === 1
  settings.longRunning = Number(profile.long_running ?? 1) === 1
  settings.smartCoupon = Number(profile.smart_coupon ?? 1) === 1
  settings.aigcEnabled = Number(profile.aigc_enabled ?? 0) === 1
  settings.roiOverride = Number(profile.roi_override ?? 0) || ''
  settings.deliveryStartDate = String(profile.delivery_start_date ?? '')
  settings.deliveryEndDate = String(profile.delivery_end_date ?? '')
  settings.homeVisibility = String(profile.home_visibility ?? '')
  settingsDirty.value = false
}
function changeStrategy(event: Event, field: 'mode' | 'material'): void {
  const input = event.target as HTMLSelectElement
  const mode = field === 'mode' ? (input.value === 'scale' ? 'scale' : 'cost') : isCost.value ? 'cost' : 'scale'
  const material = field === 'material' ? (input.value === 'smart' ? 'smart' : 'custom') : usesCustom.value ? 'custom' : 'smart'
  const next: StrategyKey = `${mode}_${material}`
  if (next === editingStrategy.value) return
  if (settingsDirty.value && !window.confirm('当前组合有未保存的修改，切换组合？')) {
    input.value = field === 'mode' ? (isCost.value ? 'cost' : 'scale') : (usesCustom.value ? 'custom' : 'smart')
    return
  }
  applyProfile(next)
}

const activeAccounts = computed(() => [...new Map(targets.value
  .filter(row => row.qianchuan_account_id && row.account_status === 'active' && row.target_ready === true)
  .map(row => [row.account_id, { id: row.account_id, name: row.account_name }])).values()])
const linkedTargets = computed(() => targets.value.filter(row =>
  row.account_id === accountId.value && row.qianchuan_account_id && row.account_status === 'active' && row.target_ready === true))
const selectedBinding = computed(() => linkedTargets.value.find(row => row.qianchuan_account_id === qianchuanAccountId.value))
const selectedQcName = computed(() => selectedBinding.value?.qc_name || selectedBinding.value?.qc_id || `千川账户 ${qianchuanAccountId.value}`)
const batchSettingsSummary = computed(() => {
  const parameters = batchSettingsDialog.value?.parameters
  if (!parameters) return []
  const isCustom = parameters.strategyKey.endsWith('_custom')
  const sourceLabels: Record<string, string> = { uploaded: '计划页上传的视频', my_video: '我的视频（已发布作品）', both: '计划页上传视频并选我的视频' }
  const visibilityLabels: Record<string, string> = { '': '平台默认', first: '仅首次展示可见', always: '主页始终可见' }
  return [
    { name: '执行组合', value: strategyName(parameters.strategyKey) },
    { name: '日预算', value: `${parameters.dailyBudgetYuan} 元／账户` },
    { name: '投放时间', value: parameters.longRunning ? '从执行日起长期投放' : `${parameters.deliveryStartDate || '未设置'} 至 ${parameters.deliveryEndDate || '未设置'}` },
    { name: '净成交 ROI 目标', value: parameters.strategyKey.startsWith('cost_') ? String(parameters.roiOverride || '按商品佣金率计算保本 ROI') : '放量投放，不设置' },
    { name: '智能优惠券', value: parameters.smartCoupon ? '开启' : '关闭' },
    { name: 'AIGC 动态创意', value: parameters.aigcEnabled ? '开启' : '关闭' },
    { name: '素材执行模式', value: isCustom ? parameters.reviewBeforePublish ? '审核后投放' : '现有流程' : '仅智能优选' },
    { name: '自选素材来源', value: isCustom ? sourceLabels[parameters.videoSource] : '没有自选素材' },
    { name: '抖音主页可见性', value: visibilityLabels[parameters.homeVisibility] }
  ]
})
const productStatusLabels = {
  needs_review: '需要核查回执', blocked: '需要处理', submitting: '发布中', confirm_required: '定时待确认',
  scheduled: '已定时', ready: '待确认预算', candidate_ready: '可投放', material: '需准备素材',
  review: '素材审核中', published: '已发布', skipped: '已有投放计划'
}
type ProductStatus = keyof typeof productStatusLabels
const productStatusOrder = Object.keys(productStatusLabels) as ProductStatus[]

function planProductStatus(plan: PlanJob): ProductStatus {
  if (plan.status === 'published') return /^\d{8,20}$/.test(plan.remote_plan_id?.trim() ?? '') ? 'published' : 'needs_review'
  if (plan.status === 'needs_review' || plan.status === 'submitting') return plan.status
  if (plan.schedule_state === 'scheduled' || plan.schedule_state === 'confirm_required') return plan.schedule_state
  if (plan.status === 'ready' && plan.reason?.startsWith('千川页面尚未允许提交，等待新增可用素材。')) return 'material'
  return plan.status === 'ready' ? 'ready' : 'blocked'
}

function candidateStatus(candidate: PlanProductCandidate): ProductStatus {
  if (candidate.state === 'scheduled' && candidate.scheduleState === 'confirm_required') return 'confirm_required'
  return ({ ready: 'candidate_ready', material: 'material', review: 'review', existing: 'skipped',
    scheduled: 'scheduled', blocked: 'blocked', skipped: 'skipped' } as const)[candidate.state]
}

interface ProductGroup {
  key: string
  productId: string
  productName: string
  advertiserId: string
  plans: PlanJob[]
  candidates: PlanProductCandidate[]
}

const productGroups = computed(() => {
  const groups = new Map<string, ProductGroup>()
  function getGroup(account: number, advertiser: string, product: string, name: string): ProductGroup {
    const key = JSON.stringify([account, advertiser, product])
    const row = groups.get(key) ?? { key, productId: product, productName: name || product,
      advertiserId: advertiser, plans: [], candidates: [] }
    groups.set(key, row)
    return row
  }
  for (const plan of plans.value) {
    if (plan.account_id !== accountId.value || plan.qianchuan_account_id !== qianchuanAccountId.value) continue
    const product = plan.product_id || `计划 #${plan.id}`
    getGroup(plan.account_id, plan.advertiser_id, product, plan.product_name || plan.plan_name).plans.push(plan)
  }
  for (const candidate of candidateRows.value) {
    if (candidate.accountId !== accountId.value || candidate.qianchuanAccountId !== qianchuanAccountId.value) continue
    const row = getGroup(candidate.accountId, candidate.advertiserId, candidate.productId, candidate.productName)
    if (!row.plans.some(plan => plan.publish_queue_id === candidate.publishQueueId)) row.candidates.push(candidate)
  }
  return [...groups.values()]
})
const filteredProducts = computed(() => {
  const search = planSearch.value.trim().toLocaleLowerCase()
  return productGroups.value.flatMap(group => {
    if (search && ![group.productId, group.productName, ...group.plans.map(plan => plan.plan_name)]
      .some(value => value.toLocaleLowerCase().includes(search))) return []
    const states = new Set([...group.plans.map(planProductStatus), ...group.candidates.map(candidateStatus)])
    const status = planStatus.value
      ? productStatusOrder.find(key => key === planStatus.value && states.has(key))
      : productStatusOrder.find(key => states.has(key))
    if (!status) return []
    const candidate = group.candidates.find(row => candidateStatus(row) === status) ?? group.candidates[0]
    return [{ ...group, status, candidate }]
  })
})
const productPage = useProductListPage(filteredProducts)
const { items: visibleProducts, bind: productPager, list: productList } = productPage
watch([planStatus, planSearch], () => productPage.setPage(1))

function rows<T>(data: Record<string, unknown>): T[] { return Array.isArray(data.rows) ? data.rows as T[] : [] }
function checked(data: Record<string, unknown>): Record<string, unknown> {
  if (data.ok === false) throw new Error(String(data.error ?? '操作失败'))
  return data
}
function supplementStatusText(status: string): string {
  return ({
    scheduled: '等待追加', ready: '已到期', appending: '正在追加', applied: '已回读追加成功',
    already_present: '原计划已包含', target_met: '平台确认已达标', complete: '已补足',
    waiting_slot: '等待名额', waiting_material: '等待可用素材', held: '旧任务待核查',
    blocked: '追加受阻', needs_review: '保存结果待核查', disabled: '自动补料已关闭',
    not_applicable: '仅智能优选'
  } as Record<string, string>)[status] ?? status
}
function materialIds(value: string | undefined): string[] {
  try {
    const parsed = JSON.parse(value || '[]')
    return Array.isArray(parsed) ? parsed.map(String) : []
  } catch { return [] }
}
function planMaterialIds(plan: PlanJob): string[] {
  const selected = materialIds(plan.selected_material_ids_json)
  return selected.length ? selected : materialIds(plan.material_ids_json)
}
function planMaterialLabel(plan: PlanJob): string {
  return materialIds(plan.selected_material_ids_json).length ? '千川已选素材 ID' : '待选素材 ID'
}
function planStrategy(plan: PlanJob): PlanStrategy {
  const data = JSON.parse(plan.execution_strategy_json ?? plan.strategy_snapshot_json ?? '{}') as Partial<PlanStrategy>
  return {
    delivery_mode: '控成本投放', video_source: 'uploaded', long_running: 1,
    delivery_start_date: '', delivery_end_date: '', home_visibility: '', smart_coupon: 1,
    daily_budget_yuan: plan.daily_budget_yuan, commission_rate: plan.commission_rate, roi_target: plan.roi_target,
    ...data
  }
}
function strategySummary(strategy: PlanStrategy): string {
  const materials = ({
    smart: '仅智能优选', uploaded: '智能优选 + 自选上传视频',
    my_video: '智能优选 + 自选已发布视频', both: '智能优选 + 自选上传与已发布视频'
  } as Record<string, string>)[strategy.video_source] ?? '素材方式待确认'
  const roi = strategy.delivery_mode === '控成本投放'
    ? ` · 净成交 ROI ${Number(strategy.roi_target).toFixed(2)} · 智能优惠券${strategy.smart_coupon ? '开启' : '关闭'}` : ''
  const visibility = strategy.video_source === 'smart' ? '' : ` · 主页可见性${strategy.home_visibility === 'first'
    ? '仅首次展示可见' : strategy.home_visibility === 'always' ? '始终可见' : '沿用平台默认'}`
  const review = strategy.review_before_publish ? ' · 审核后投放' : ''
  return `${strategy.delivery_mode} · ${materials}${review} · 日预算 ${strategy.daily_budget_yuan} 元 · ${strategyDate(strategy)}${roi}${visibility}`
}

function beijingInput(value = Date.now()): string {
  return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
    .format(new Date(value)).replace(' ', 'T')
}
function scheduleLabel(plan: PlanJob): string {
  if (plan.schedule_state === 'confirm_required') return '定时已暂停，需重新确认'
  if (plan.schedule_state === 'cancelled') return '定时已取消，保留手动草稿'
  if (plan.schedule_state === 'completed') return `定时提交已完成 · ${plan.scheduled_at.replace('T', ' ')}（北京时间）`
  return plan.schedule_state === 'scheduled' ? `定时提交 · ${plan.scheduled_at.replace('T', ' ')}（北京时间）` : ''
}
function canEditSchedule(plan: PlanJob): boolean {
  return ['ready', 'blocked'].includes(plan.status) && !plan.submit_attempted && !plan.remote_plan_id && ![38, 39, 42].includes(plan.publish_queue_id)
}
function reportScheduleMessage(text: string, saved = false): void {
  message.value = text
  emit('schedule-message', text, saved)
}
async function openSchedule(queueId: number, qcId: number, existingTime = ''): Promise<void> {
  if (busy.value || scheduleDialog.value) return
  if (settingsDirty.value) { reportScheduleMessage('请先保存计划设置，再确认定时摘要。'); return }
  busy.value = true
  try {
    const data = checked(await window.api.qianchuan.planScheduleContext({ publishQueueId: queueId, qianchuanAccountId: qcId }))
    scheduleDialog.value = {
      snapshot: data.snapshot as ScheduleSummary, confirmationJson: String(data.confirmationJson),
      productName: String(data.productName || ''), accountName: String(data.accountName || ''), qcName: String(data.qcName || '')
    }
    scheduleMinimum.value = beijingInput(Date.now() + 60_000)
    scheduleTime.value = existingTime && Date.parse(existingTime) > Date.now()
      ? beijingInput(Date.parse(existingTime)) : beijingInput(Date.now() + 5 * 60_000)
    scheduleError.value = ''
    void nextTick(() => schedulePanel.value?.focus())
  } catch (error) { reportScheduleMessage(error instanceof Error ? error.message : String(error)) }
  finally { busy.value = false }
}
defineExpose({ openSchedule })

async function saveSchedule(): Promise<void> {
  const dialog = scheduleDialog.value
  if (!dialog || busy.value) return
  const scheduledAt = `${scheduleTime.value}:00+08:00`
  if (!scheduleTime.value || !Number.isFinite(Date.parse(scheduledAt)) || Date.parse(scheduledAt) <= Date.now()) {
    scheduleError.value = '请选择未来的北京时间。'; return
  }
  busy.value = true
  try {
    checked(await window.api.qianchuan.savePlanSchedule({ publishQueueId: dialog.snapshot.publish_queue_id,
      qianchuanAccountId: dialog.snapshot.qianchuan_account_id, scheduledAt, confirmationJson: dialog.confirmationJson }))
    scheduleDialog.value = null
    reportScheduleMessage('定时已保存，到设定时间且条件就绪后自动提交。', true)
    await refreshPlanData(false)
  } catch (error) { scheduleError.value = error instanceof Error ? error.message : String(error) }
  finally { busy.value = false }
}
async function cancelSchedule(plan: PlanJob): Promise<void> {
  if (busy.value || !confirm(`取消商品 ${plan.product_id} 的定时提交？\n草稿和已确认素材将保留，之后需手动发布或重新设置定时。`)) return
  busy.value = true
  try {
    checked(await window.api.qianchuan.cancelPlanSchedule(plan.id))
    message.value = '定时已取消，保留手动草稿。'
    await refreshPlanData(false)
  } catch (error) { message.value = error instanceof Error ? error.message : String(error) }
  finally { busy.value = false }
}

async function loadTargets(): Promise<void> {
  targets.value = rows<Target>(checked(await window.api.qianchuan.uploadTargets()))
  if (!activeAccounts.value.some(row => row.id === accountId.value)) accountId.value = activeAccounts.value[0]?.id ?? 0
}

let planPageRequest = 0
async function refreshPlanPage(): Promise<void> {
  if (!props.showHistory || !selectedBinding.value) return
  const request = ++planPageRequest
  const account = accountId.value
  const qianchuanAccount = qianchuanAccountId.value
  productLoading.value = true
  productError.value = ''
  const [history, candidates] = await Promise.allSettled([
    window.api.qianchuan.planJobs({ qianchuanAccountId: qianchuanAccount, accountId: account, allRows: true })
      .then(result => rows<PlanJob>(checked(result))),
    props.loadProducts(account, qianchuanAccount)
  ])
  if (request !== planPageRequest) return
  productLoading.value = false
  if (account !== accountId.value || qianchuanAccount !== qianchuanAccountId.value) return
  const errors: string[] = []
  if (history.status === 'fulfilled') {
    const supplement = new Map(plans.value.filter(plan => plan.supplement_progress).map(plan => [plan.id, plan.supplement_progress]))
    plans.value = history.value.map(plan => ({ ...plan, supplement_progress: supplement.get(plan.id) }))
  } else errors.push(`计划读取失败：${String(history.reason)}`)
  if (candidates.status === 'fulfilled') candidateRows.value = candidates.value
  else errors.push(`待建商品读取失败：${String(candidates.reason)}`)
  productError.value = errors.join('；')
}

const supplementLoading = new Set<number>()
async function loadSupplementOnToggle(event: Event, plan: PlanJob): Promise<void> {
  if (!(event.currentTarget as HTMLDetailsElement).open || supplementLoading.has(plan.id)) return
  const offset = plans.value.findIndex(row => row.id === plan.id)
  if (offset < 0) return
  supplementLoading.add(plan.id)
  try {
    const result = checked(await window.api.qianchuan.planJobs({
      accountId: plan.account_id, qianchuanAccountId: plan.qianchuan_account_id, offset, limit: 1, includeSupplementProgress: true
    }))
    const updated = rows<PlanJob>(result)[0]
    if (updated?.id === plan.id) {
      plans.value = plans.value.map(row => row.id === plan.id ? { ...row, supplement_progress: updated.supplement_progress } : row)
    } else message.value = '计划列表已更新，请刷新后查看补料进度。'
  } catch (error) { message.value = error instanceof Error ? error.message : String(error) }
  finally { supplementLoading.delete(plan.id) }
}

async function refreshPlanData(updateSettings = true): Promise<void> {
  if (!accountId.value || !qianchuanAccountId.value || !selectedBinding.value) {
    plans.value = []
    candidateRows.value = []
    supplementEnabled.value = null
    return
  }
  const account = accountId.value
  const qianchuanAccount = qianchuanAccountId.value
  const [config] = await Promise.all([
    window.api.qianchuan.planSettings(qianchuanAccount),
    refreshPlanPage()
  ])
  if (account !== accountId.value || qianchuanAccount !== qianchuanAccountId.value) return
  const saved = checked(config).settings as Record<string, unknown>
  supplementEnabled.value = Number(saved.supplement_enabled) === 1
  if (updateSettings && !settingsDirty.value) {
    activeStrategy.value = keyOf(saved)
    savedEnabled.value = Number(saved.enabled ?? 0) === 1
    profiles.value = { ...JSON.parse(String(saved.strategy_profiles_json ?? '{}')),
      [activeStrategy.value]: saved }
    applyProfile(activeStrategy.value)
  }
}

async function toggleSupplement(): Promise<void> {
  const qcId = qianchuanAccountId.value
  if (!qcId || busy.value || supplementEnabled.value === null) return
  const enabled = !supplementEnabled.value
  busy.value = true
  try {
    const result = checked(await window.api.qianchuan.saveSupplementSettings(qcId, enabled))
    if (qcId !== qianchuanAccountId.value) return
    const saved = result.settings as Record<string, unknown>
    supplementEnabled.value = Number(saved.supplement_enabled) === 1
    message.value = supplementEnabled.value ? '已开启自动补料' : '已关闭自动补料'
    await refreshPlanPage()
  } catch (error) { message.value = error instanceof Error ? error.message : String(error) }
  finally { busy.value = false }
}

async function refresh(): Promise<void> {
  loading.value = true
  try {
    await loadTargets()
    if (!linkedTargets.value.some(row => row.qianchuan_account_id === qianchuanAccountId.value)) {
      qianchuanAccountId.value = Number(linkedTargets.value[0]?.qianchuan_account_id ?? 0)
    }
    await refreshPlanData()
    refreshedAt.value = new Date().toLocaleTimeString('zh-CN')
    message.value = ''
  } catch (error) {
    message.value = error instanceof Error ? error.message : String(error)
  } finally { loading.value = false }
}

async function saveSettings(activate: boolean): Promise<void> {
  const qcId = qianchuanAccountId.value
  if (!qcId || busy.value) return
  if (activate && settings.dailyBudgetYuan < 50 && (settings.enabled || editingStrategy.value !== activeStrategy.value)) {
    message.value = '请填写至少 50 元日预算后再应用组合。'
    return
  }
  if (activate && settings.enabled && !window.confirm(
    `为「${selectedQcName.value}」启用 ${strategyName(editingStrategy.value)}${usesCustom.value && settings.reviewBeforePublish ? ' · 审核后投放' : ''}，日预算 ${settings.dailyBudgetYuan} 元。符合条件的新商品将自动提交付费计划。确认应用？`
  )) return
  busy.value = true
  try {
    const key = editingStrategy.value
    const reply = checked(await window.api.qianchuan.savePlanSettings({
      qianchuanAccountId: qcId, ...settings, strategyKey: key, activateStrategy: activate,
      reviewBeforePublish: usesCustom.value && settings.reviewBeforePublish,
      videoSource: usesCustom.value && settings.reviewBeforePublish ? 'uploaded' : settings.videoSource
    }))
    const saved = reply.settings as Record<string, unknown>
    activeStrategy.value = keyOf(saved)
    savedEnabled.value = Number(saved.enabled ?? 0) === 1
    profiles.value = { ...JSON.parse(String(saved.strategy_profiles_json ?? '{}')),
      [activeStrategy.value]: saved }
    applyProfile(key)
    await refreshPlanData(false)
    message.value = activate ? `已应用 ${strategyName(key)}` : `已保存 ${strategyName(key)}`
  } catch (error) { message.value = error instanceof Error ? error.message : String(error) }
  finally { busy.value = false }
}

async function openBatchSettings(): Promise<void> {
  if (busy.value || loading.value) return
  const accounts = new Map<number, BatchSettingsAccount>()
  for (const row of targets.value) {
    const qcId = row.qianchuan_account_id
    const principalId = row.principal_account_id
    const advertiserId = row.qc_id?.trim()
    if (!row.target_ready || row.account_status !== 'active' || !qcId || !principalId || !advertiserId) continue
    const account = accounts.get(qcId) ?? {
      id: qcId, name: row.qc_name || `千川账户 ${qcId}`, advertiserId, accountNames: [], targets: []
    }
    account.accountNames.push(`${row.account_name}（${row.account_id}）`)
    account.targets.push({ accountId: row.account_id, qianchuanAccountId: qcId, principalAccountId: principalId, advertiserId })
    accounts.set(qcId, account)
  }
  if (!accounts.size) {
    message.value = '没有可批量应用的已绑定千川账户。'
    return
  }
  const reviewBeforePublish = usesCustom.value && settings.reviewBeforePublish
  batchSettingsSelected.value = []
  batchSettingsError.value = ''
  batchSettingsDialog.value = {
    accounts: [...accounts.values()],
    parameters: {
      strategyKey: editingStrategy.value,
      dailyBudgetYuan: Number(settings.dailyBudgetYuan),
      longRunning: settings.longRunning,
      deliveryStartDate: settings.longRunning ? '' : settings.deliveryStartDate,
      deliveryEndDate: settings.longRunning ? '' : settings.deliveryEndDate,
      smartCoupon: isCost.value && settings.smartCoupon,
      aigcEnabled: settings.aigcEnabled,
      roiOverride: isCost.value ? settings.roiOverride : '',
      reviewBeforePublish,
      videoSource: !usesCustom.value || reviewBeforePublish ? 'uploaded' : settings.videoSource,
      homeVisibility: usesCustom.value ? settings.homeVisibility : ''
    }
  }
  await nextTick()
  batchSettingsPanel.value?.focus()
}

async function applyBatchSettings(): Promise<void> {
  const dialog = batchSettingsDialog.value
  if (!dialog || busy.value || !batchSettingsSelected.value.length) return
  const selectedAccounts = dialog.accounts.filter(account => batchSettingsSelected.value.includes(account.id))
  busy.value = true
  batchSettingsError.value = ''
  try {
    const result = checked(await window.api.qianchuan.applyBatchPlanSettings({
      ...dialog.parameters,
      targets: selectedAccounts.flatMap(account => account.targets)
    }))
    batchSettingsDialog.value = null
    const saved = (Array.isArray(result.settings) ? result.settings as Record<string, unknown>[] : [])
      .find(row => Number(row.qianchuan_account_id) === qianchuanAccountId.value)
    const paused = Number(result.pausedSchedules)
    const applied = `已将计划设置应用到 ${result.appliedCount} 个千川账户。${paused ? `${paused} 条定时计划待重新确认。` : ''}`
    try {
      if (saved) {
        activeStrategy.value = keyOf(saved)
        savedEnabled.value = Number(saved.enabled ?? 0) === 1
        profiles.value = { ...JSON.parse(String(saved.strategy_profiles_json ?? '{}')), [activeStrategy.value]: saved }
        applyProfile(activeStrategy.value)
      }
      await refreshPlanData(false)
      message.value = applied
    } catch {
      message.value = `${applied}列表刷新失败，请刷新后核对。`
    }
  } catch (error) {
    batchSettingsError.value = error instanceof Error ? error.message : String(error)
  } finally { busy.value = false }
}

async function publishPlan(plan: PlanJob): Promise<void> {
  if (busy.value || plan.status !== 'ready') return
  if (['scheduled', 'confirm_required'].includes(plan.schedule_state)) {
    message.value = '该商品已设置定时；如需手动发布，请先取消定时。'
    return
  }
  if (settingsDirty.value) {
    message.value = '计划设置有未保存修改，请先保存，再确认发布。'
    return
  }
  if (plan.account_id !== accountId.value || plan.qianchuan_account_id !== qianchuanAccountId.value) {
    message.value = '当前账号与计划归属不一致，请刷新后再操作。'
    return
  }
  const strategyJson = plan.execution_strategy_json
  const strategy = planStrategy(plan)
  if (!strategyJson || !Number.isSafeInteger(strategy.daily_budget_yuan) || strategy.daily_budget_yuan < 50) {
    message.value = '计划组合或日预算未确认，请刷新列表。'
    return
  }
  if (!window.confirm(`向「${selectedQcName.value}」提交商品 ${plan.product_id} 的付费计划？\n\n${strategySummary(strategy)}`)) return
  busy.value = true
  try {
    const result = checked(await window.api.qianchuan.runPlan(plan.id, strategy.daily_budget_yuan, strategyJson))
    const job = result.job as Record<string, unknown> | undefined
    message.value = job?.status === 'published'
      ? `计划 #${plan.id} 已发布，千川计划 ID：${String(job.remote_plan_id ?? '')}`
      : `计划 #${plan.id} 已处理，请查看回执状态。`
    await refreshPlanData()
  } catch (error) { message.value = error instanceof Error ? error.message : String(error) }
  finally { busy.value = false }
}

async function retryPlan(plan: PlanJob): Promise<void> {
  try {
    checked(await window.api.qianchuan.retryBlockedPlan(plan.id))
    message.value = `计划 #${plan.id} 已重新排队；再次提交前仍需点击发布并确认预算。`
    await refreshPlanData()
  } catch (error) { message.value = error instanceof Error ? error.message : String(error) }
}

async function resolvePlan(plan: PlanJob, present: boolean): Promise<void> {
  const remotePlanId = present ? prompt('请填写千川页面核实的计划 ID：') : ''
  if (remotePlanId === null) return
  const note = prompt(present ? '请写明已在千川核实此计划的依据（至少 6 字）：' : '请写明已在千川核实不存在此计划的依据（至少 6 字）：')
  if (note === null) return
  try {
    checked(await window.api.qianchuan.resolvePlan({ id: plan.id, present, note, remotePlanId: remotePlanId || undefined }))
    message.value = `计划 #${plan.id} 核查结论已保存。`
    await refreshPlanData()
  } catch (error) { message.value = error instanceof Error ? error.message : String(error) }
}

async function openScreenshot(path: string): Promise<void> {
  try {
    const result = await window.api.publish.openScreenshot(path)
    if (!result.ok) message.value = result.error ?? '无法打开截图'
  } catch (error) { message.value = error instanceof Error ? error.message : String(error) }
}

watch(() => busy.value || scheduleDialog.value !== null,
  (active) => emit('action-busy', active), { flush: 'sync' })
watch(() => props.settingsDialogOpen && props.settingsTab === 'plan', (open) => {
  if (!open) batchSettingsDialog.value = null
})

watch(() => props.showHistory, (open) => {
  if (open && !loading.value) void refresh()
})
watch(accountId, () => {
  settingsDirty.value = false
  productPage.setPage(1)
  plans.value = []
  candidateRows.value = []
  const firstLinked = linkedTargets.value[0]
  const next = Number(firstLinked?.qianchuan_account_id ?? 0)
  if (qianchuanAccountId.value !== next) qianchuanAccountId.value = next
  else if (!loading.value) void refreshPlanData().catch(error => { message.value = String(error) })
})
watch(qianchuanAccountId, () => {
  settingsDirty.value = false
  supplementEnabled.value = null
  productPage.setPage(1)
  plans.value = []
  candidateRows.value = []
  if (!loading.value) void refreshPlanData().catch(error => { message.value = String(error) })
})
let refreshTimer: ReturnType<typeof setInterval> | null = null
useAppRefresh(() => refresh())
onMounted(() => {
  void refresh()
  refreshTimer = setInterval(() => {
    if (busy.value || loading.value || productLoading.value || !props.showHistory) return
    void (async () => {
      await loadTargets()
      if (!linkedTargets.value.some(row => row.qianchuan_account_id === qianchuanAccountId.value)) {
        qianchuanAccountId.value = Number(linkedTargets.value[0]?.qianchuan_account_id ?? 0)
      }
      await refreshPlanData(false)
      refreshedAt.value = new Date().toLocaleTimeString('zh-CN')
    })().catch(error => { message.value = String(error) })
  }, 45_000)
})
onBeforeUnmount(() => { if (refreshTimer) clearInterval(refreshTimer) })
</script>

<template>
  <section v-show="props.showHistory" class="plans-page">
    <div class="toolbar">
      <label>抖音账号
        <select v-model.number="accountId" aria-label="抖音账号" :disabled="!activeAccounts.length">
          <option v-for="account in activeAccounts" :key="account.id" :value="account.id">{{ account.name }}（{{ account.id }}）</option>
        </select>
      </label>
      <label>千川账户
        <select v-model.number="qianchuanAccountId" aria-label="千川账户" :disabled="busy || !linkedTargets.length">
          <option v-for="target in linkedTargets" :key="target.qianchuan_account_id ?? 0" :value="target.qianchuan_account_id ?? 0">{{ target.qc_name || target.qc_id || `账户 ${target.qianchuan_account_id}` }}</option>
        </select>
      </label>
      <span class="binding-status" :class="selectedBinding?.qc_id && /^\d{8,20}$/.test(selectedBinding.qc_id) ? 'ok' : 'error'">
        广告主 ID：{{ selectedBinding?.qc_id || '未填写或未同步到千川档案' }}
      </span>
      <label v-if="linkedTargets.length">商品
        <input v-model="planSearch" type="search" placeholder="商品 ID 或名称" aria-label="搜索商品" />
      </label>
      <label v-if="linkedTargets.length" class="plan-filters">状态
        <select v-model="planStatus" aria-label="状态">
          <option value="">全部状态</option>
          <option v-for="key in productStatusOrder" :key="key" :value="key">{{ productStatusLabels[key] }}</option>
        </select>
      </label>
      <button class="btn" :disabled="loading || busy || productLoading" @click="refresh">{{ loading || productLoading ? '刷新中…' : '刷新' }}</button>
      <small v-if="refreshedAt" class="refresh-time">更新于 {{ refreshedAt }}</small>
    </div>

    <div v-if="message && !props.settingsDialogOpen" class="notice" role="status">{{ message }}</div>
    <div v-if="productError" class="notice" role="status">{{ productError }}</div>
    <div v-if="!linkedTargets.length" class="empty-state">
      <strong>当前抖音账号还没有绑定千川账户</strong>
      <p>绑定目标千川账户后可查看其商品与计划。</p>
      <button class="btn primary" @click="emit('open-qianchuan-accounts')">去账号管理</button>
    </div>
    <template v-else>
      <section class="card plans-list-panel" aria-label="商品与计划" data-workspace-section="qc-plan-list">
        <div v-if="!visibleProducts.length" class="empty-state">{{ loading || productLoading ? '正在读取商品与计划…' : '当前筛选下暂无商品。' }}</div>
        <div v-else ref="productList" class="plan-list plans-scroll" tabindex="0" aria-label="商品与计划列表">
          <article v-for="group in visibleProducts" :key="group.key" class="plan-product-group product-list-lazy-row">
            <header class="plan-product-head">
              <div class="plan-info">
                <ProductSummary :product-id="group.candidate?.productId || group.plans.find(plan => plan.product_id)?.product_id || ''"
                  :title="group.candidate?.productName || group.plans.find(plan => plan.product_name)?.product_name"
                  :account-name="activeAccounts.find(account => account.id === accountId)?.name"
                  :source="`广告主 ${group.advertiserId || '未记录'}`">
                  <span class="status product-summary-status" :class="group.status">{{ productStatusLabels[group.status] }}</span>
                  <small v-if="group.plans.length === 1 && group.plans[0]?.remote_plan_id">计划 ID {{ group.plans[0].remote_plan_id }}</small>
                </ProductSummary>
                <template v-if="group.candidate && (!group.plans.length || ['candidate_ready', 'material', 'review'].includes(group.status))">
                  <small v-if="group.candidate.materialProgress">{{ group.candidate.materialProgress }}</small>
                  <small v-if="group.candidate.dailyBudgetYuan !== undefined">{{ group.candidate.deliveryMode || '控成本投放' }} · 日预算 {{ group.candidate.dailyBudgetYuan }} 元<template v-if="group.candidate.deliveryMode !== '放量投放' && group.candidate.roiTarget"> · 净成交 ROI {{ group.candidate.roiTarget.toFixed(2) }}</template></small>
                  <small v-if="group.candidate.reason" :class="{ reason: group.candidate.state === 'blocked' }">{{ group.candidate.reason }}</small>
                </template>
              </div>
              <div v-if="group.candidate && (!group.plans.length || ['candidate_ready', 'material'].includes(group.status))" class="row-actions">
                <button v-if="group.candidate.canSchedule" class="btn" type="button" :disabled="busy"
                  @click="openSchedule(group.candidate.publishQueueId, group.candidate.qianchuanAccountId)">定时执行</button>
                <button v-if="['ready', 'material'].includes(group.candidate.state)" class="btn primary" type="button"
                  :disabled="busy || !props.canExecuteProduct(group.candidate.accountId, group.candidate.qianchuanAccountId)"
                  :title="props.canExecuteProduct(group.candidate.accountId, group.candidate.qianchuanAccountId) ? undefined : '请检查发布设置中的执行账号或当前执行状态'"
                  @click="emit('run-product', group.candidate.publishQueueId, group.candidate.accountId, group.candidate.qianchuanAccountId, group.candidate.productId)">执行此商品</button>
              </div>
            </header>
            <details v-if="group.plans.length" class="plan-product-history" :open="['ready', 'blocked', 'needs_review', 'confirm_required'].includes(group.status)">
              <summary>计划记录（{{ group.plans.length }}）</summary>
              <div v-for="plan in group.plans" :key="plan.id" class="plan-row">
                <div class="plan-info">
                  <div class="plan-title"><strong>{{ plan.plan_name || `计划 #${plan.id}` }}</strong><span class="status" :class="planProductStatus(plan)">{{ productStatusLabels[planProductStatus(plan)] }}</span></div>
                  <small v-if="plan.remote_plan_id">计划 ID {{ plan.remote_plan_id }}</small>
                  <small>{{ strategySummary(planStrategy(plan)) }}<template v-if="plan.schedule_state"> · {{ scheduleLabel(plan) }}</template></small>
                  <details class="plan-row-detail">
                    <summary>计划详情 · #{{ plan.id }}</summary>
                    <small>{{ plan.plan_name }} · {{ plan.schedule_state === 'scheduled' ? '定时任务' : plan.schedule_state === 'confirm_required' ? '定时待确认' : plan.creation_source === 'manual' ? '手动任务' : '自动任务' }}</small>
                    <small v-if="planMaterialIds(plan).length">{{ planMaterialLabel(plan) }}：{{ planMaterialIds(plan).join('、') }}</small>
                  </details>
                  <small v-if="plan.reason" class="reason">{{ plan.reason }}</small>
                  <details v-if="planProductStatus(plan) === 'published'" class="plan-row-detail" @toggle="loadSupplementOnToggle($event, plan)">
                    <summary v-if="plan.supplement_progress" class="supplement-summary">
                      <span>原计划补料 · {{ supplementStatusText(plan.supplement_progress.state) }}</span>
                      <template v-if="plan.supplement_progress.baselinePending"> · 待核对原计划实际挂载数</template>
                      <template v-else-if="plan.supplement_progress.state !== 'not_applicable'">
                        <progress :value="Math.min(plan.supplement_progress.confirmed, plan.supplement_progress.target)"
                          :max="plan.supplement_progress.target" aria-label="原计划素材进度" />
                        <span>{{ plan.supplement_progress.confirmed }}/{{ plan.supplement_progress.target }} 条</span>
                        <span v-if="plan.supplement_progress.remaining"> · 缺 {{ plan.supplement_progress.remaining }} 条</span>
                      </template>
                      <span v-if="plan.supplement_progress.state === 'scheduled' && plan.supplement_progress.nextAt">
                        · 预计执行 {{ plan.supplement_progress.nextAt.replace('T', ' ') }}
                      </span>
                    </summary>
                    <summary v-else>原计划补料</summary>
                    <template v-if="plan.supplement_progress">
                      <small>{{ plan.supplement_progress.reason }}</small>
                      <small v-if="plan.supplement_progress.latestUploadAt">
                      最近一次成功上传 {{ plan.supplement_progress.latestUploadAt.replace('T', ' ') }}
                      <template v-if="plan.supplement_progress.eligibleAt">
                        · 满 24 小时 {{ plan.supplement_progress.eligibleAt.replace('T', ' ') }}
                      </template>
                      · 已确认上传 {{ plan.supplement_progress.uploadedCount }} 条
                      · 上传环节待完成 {{ plan.supplement_progress.pendingUploadCount }} 条
                      · 可追加 {{ plan.supplement_progress.eligibleCount }} 条
                      </small>
                      <small v-for="extra in plan.supplement_progress.tasks" :key="extra.id"
                      :class="{ reason: ['blocked', 'needs_review'].includes(extra.status) }">
                      {{ supplementStatusText(extra.status) }} · 素材 {{ extra.remote_material_id }}
                      <template v-if="extra.status === 'scheduled'"> · {{ extra.scheduled_at.replace('T', ' ') }}</template>
                      <template v-if="extra.reason"> · {{ extra.status === 'scheduled' ? '上次检查 ' : '' }}{{ extra.reason }}</template>
                      <button v-if="extra.screenshot_path" class="btn" type="button"
                        @click="openScreenshot(extra.screenshot_path)">查看回执截图</button>
                      </small>
                    </template>
                    <small v-else>补料记录待读取。</small>
                  </details>
                </div>
                <div class="row-actions">
                  <button v-if="canEditSchedule(plan)" class="btn" :disabled="busy" @click="openSchedule(plan.publish_queue_id, plan.qianchuan_account_id, plan.scheduled_at)">{{ plan.schedule_state === 'confirm_required' ? '重新确认定时' : plan.schedule_state === 'scheduled' ? '修改时间' : '定时发布' }}</button>
                  <button v-if="canEditSchedule(plan) && ['scheduled', 'confirm_required'].includes(plan.schedule_state)" class="btn" :disabled="busy" @click="cancelSchedule(plan)">取消定时</button>
                  <button v-if="plan.status === 'ready' && !['scheduled', 'confirm_required'].includes(plan.schedule_state)" class="btn primary" :disabled="busy" @click="publishPlan(plan)">确认预算并发布</button>
                  <button v-if="plan.status === 'blocked' && !['scheduled', 'confirm_required'].includes(plan.schedule_state)" class="btn" :disabled="busy" @click="retryPlan(plan)">重新排队</button>
                  <template v-if="plan.status === 'needs_review'"><button class="btn" @click="resolvePlan(plan, true)">平台已发布</button><button class="btn" @click="resolvePlan(plan, false)">核实未发布</button></template>
                  <button v-if="plan.screenshot_path" class="btn" @click="openScreenshot(plan.screenshot_path)">查看截图</button>
                </div>
              </div>
            </details>
          </article>
        </div>
        <ProductListPageSize label="商品与计划" v-bind="productPager" :disabled="busy || loading"
          @update:size="productPage.setSize" @update:page="productPage.setPage" />
      </section>
    </template>
    <Teleport to="body">
      <div v-if="batchSettingsDialog" class="schedule-mask batch-settings-mask" @click.self="!busy && (batchSettingsDialog = null)"
        @keydown.esc.stop="!busy && (batchSettingsDialog = null)">
        <section ref="batchSettingsPanel" class="schedule-dialog batch-settings-dialog" role="dialog" aria-modal="true"
          aria-labelledby="batch-settings-title" tabindex="-1">
          <h2 id="batch-settings-title">批量应用计划设置</h2>
          <fieldset :disabled="busy">
            <legend>选择已绑定的千川账户（已选 {{ batchSettingsSelected.length }} 个）</legend>
            <label v-for="account in batchSettingsDialog.accounts" :key="account.id" class="batch-settings-account">
              <input v-model="batchSettingsSelected" type="checkbox" :value="account.id" />
              <span><strong>{{ account.name }} · {{ account.advertiserId }}</strong><small>抖音账号 {{ account.accountNames.join('、') }}</small></span>
            </label>
          </fieldset>
          <strong>将覆盖以下设置</strong>
          <dl>
            <template v-for="item in batchSettingsSummary" :key="item.name">
              <dt>{{ item.name }}</dt><dd>{{ item.value }}</dd>
            </template>
          </dl>
          <p class="hint">保留各账户的自动发布开关。参数变化的定时计划需重新确认。</p>
          <p v-if="batchSettingsError" class="reason" role="alert">{{ batchSettingsError }}</p>
          <div class="row-actions">
            <button class="btn" :disabled="busy" @click="batchSettingsDialog = null">取消</button>
            <button class="btn primary" :disabled="busy || !batchSettingsSelected.length" @click="applyBatchSettings">
              {{ busy ? '应用中…' : '确认批量应用' }}
            </button>
          </div>
        </section>
      </div>
      <div v-if="scheduleDialog" class="schedule-mask" @click.self="!busy && (scheduleDialog = null)" @keydown.esc.stop="!busy && (scheduleDialog = null)">
        <section ref="schedulePanel" class="schedule-dialog" role="dialog" aria-modal="true" aria-labelledby="schedule-title" tabindex="-1">
          <h2 id="schedule-title">确认千川到点自动创建计划</h2>
          <strong>{{ scheduleDialog.productName || scheduleDialog.snapshot.product_id }}</strong>
          <dl>
            <dt>商品 ID</dt><dd>{{ scheduleDialog.snapshot.product_id }}</dd>
            <dt>抖音账号</dt><dd>{{ scheduleDialog.accountName }}</dd>
            <dt>千川账户</dt><dd>{{ scheduleDialog.qcName }} · {{ scheduleDialog.snapshot.advertiser_id }}</dd>
            <dt>投放设置</dt><dd>{{ strategySummary(scheduleDialog.snapshot) }}</dd>
          </dl>
          <label class="schedule-time">自动创建时间（北京时间 UTC+8）<input v-model="scheduleTime" type="datetime-local" :min="scheduleMinimum" :disabled="busy" /></label>
          <p class="hint">确认后将在设定时间按上面的参数自动创建付费计划。计划参数变化时需要重新确认定时。</p>
          <p v-if="scheduleError" class="reason" role="alert">{{ scheduleError }}</p>
          <div class="row-actions"><button class="btn" :disabled="busy" @click="scheduleDialog = null">返回</button><button class="btn primary" :disabled="busy" @click="saveSchedule">{{ busy ? '保存中…' : '确认并保存定时' }}</button></div>
        </section>
      </div>
    </Teleport>
    <Teleport to="#qianchuan-settings-content">
      <section v-if="props.settingsDialogOpen && props.settingsTab === 'plan' && linkedTargets.length" class="card settings-card" data-workspace-section="qc-plan-settings">
        <div class="settings-scope-toolbar">
          <label>抖音账号<select v-model.number="accountId" :disabled="busy || loading"><option v-for="account in activeAccounts" :key="account.id" :value="account.id">{{ account.name }}（{{ account.id }}）</option></select></label>
          <label>千川账户<select v-model.number="qianchuanAccountId" :disabled="busy || loading || !linkedTargets.length"><option v-for="target in linkedTargets" :key="target.qianchuan_account_id ?? 0" :value="target.qianchuan_account_id ?? 0">{{ target.qc_name || target.qc_id || `账户 ${target.qianchuan_account_id}` }}</option></select></label>
          <span>广告主 ID：{{ selectedBinding?.qc_id || '未填写或未同步' }}</span>
        </div>
        <div v-if="message" class="notice" role="status">{{ message }}</div>
        <div class="section-head">
          <div><h2>计划设置 · {{ selectedQcName }}</h2><p>当前执行组合 {{ strategyName(activeStrategy) }}</p></div>
          <div class="row-actions">
            <button v-if="editingStrategy !== activeStrategy" class="btn" :disabled="busy || loading" @click="saveSettings(false)">保存组合</button>
            <button class="btn" :disabled="busy || loading" @click="openBatchSettings">批量应用</button>
            <button class="btn primary" :disabled="busy || loading || !qianchuanAccountId" @click="saveSettings(true)">保存并应用</button>
          </div>
        </div>
        <div class="settings-grid">
          <label>投放方式
            <select :value="isCost ? 'cost' : 'scale'" :disabled="busy || loading" @change="changeStrategy($event, 'mode')">
              <option value="cost">控成本投放</option><option value="scale">放量投放</option>
            </select>
          </label>
          <label>素材方式
            <select :value="usesCustom ? 'custom' : 'smart'" :disabled="busy || loading" @change="changeStrategy($event, 'material')">
              <option value="smart">仅智能优选</option><option value="custom">智能优选 + 自选</option>
            </select>
          </label>
          <label>日预算（元）<input v-model.number="settings.dailyBudgetYuan" type="number" min="50" max="10000000" step="1" :disabled="busy" @input="settingsDirty = true" /></label>
          <label>投放时间
            <select v-model="settings.longRunning" :disabled="busy" @change="settingsDirty = true">
              <option :value="true">从执行日起长期投放</option><option :value="false">设置起止日期</option>
            </select>
          </label>
          <template v-if="!settings.longRunning">
            <label>开始日期<input v-model="settings.deliveryStartDate" type="date" :min="beijingInput().slice(0, 10)" :disabled="busy" @input="settingsDirty = true" /></label>
            <label>结束日期<input v-model="settings.deliveryEndDate" type="date" :min="settings.deliveryStartDate || beijingInput().slice(0, 10)" :disabled="busy" @input="settingsDirty = true" /></label>
          </template>
          <template v-if="isCost">
            <label>净成交 ROI 目标<input v-model.number="settings.roiOverride" type="number" min="0.01" step="0.01" placeholder="留空按商品佣金算保本 ROI" :disabled="busy" @input="settingsDirty = true" /></label>
            <label class="toggle-row"><input v-model="settings.smartCoupon" type="checkbox" :disabled="busy" @change="settingsDirty = true" /><span>智能优惠券</span></label>
          </template>
          <template v-if="usesCustom">
            <label>素材执行模式<select v-model="settings.reviewBeforePublish" :disabled="busy" @change="settingsDirty = true">
              <option :value="false">现有流程</option><option :value="true">审核后投放</option>
            </select></label>
            <label v-if="!settings.reviewBeforePublish">自选素材来源<select v-model="settings.videoSource" :disabled="busy" @change="settingsDirty = true">
              <option value="uploaded">计划页上传的视频</option><option value="my_video">我的视频（已发布作品）</option><option value="both">计划页上传视频并选我的视频</option>
            </select></label>
            <p v-else>自选素材使用该商品已上传且审核通过的视频。千川智能优选继续启用。</p>
            <label>抖音主页可见性<select v-model="settings.homeVisibility" :disabled="busy" @change="settingsDirty = true">
              <option value="">平台默认</option><option value="first">仅首次展示可见</option><option value="always">主页始终可见</option>
            </select></label>
          </template>
          <label class="toggle-row"><input v-model="settings.enabled" type="checkbox" :disabled="busy" @change="settingsDirty = true" />
            <span><strong>应用后自动创建并发布</strong><small>达到条件的新商品会按生效组合自动提交付费计划。</small></span>
          </label>
        </div>
        <p v-if="isCost" class="formula">ROI 留空时按 100 ÷ 商品佣金率（%）计算保本值。</p>
        <div class="section-head supplement-setting">
          <div>
            <h2>原计划自动补料</h2>
            <p>从该商品最近一次上传成功起满 24 小时检查，将合格素材补到原计划，目标 10 条。</p>
          </div>
          <button class="btn" type="button" role="switch" aria-label="原计划自动补料"
            :aria-checked="supplementEnabled === true" :disabled="busy || loading || supplementEnabled === null"
            @click="toggleSupplement">{{ supplementEnabled === null ? '读取中…' : supplementEnabled ? '已开启' : '已关闭' }}</button>
        </div>
      </section>
    </Teleport>
  </section>
</template>

<style scoped>
.supplement-summary{overflow-wrap:anywhere}
.supplement-summary progress{width:68px;height:8px;margin:0 6px;vertical-align:middle;accent-color:var(--brand)}
.supplement-setting{border-top:1px solid var(--border);padding-top:10px;margin-top:12px}
.schedule-tag{color:var(--brand)!important;font-size:12px}.schedule-mask{position:fixed;inset:0;z-index:1300;display:flex;align-items:center;justify-content:center;padding:18px;background:rgba(15,23,42,.3)}
.batch-settings-mask{z-index:1400}
.batch-settings-dialog{width:min(620px,100%)}
.batch-settings-dialog fieldset{min-width:0;margin:0;padding:6px 12px 8px;border:1px solid var(--border);border-radius:var(--radius-control)}
.batch-settings-dialog legend{padding:0 5px;font-size:13px}
.batch-settings-account{display:flex;gap:9px;align-items:flex-start;padding:6px 0;font-size:13px;cursor:pointer}
.batch-settings-account span{display:grid;gap:3px;min-width:0;overflow-wrap:anywhere}
.batch-settings-account small{color:var(--text-muted)}
.schedule-dialog{display:flex;flex-direction:column;gap:12px;width:min(520px,100%);max-height:90vh;overflow:auto;padding:22px;background:var(--surface,#fff);color:var(--text);border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow-card)}
.schedule-dialog h2{margin:0;font-size:18px}.schedule-dialog>strong{overflow-wrap:anywhere}.schedule-dialog dl{display:grid;grid-template-columns:125px minmax(0,1fr);gap:8px;margin:0;font-size:12px}.schedule-dialog dt{color:var(--text-muted)}.schedule-dialog dd{margin:0;overflow-wrap:anywhere}.schedule-time{display:flex;flex-direction:column;gap:7px;font-size:12px}.schedule-time input{min-height:34px;padding:6px 9px;border:1px solid var(--border);border-radius:var(--radius-control);background:#fff;color:var(--text);font:inherit}
.plans-page{display:flex;flex:1 1 auto;flex-direction:column;gap:7px;width:100%;min-width:0;min-height:0;overflow:hidden;color:var(--text)}
.section-head,.form-actions,.plan-title,.row-actions{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.section-head p,.formula,.hint{margin:4px 0 0;color:var(--text-muted);font-size:12px;line-height:1.55}
.toolbar,.card{border:1px solid var(--border);border-radius:9px;background:#fff;box-shadow:var(--shadow-card)}
.toolbar{display:flex;gap:14px;flex-wrap:wrap;padding:12px 14px}.toolbar label,.settings-grid>label{display:flex;flex-direction:column;gap:6px;color:var(--text-muted);font-size:12px;font-weight:600}
.settings-scope-toolbar{display:flex;align-items:flex-end;gap:12px;flex-wrap:wrap;margin-bottom:14px;padding:11px 12px;border:1px solid var(--border);border-radius:var(--radius-control);background:var(--bg-app)}.settings-scope-toolbar label{display:flex;flex-direction:column;gap:5px;color:var(--text-muted);font-size:12px;font-weight:600}.settings-scope-toolbar span{align-self:flex-end;padding-bottom:8px;color:var(--text-muted);font-size:12px}
.binding-status{align-self:end;min-height:34px;display:flex;align-items:center;color:var(--text-muted);font-size:12px}.binding-status.ok{color:#16834d}.binding-status.error{color:#b54743}.refresh-time{align-self:end;color:var(--text-muted);font-size:11px}
.plan-filters,.pagination{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.plan-filters label{display:flex;align-items:center;gap:6px;color:var(--text-muted);font-size:12px}.plan-filters select{min-width:120px;min-height:32px;border:1px solid var(--border);border-radius:6px;padding:4px 8px;background:#fff;color:var(--text);font:inherit}.pagination{justify-content:flex-end;margin-top:12px;color:var(--text-muted);font-size:12px}
select,input[type=number]{min-height:34px;min-width:210px;border:1px solid var(--border);border-radius:6px;padding:5px 9px;background:#fff;color:var(--text);font:inherit}
.card{padding:14px}.section-head h2{margin:0;font-size:16px}.settings-grid{display:grid;grid-template-columns:minmax(260px,1.5fr) minmax(160px,1fr) minmax(170px,1fr);gap:16px;align-items:end;margin-top:14px}
.toggle-row{display:flex!important;flex-direction:row!important;align-items:flex-start!important}.toggle-row input{margin-top:3px}.toggle-row span{display:flex;flex-direction:column;gap:5px}.toggle-row small{font-weight:400;color:#77849a;line-height:1.45}
.formula{padding:9px 11px;border-radius:6px;background:#f3f6fb}.form-actions{margin-top:12px}.warn,.reason{color:#b54743}.warn{font-size:12px}.notice,.empty-state{padding:13px;border-radius:7px;background:var(--brand-soft);color:var(--text-muted);font-size:13px}.empty-state{margin-top:10px;text-align:center}.empty-state strong{color:var(--text)}.empty-state p{margin:5px 0 12px}
.plan-list{display:flex;flex-direction:column;gap:8px;margin-top:12px}.plan-row{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:12px;border:1px solid #e5eaf2;border-radius:7px;background:#fff}.plan-info{display:flex;flex-direction:column;gap:4px;min-width:0}.plan-info small{color:#748198;line-height:1.45;overflow-wrap:anywhere}.reason{color:#b54743!important}.hint{margin-top:9px}.btn{min-height:32px;border:1px solid var(--border);border-radius:6px;padding:5px 11px;background:#fff;color:var(--text);cursor:pointer;font-size:12px;white-space:nowrap}.btn.primary{background:var(--brand);border-color:var(--brand);color:#fff}.btn:disabled{opacity:.5;cursor:not-allowed}.status{padding:3px 8px;border-radius:10px;background:#edf1f7;color:#5c6a7c;font-size:11px}.status.published{background:#e6f7ed;color:#16834d}.status.needs_review,.status.blocked{background:#fff0ed;color:#b3483d}.row-actions{justify-content:flex-end}
@media(max-width:900px){.settings-grid{grid-template-columns:1fr}.plan-row{flex-direction:column}.row-actions{justify-content:flex-start}}
.toolbar, .card { border-radius: var(--radius); }
.toolbar, .card { padding: 16px; }
.plan-row { padding: 10px; gap: 10px; }
.plan-row { border-color: var(--border); border-radius: var(--radius-control); }
.btn, select, input[type=number], .plan-filters select { min-height: 32px; border-radius: var(--radius-control); }
.notice, .empty-state { border-radius: var(--radius-control); }
.plans-page > :not(.plans-list-panel) { flex-shrink: 0; }
.plans-page > .toolbar { align-items:center; gap:4px 8px; padding:4px 8px; }
.plans-page > .toolbar label { flex-direction: row; align-items: center; }
.plans-page > .toolbar select { min-width:90px; max-width:210px; min-height:28px; padding:3px 6px; }
.plans-page input[type=search] { width:140px; min-height:28px; padding:3px 7px; border:1px solid var(--border); border-radius:var(--radius-control); font:inherit; }
.plans-page > .toolbar .btn, .plans-list-panel .btn { min-height:28px; padding:3px 8px; }
.plans-list-panel { display:flex; flex:1 1 auto; flex-direction:column; gap:4px; min-height:0; overflow:hidden; padding:5px 7px; }
.plans-scroll { flex: 1 1 auto; min-height: 0; overflow: auto; overscroll-behavior: contain; scrollbar-gutter: stable; }
.plan-list.plans-scroll { margin:0; gap:5px; }
.plan-product-group { flex-shrink:0; padding:6px 8px; border:1px solid var(--border); border-radius:var(--radius-control); }
.plan-product-head { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:5px 10px; }
.plan-product-history { margin-top:4px; }
.plan-product-history > summary { width:fit-content; cursor:pointer; color:var(--brand); font-size:12px; }
.plan-product-history .plan-row { margin-top:4px; padding:5px 7px; gap:5px 8px; }
.plans-scroll .plan-info { gap:2px; }
.product-summary-status { align-self: flex-start; }
.plans-scroll .plan-title { display:flex; align-items:center; flex-wrap:wrap; gap:3px 6px; }
.plans-scroll .plan-title strong { overflow-wrap:anywhere; }
.plans-scroll .row-actions { display:flex; gap:4px; flex-wrap:wrap; }
.status.candidate_ready, .status.ready { background:var(--brand-soft); color:var(--brand); }
.status.material, .status.review, .status.confirm_required { background:#fff4df; color:#8a4e08; }
.plan-row-detail summary { width:fit-content; cursor:pointer; color:var(--brand); font-size:11px; }
.plan-row-detail small { padding-inline-start:4px; }
.plans-list-panel .empty-state { padding:8px 10px; }
.plans-list-panel .pagination { flex: 0 0 auto; margin: 0; }
</style>
