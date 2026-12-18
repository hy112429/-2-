<script setup lang="ts">
import ProductListPageSize, { useProductListPage } from './ProductListPageSize.vue'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { notifyGlobal } from '../utils/notifications'
import { useAppRefresh } from '../utils/app_refresh'

interface QueueRow {
  id: number
  account_id: number
  account_name: string
  product_id: string
  product_name: string
  title: string
  video_path: string
  schedule_at: string
  status: string
  platform_status: string
  platform_error: string
  updated_at: string
}

interface SelectedProduct {
  account_id: number
  product_id: string
  product_name: string
  selected_at: string
}

interface QueueAccount {
  id: number
  name: string
  status: string
}

interface WorkflowProduct {
  id: string
  title: string
  cartAdded: boolean
  cartAttempted: boolean
  skipped: boolean
  publishStatus: string
  materialRunStatus: string
  download: { status: string; count: number; target: number; reason: string } | null
  qianchuanStatus: string
  planIds: string[]
  uploadSucceeded: number
  uploadPending: number
  uploadFailed: number
  uploadReview: number
  supplement: Array<{ planId: string; confirmed: number | null; target: number; applied: number; pending: number; review: number; reason: string }>
  reasons: string[]
}

interface WorkflowAccount {
  id: number
  name: string
  target: number | null
  state: string
  stage: string
  reason: string
  products: WorkflowProduct[]
}

interface OverviewBatch {
  batch_id: string
  state: string
  created_at: string
  updated_at: string
}

interface RemovalTotal {
  accountId: number | null
  status: string
  count: number
}

interface WorkflowOverview {
  batchId: string
  batches: OverviewBatch[]
  batch: { poolCount: number | null; poolTarget: number | null; manualPause: boolean } | null
  accounts: Array<QueueAccount & { followers: number | null }>
  batchAccounts: WorkflowAccount[]
  selectionAttention: Array<{ accountId: number; accountName: string; reasons: string[] }>
  removals: {
    totals: RemovalTotal[]
    recent: Array<{ id: number; accountId: number | null; advertiserId: string | null; materialId: string;
      status: string; reason: string; updatedAt: string }>
  }
}

const emit = defineEmits<{ (event: 'navigate', value: string): void }>()

const rows = ref<QueueRow[]>([])
const products = ref<SelectedProduct[]>([])
const accounts = ref<QueueAccount[]>([])
const loading = ref(false)
const loadError = ref('')
const accountFilter = ref('all')
const statusFilter = ref('all')
const searchText = ref('')
const dateFrom = ref('')
const dateTo = ref('')
const currentPage = ref(1)
const pageSize = ref(10)
const workflow = ref<WorkflowOverview | null>(null)
const workflowLoading = ref(false)
const workflowError = ref('')
const batchFilter = ref('')
const detailAccount = ref<number | ''>('')
const detailTab = ref<'workflow' | 'removals' | 'operations'>('workflow')
const overviewDialog = ref<HTMLDialogElement | null>(null)
let workflowRequest = 0
let overviewTimer: ReturnType<typeof setInterval> | undefined

watch(loadError, (message) => {
  if (message) notifyGlobal(`看板加载失败：${message}`, 'error')
})

function runOverviewQuery(script: string, args: string[]): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    let taskId: string | null = null
    let settled = false
    let timer = 0
    let unsubscribe: () => void = () => undefined
    const pending: EngineEventPayload[] = []

    const finish = (callback: () => void): void => {
      if (settled) return
      settled = true
      window.clearTimeout(timer)
      unsubscribe()
      callback()
    }
    const onEvent = (event: EngineEventPayload): void => {
      if (taskId && event.taskId !== taskId) return
      if (event.type === 'result') {
        finish(() => resolve((event.data ?? {}) as Record<string, unknown>))
      } else if (event.type === 'error') {
        finish(() => reject(new Error(event.message ?? '看板数据读取失败')))
      }
    }

    unsubscribe = window.api.engine.onEvent((event) => {
      if (!taskId) pending.push(event)
      else onEvent(event)
    })
    timer = window.setTimeout(() => finish(() => reject(new Error('读取看板数据超时'))), 30_000)
    void window.api.engine.run({
      script,
      args: ['--db', 'D:\\software\\投广客户端\\data\\ad_client.db', ...args]
    }).then((reply) => {
      if (!reply.taskId) {
        finish(() => reject(new Error(reply.error ?? '看板数据读取任务未启动')))
        return
      }
      taskId = reply.taskId
      for (const event of pending.splice(0)) onEvent(event)
    }).catch((error: unknown) => {
      finish(() => reject(error instanceof Error ? error : new Error(String(error))))
    })
  })
}

async function refreshQueue(): Promise<void> {
  if (loading.value) return
  loading.value = true
  loadError.value = ''
  try {
    const result = await runOverviewQuery('publish_queue.py', ['list', '--all-rows'])
    if (result.ok !== true) throw new Error(String(result.error ?? '发布队列未返回有效结果'))
    rows.value = (Array.isArray(result.rows) ? result.rows : []) as QueueRow[]
    products.value = (Array.isArray(result.products) ? result.products : []) as SelectedProduct[]
    accounts.value = (Array.isArray(result.accounts) ? result.accounts : []) as QueueAccount[]
    if (accountFilter.value !== 'all' && !accounts.value.some((account) => String(account.id) === accountFilter.value)) {
      accountFilter.value = 'all'
    }
  } catch (error) {
    loadError.value = `读取运营看板失败：${String(error)}`
  } finally {
    loading.value = false
  }
}

async function refreshWorkflow(): Promise<void> {
  const request = ++workflowRequest
  const batchId = batchFilter.value
  workflowLoading.value = true
  workflowError.value = ''
  try {
    const data = await runOverviewQuery('workflow_overview.py', batchId ? ['--batch-id', batchId] : [])
    if (request !== workflowRequest) return
    if (data.ok !== true) throw new Error(String(data.error ?? '进度数据读取失败'))
    workflow.value = data as unknown as WorkflowOverview
  } catch (error) {
    if (request === workflowRequest) workflowError.value = error instanceof Error ? error.message : String(error)
  } finally {
    if (request === workflowRequest) workflowLoading.value = false
  }
}

async function refresh(): Promise<void> {
  await Promise.all([refreshQueue(), refreshWorkflow()])
}

const currentBatch = computed(() => workflow.value?.batches.find(batch => batch.batch_id === workflow.value?.batchId))
const workflowProducts = computed(() => workflow.value?.batchAccounts.flatMap(account => account.products) ?? [])
const visibleBatchAccounts = computed(() => (workflow.value?.batchAccounts ?? [])
  .filter(account => detailAccount.value === '' || account.id === detailAccount.value))
const visibleOperationAccounts = computed(() => (workflow.value?.accounts ?? [])
  .filter(account => detailAccount.value === '' || account.id === detailAccount.value))
const visibleRemovalRows = computed(() => (workflow.value?.removals.recent ?? [])
  .filter(row => detailAccount.value === '' || row.accountId === detailAccount.value))
const batchTarget = computed(() => {
  const accounts = workflow.value?.batchAccounts ?? []
  return accounts.length && accounts.every(account => account.target !== null)
    ? accounts.reduce((total, account) => total + (account.target ?? 0), 0) : null
})
const knownFollowers = computed(() => (workflow.value?.accounts ?? []).filter(account => account.followers !== null).length)

function countLabel(count: number | null, target: number | null): string {
  const value = count === null ? '—' : String(count)
  return target === null ? value : `${value}/${target}`
}

function hasQianchuanProduct(product: WorkflowProduct): boolean {
  return ['added', 'published'].includes(product.qianchuanStatus)
}

function batchState(state: string): string {
  return ({ in_progress: '进行中', needs_retry: '待继续', completed: '已结束', failed: '失败', abandoned: '已停止',
    queued: '排队中', running: '进行中' } as Record<string, string>)[state] ?? state
}

function workflowStatus(status: string): string {
  return ({
    '': '未开始或无回执', queued: '排队中', running: '进行中', completed: '已达下载目标',
    partial: '待补下载', exhausted: '候选耗尽', failed: '失败', published: '计划已发布',
    added: '添加商品已确认', blocked: '添加商品受阻', existing: '平台已有计划待核对', unknown: '未见添加回执',
    awaiting_upload: '等待素材上传', needs_fill: '素材待补', candidate_exhausted: '候选耗尽',
    failed_query: '素材查询失败', failed_download: '素材下载失败', blocked_binding: '账号绑定受阻',
    needs_review: '待核查', deleted: '已确认删除', deleting: '删除中', pending: '待删除',
    skipped: '已跳过'
  } as Record<string, string>)[status] ?? status
}

const workflowCards = computed(() => {
  const products = workflowProducts.value
  const batch = workflow.value?.batch
  const downloads = products.flatMap(product => product.download ? [product.download] : [])
  const downloaded = downloads.reduce((total, item) => total + item.count, 0)
  const downloadTarget = downloads.reduce((total, item) => total + item.target, 0)
  const confirmedUpload = products.reduce((total, product) => total + product.uploadSucceeded, 0)
  const pendingUpload = products.reduce((total, product) => total + product.uploadPending, 0)
  const failedUpload = products.reduce((total, product) => total + product.uploadFailed, 0)
  const publishCount = products.filter(product => product.publishStatus === 'published').length
  const cartCount = products.filter(product => product.cartAdded).length
  const added = products.filter(hasQianchuanProduct).length
  const addedPending = products.filter(product => product.qianchuanStatus && !hasQianchuanProduct(product)).length
  return [
    { label: '共享候选池', count: batch?.poolCount ?? null, target: batch?.poolTarget ?? null, note: '有效候选商品' },
    { label: '账号选品', count: cartCount, target: batchTarget.value, note: `已确认加车 · ${workflow.value?.batchAccounts.length ?? 0} 个账号` },
    { label: '抖音发布', count: publishCount, target: batchTarget.value, note: '按商品看发布回执' },
    { label: '素材下载', count: downloads.length ? downloaded : null, target: downloads.length ? downloadTarget : null,
      note: `达下载目标 ${downloads.filter(item => item.status === 'completed').length} 个商品` },
    { label: '千川添加商品', count: added, target: null, note: `${addedPending} 个待确认 · ${products.filter(product => product.planIds.length).length} 个已有计划回执` },
    { label: '千川上传', count: confirmedUpload, target: null, note: `已回读素材 · 待处理 ${pendingUpload} 条 · 失败 ${failedUpload} 条` }
  ]
})

const removalTotals = computed(() => (workflow.value?.removals.totals ?? [])
  .filter(row => detailAccount.value === '' || row.accountId === detailAccount.value))
const removalSummary = computed(() => {
  const rows = workflow.value?.removals.totals ?? []
  const count = (status: string) => rows.filter(row => row.status === status).reduce((sum, row) => sum + row.count, 0)
  return { deleted: count('deleted'), review: count('needs_review'), pending: count('pending') + count('deleting') }
})
const supplementSummary = computed(() => workflowProducts.value.flatMap(product => product.supplement)
  .reduce((total, plan) => ({
    plans: total.plans + 1, applied: total.applied + plan.applied,
    pending: total.pending + plan.pending, review: total.review + plan.review
  }), { plans: 0, applied: 0, pending: 0, review: 0 }))

function openOverview(tab: 'workflow' | 'removals' | 'operations'): void {
  detailTab.value = tab
  detailAccount.value = ''
  if (overviewDialog.value && !overviewDialog.value.open) overviewDialog.value.showModal()
  if (!workflowLoading.value) void refreshWorkflow()
}

function accountName(id: number | null): string {
  return workflow.value?.accounts.find(account => account.id === id)?.name ?? (id === null ? '账号未登记' : `账号 ${id}`)
}

watch(batchFilter, () => {
  if (detailTab.value === 'workflow') detailAccount.value = ''
  void refreshWorkflow()
})

const activeRows = computed(() => rows.value.filter((row) => row.status !== 'cancelled'))
const attentionRows = computed(() => rows.value.filter((row) =>
  row.status === 'awaiting_confirmation' ||
  ['needs_review', 'submission_uncertain'].includes(row.platform_status)
).sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at))).slice(0, 3))
const metrics = computed(() => [
  { label: '已选商品', value: products.value.length, note: '所有账号', tone: 'blue', mark: '品' },
  { label: '需要处理', value: rows.value.filter((row) =>
    row.status === 'awaiting_confirmation' || ['needs_review', 'submission_uncertain'].includes(row.platform_status)
  ).length, note: '待确认或待核查', tone: 'amber', mark: '待' },
  { label: '已发布', value: rows.value.filter((row) => row.platform_status === 'published').length, note: '平台已确认', tone: 'green', mark: '发' }
])

const attentionPage = useProductListPage(attentionRows, 10)
const { items: visibleAttention, bind: attentionPager, list: attentionList } = attentionPage
const filteredRows = computed(() => {
  const query = searchText.value.trim().toLocaleLowerCase()
  return rows.value.filter((row) => {
    if (accountFilter.value !== 'all' && String(row.account_id) !== accountFilter.value) return false
    if (statusFilter.value !== 'all' && row.platform_status !== statusFilter.value && row.status !== statusFilter.value) return false
    const planDate = String(row.schedule_at ?? '').slice(0, 10)
    if (dateFrom.value && planDate < dateFrom.value) return false
    if (dateTo.value && planDate > dateTo.value) return false
    if (query && ![row.product_name, row.title, row.product_id, row.account_name]
      .some((value) => String(value ?? '').toLocaleLowerCase().includes(query))) return false
    return true
  }).sort((a, b) => {
    const riskA = ['needs_review', 'submission_uncertain', 'submitting'].includes(a.platform_status) ? 0 : a.status === 'awaiting_confirmation' ? 1 : 2
    const riskB = ['needs_review', 'submission_uncertain', 'submitting'].includes(b.platform_status) ? 0 : b.status === 'awaiting_confirmation' ? 1 : 2
    return riskA - riskB || String(b.updated_at).localeCompare(String(a.updated_at))
  })
})

const pageCount = computed(() => Math.max(1, Math.ceil(filteredRows.value.length / pageSize.value)))
const visibleRows = computed(() => {
  const start = (currentPage.value - 1) * pageSize.value
  return filteredRows.value.slice(start, start + pageSize.value)
})
const firstVisibleRow = computed(() => filteredRows.value.length === 0 ? 0 : (currentPage.value - 1) * pageSize.value + 1)
const lastVisibleRow = computed(() => Math.min(currentPage.value * pageSize.value, filteredRows.value.length))

watch([accountFilter, statusFilter, searchText, dateFrom, dateTo, pageSize], () => {
  currentPage.value = 1
})

watch(pageCount, (count) => {
  if (currentPage.value > count) currentPage.value = count
})

function queueStatus(row: QueueRow): string {
  if (row.status === 'cancelled') return '已取消'
  if (row.status === 'awaiting_confirmation') return '待确认'
  return '已排期'
}

function platformStatus(status: string): string {
  const labels: Record<string, string> = {
    not_uploaded: '待上传',
    uploading: '上传中',
    uploaded_waiting_publish: '待手动发布',
    submitting: '发布提交中',
    submitted_review: '审核中',
    needs_review: '需核查',
    submission_uncertain: '发布结果待核查',
    published: '已发布'
  }
  return labels[status] ?? '未知状态'
}

function platformTone(status: string): string {
  if (status === 'needs_review' || status === 'submission_uncertain') return 'danger'
  if (status === 'published') return 'success'
  if (status === 'submitted_review' || status === 'uploading' || status === 'submitting') return 'info'
  if (status === 'uploaded_waiting_publish') return 'warning'
  return 'muted'
}

function formatTime(value: string): string {
  if (!value) return '—'
  const normalized = value.replace('T', ' ')
  return normalized.length > 16 ? normalized.slice(0, 16) : normalized
}

function fileName(value: string): string {
  return value.split(/[\\/]/).filter(Boolean).pop() ?? '视频文件未读取'
}

async function openSelectionAccountStatus(): Promise<void> {
  emit('navigate', '选品设置')
  await nextTick()
  document.querySelector<HTMLElement>('[data-workspace-section-trigger~="selection-accounts"]')?.click()
  await nextTick()
  const section = document.querySelector<HTMLDetailsElement>('details[data-workspace-section="selection-accounts"]')
  if (section) {
    section.open = true
    section.scrollIntoView({ block: 'nearest' })
  }
}

useAppRefresh(() => refresh())
onMounted(() => {
  void refresh()
  overviewTimer = setInterval(() => {
    const currentRun = workflow.value?.batches.some(batch => ['in_progress', 'needs_retry'].includes(batch.state))
    if (!workflowLoading.value && (overviewDialog.value?.open || currentRun)) void refreshWorkflow()
  }, 15_000)
})
onBeforeUnmount(() => {
  ++workflowRequest
  if (overviewTimer) clearInterval(overviewTimer)
})
</script>

<template>
  <section class="dashboard">
    <header class="dashboard-heading" data-workspace-section="dashboard-today">
      <div>
        <div class="eyebrow">工作台</div>
        <h1>今天的工作</h1>
        <p>从选品开始，随时查看发布和千川素材进度。</p>
      </div>
      <div class="heading-actions">
        <button type="button" class="button button-quiet" :disabled="loading || workflowLoading" @click="refresh">
          <span class="refresh-mark" :class="{ spinning: loading || workflowLoading }">↻</span>{{ loading || workflowLoading ? '正在更新' : '刷新数据' }}
        </button>
        <button type="button" class="button button-primary" @click="emit('navigate', '选品设置')">开始选品</button>
      </div>
    </header>

    <div v-if="loadError" class="load-error" role="alert">
      <span>{{ loadError }}</span>
      <button type="button" @click="refresh">重试</button>
    </div>

    <section v-if="workflow?.selectionAttention?.length" class="task-card" aria-label="选品账号待处理">
      <div class="task-heading">
        <div>
          <h2>选品账号待处理</h2>
          <span>{{ workflow.selectionAttention.length }} 个账号</span>
        </div>
        <button type="button" class="text-action" @click="openSelectionAccountStatus">查看账号状态 <span>→</span></button>
      </div>
      <ul class="selection-attention-list">
        <li v-for="account in workflow.selectionAttention" :key="account.accountId" class="attention-item">
          <span><strong>{{ account.accountName }}</strong><small>{{ account.reasons.join('；') }}</small></span>
        </li>
      </ul>
    </section>

    <section class="workflow-card overview-card" aria-label="执行进度">
      <div class="section-heading">
        <div>
          <h2>执行进度</h2>
          <span v-if="currentBatch">{{ workflow?.batch?.manualPause ? '已暂停' : batchState(currentBatch.state) }} · {{ formatTime(currentBatch.created_at) }}</span>
        </div>
        <button type="button" class="button button-quiet" @click="openOverview('workflow')">查看批次明细</button>
      </div>
      <p v-if="workflowError" class="overview-empty" role="alert">{{ workflowError }}</p>
      <p v-else-if="!workflow?.batch" class="overview-empty">{{ workflowLoading ? '读取批次进度…' : '暂无选品批次记录' }}</p>
      <div v-else class="overview-stages">
        <article v-for="card in workflowCards" :key="card.label" class="overview-stage">
          <h3>{{ card.label }}</h3>
          <strong>{{ countLabel(card.count, card.target) }}</strong>
          <progress v-if="card.count !== null && card.target" :aria-label="card.label"
            :value="Math.min(card.count, card.target)" :max="card.target" />
          <small>{{ card.note }}</small>
        </article>
      </div>
      <div class="overview-links">
        <button v-if="supplementSummary.plans" type="button" class="button button-quiet" @click="openOverview('workflow')">
          原计划补料 · 已追加 {{ supplementSummary.applied }} · 待处理 {{ supplementSummary.pending }} · 待核查 {{ supplementSummary.review }}
        </button>
        <button type="button" class="button button-quiet" @click="openOverview('removals')">
          删除记录 · 已确认 {{ removalSummary.deleted }} · 待处理 {{ removalSummary.pending }} · 待核查 {{ removalSummary.review }}
        </button>
        <button type="button" class="button button-quiet" @click="openOverview('operations')">
          账号经营 · {{ knownFollowers }}/{{ workflow?.accounts.length ?? 0 }} 个账号有粉丝记录
        </button>
      </div>
    </section>

    <Teleport to="body">
      <dialog ref="overviewDialog" class="overview-dialog" aria-labelledby="overview-title">
        <header class="overview-dialog-header">
          <h2 id="overview-title">运营明细</h2>
          <form method="dialog"><button type="submit" class="button button-quiet">关闭</button></form>
        </header>
        <div class="overview-dialog-toolbar">
          <div class="overview-tabs" role="group" aria-label="明细类型">
            <button type="button" class="button" :aria-pressed="detailTab === 'workflow'" @click="detailTab = 'workflow'; detailAccount = ''">批次执行</button>
            <button type="button" class="button" :aria-pressed="detailTab === 'removals'" @click="detailTab = 'removals'; detailAccount = ''">素材删除</button>
            <button type="button" class="button" :aria-pressed="detailTab === 'operations'" @click="detailTab = 'operations'; detailAccount = ''">账号经营</button>
          </div>
          <div class="overview-filters">
            <label v-if="detailTab === 'workflow'">批次
              <select v-model="batchFilter">
                <option value="">当前批次</option>
                <option v-for="batch in workflow?.batches ?? []" :key="batch.batch_id" :value="batch.batch_id">
                  {{ formatTime(batch.created_at) }} · {{ batchState(batch.state) }}
                </option>
              </select>
            </label>
            <label>账号
              <select v-model="detailAccount">
                <option value="">全部账号</option>
                <option v-for="account in (detailTab === 'workflow' ? workflow?.batchAccounts : workflow?.accounts) ?? []"
                  :key="account.id" :value="account.id">{{ account.name }}</option>
              </select>
            </label>
            <button type="button" class="button button-quiet" :disabled="workflowLoading" @click="refreshWorkflow">
              {{ workflowLoading ? '读取中…' : '刷新' }}
            </button>
          </div>
        </div>
        <div class="overview-dialog-body" :aria-busy="workflowLoading">
          <p v-if="workflowError" class="overview-empty" role="alert">{{ workflowError }}</p>
          <p v-else-if="!workflow" class="overview-empty">读取本机运营记录…</p>
          <template v-else-if="detailTab === 'workflow'">
            <p v-if="!visibleBatchAccounts.length" class="overview-empty">此批次没有已登记的账号任务。</p>
            <details v-for="account in visibleBatchAccounts" :key="`${workflow.batchId}:${account.id}`" class="overview-account">
              <summary>
                <strong>{{ account.name }}</strong>
                <span>{{ batchState(account.state) }}<template v-if="account.stage && account.stage !== account.state"> · {{ batchState(account.stage) }}</template></span>
                <span>加车 {{ countLabel(account.products.filter(product => product.cartAdded).length, account.target) }}</span>
                <span>抖音 {{ countLabel(account.products.filter(product => product.publishStatus === 'published').length, account.target) }}</span>
                <span>千川添加 {{ account.products.filter(hasQianchuanProduct).length }}</span>
              </summary>
              <p v-if="account.reason" class="overview-empty">{{ account.reason }}</p>
              <p v-if="!account.products.length" class="overview-empty">此账号还没有关联商品记录。</p>
              <div v-else class="overview-table-wrap">
                <table class="overview-table">
                  <thead><tr><th>商品</th><th>选品 / 抖音</th><th>素材下载</th><th>千川商品 / 计划</th><th>千川上传</th><th>原计划补料</th></tr></thead>
                  <tbody>
                    <tr v-for="product in account.products" :key="product.id">
                      <td><strong>{{ product.title || '商品' }}</strong><small>{{ product.id }}</small>
                        <small v-for="reason in product.reasons" :key="reason" class="overview-reason">{{ reason }}</small>
                      </td>
                      <td>{{ product.cartAdded ? '已确认加车' : product.skipped ? '已跳过' : product.cartAttempted ? '加车待核查' : '待选品' }}
                        <small>{{ product.publishStatus ? platformStatus(product.publishStatus) : '无发布回执' }}</small>
                      </td>
                      <td v-if="product.download">
                        <strong>{{ countLabel(product.download.count, product.download.target) }} 条</strong>
                        <small>{{ workflowStatus(product.download.status) }}</small>
                        <small v-if="product.download.reason" class="overview-reason">{{ product.download.reason }}</small>
                      </td>
                      <td v-else>未登记下载
                        <small v-if="product.materialRunStatus">
                          {{ product.materialRunStatus === 'completed' ? '素材任务已完成' : workflowStatus(product.materialRunStatus) }}
                        </small>
                      </td>
                      <td>{{ workflowStatus(product.qianchuanStatus) }}
                        <small v-if="product.planIds.length">计划 ID {{ product.planIds.join('、') }}</small>
                      </td>
                      <td>
                        <strong>回读 {{ product.uploadSucceeded }} 条</strong>
                        <small>待处理 {{ product.uploadPending }} · 失败 {{ product.uploadFailed }}</small>
                        <small v-if="product.materialRunStatus === 'completed'">已达登记的上传目标</small>
                        <small v-if="product.uploadReview">其中待核查 {{ product.uploadReview }} 条</small>
                      </td>
                      <td>
                        <template v-for="plan in product.supplement" :key="plan.planId">
                          <strong>{{ countLabel(plan.confirmed, plan.target) }} 条</strong>
                          <small v-if="plan.confirmed !== null && plan.confirmed < plan.target">缺 {{ plan.target - plan.confirmed }} 条</small>
                          <small>已追加 {{ plan.applied }} · 等待 {{ plan.pending }} · 待核查 {{ plan.review }}</small>
                          <small v-if="plan.reason">{{ plan.reason }}</small>
                        </template>
                        <span v-if="!product.supplement.length">无补料记录</span>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </details>
          </template>
          <template v-else-if="detailTab === 'removals'">
            <p class="overview-empty">本机删除回执。明细显示最近 50 条记录。</p>
            <div v-if="removalTotals.length" class="overview-badges">
              <span v-for="row in removalTotals" :key="`${row.accountId}:${row.status}`">
                {{ accountName(row.accountId) }} · {{ workflowStatus(row.status) }} {{ row.count }}
              </span>
            </div>
            <div v-if="visibleRemovalRows.length" class="overview-table-wrap">
              <table class="overview-table">
                <thead><tr><th>账号</th><th>广告主</th><th>素材 ID</th><th>处理结果</th><th>更新时间</th></tr></thead>
                <tbody><tr v-for="row in visibleRemovalRows" :key="row.id">
                  <td>{{ accountName(row.accountId) }}</td><td>{{ row.advertiserId || '—' }}</td><td>{{ row.materialId }}</td>
                  <td>{{ workflowStatus(row.status) }}<small v-if="row.reason">{{ row.reason }}</small></td><td>{{ formatTime(row.updatedAt) }}</td>
                </tr></tbody>
              </table>
            </div>
            <p v-else class="overview-empty">当前范围内没有最近删除记录。</p>
          </template>
          <template v-else>
            <p class="overview-empty">粉丝数取账号最近保存的记录。其余指标等待接入对应账号报表。</p>
            <div v-if="visibleOperationAccounts.length" class="overview-table-wrap">
              <table class="overview-table">
                <thead><tr><th>账号</th><th>粉丝数</th><th>投流消耗</th><th>出单数</th><th>退单数</th><th>实际盈利</th></tr></thead>
                <tbody><tr v-for="account in visibleOperationAccounts" :key="account.id">
                  <td><strong>{{ account.name }}</strong></td>
                  <td>{{ account.followers === null ? '未拉取' : account.followers.toLocaleString('zh-CN') }}</td>
                  <td>待接入</td><td>待接入</td><td>待接入</td><td>待接入</td>
                </tr></tbody>
              </table>
            </div>
            <p v-else class="overview-empty">本机没有账号记录。</p>
          </template>
        </div>
      </dialog>
    </Teleport>

    <section class="metric-grid" aria-label="运营数据概览">
      <article v-for="metric in metrics" :key="metric.label" class="metric-card">
        <div class="metric-top">
          <span class="metric-label">{{ metric.label }}</span>
          <span class="metric-mark" :class="metric.tone">{{ metric.mark }}</span>
        </div>
        <div class="metric-value">{{ metric.value }}</div>
        <div class="metric-note">{{ metric.note }}</div>
      </article>
    </section>

    <section class="workflow-card" aria-label="业务流程" data-workspace-section="dashboard-actions">
      <div class="section-heading">
        <div>
          <h2>常用操作</h2>
          <span>按顺序查看每一步</span>
        </div>
        <div class="account-scope"><i></i>统计所有账号</div>
      </div>
      <div class="workflow-steps">
        <button type="button" class="workflow-step" @click="emit('navigate', '选品设置')">
          <span class="step-icon step-blue">01</span>
          <span class="step-copy"><b>开始选品</b><small>{{ products.length }} 个商品已选</small></span>
          <span class="step-arrow">›</span>
        </button>
        <button type="button" class="workflow-step" @click="emit('navigate', '发布队列')">
          <span class="step-icon step-purple">02</span>
          <span class="step-copy"><b>查看发布</b><small>{{ activeRows.length }} 条发布任务</small></span>
          <span class="step-arrow">›</span>
        </button>
        <button type="button" class="workflow-step" @click="emit('navigate', '千川计划')">
          <span class="step-icon step-green">03</span>
          <span class="step-copy"><b>千川投放</b><small>自动下载、上传并创建计划</small></span>
          <span class="step-arrow">›</span>
        </button>
      </div>
    </section>

    <section class="task-card" data-workspace-section="dashboard-attention">
      <div class="task-heading">
        <div>
          <h2>需要你处理</h2>
          <span>没有待处理事项时，流程会继续运行</span>
        </div>
        <button type="button" class="text-action" @click="emit('navigate', '发布队列')">查看发布进度 <span>→</span></button>
      </div>

      <div v-if="attentionRows.length" ref="attentionList" class="attention-list product-list-scroll">
        <button v-for="row in visibleAttention" :key="row.id" type="button" class="attention-item product-list-lazy-row" @click="emit('navigate', '发布队列')">
          <span><strong>{{ row.product_name || row.title || '未命名商品' }}</strong><small>{{ row.account_name }} · {{ row.status === 'awaiting_confirmation' ? '待确认' : platformStatus(row.platform_status) }}</small></span>
          <span class="attention-arrow">查看 ›</span>
        </button>
      </div>
      <p v-else class="attention-empty">当前没有需要你手动处理的发布任务。</p>
      <ProductListPageSize label="待处理发布任务" v-bind="attentionPager" @update:size="attentionPage.setSize" @update:page="attentionPage.setPage" />

      <details class="task-details">
        <summary>查看全部任务与筛选（{{ rows.length }}）</summary>

      <div class="filters">
        <label class="search-field">
          <span aria-hidden="true">⌕</span>
          <input v-model="searchText" type="search" placeholder="搜索商品名称或商品 ID" aria-label="搜索商品名称或商品 ID" />
        </label>
        <label class="filter-select">
          <span>账号</span>
          <select v-model="accountFilter" aria-label="按账号筛选">
            <option value="all">全部账号</option>
            <option v-for="account in accounts" :key="account.id" :value="String(account.id)">{{ account.name }}</option>
          </select>
        </label>
        <label class="filter-select">
          <span>状态</span>
          <select v-model="statusFilter" aria-label="按状态筛选">
            <option value="all">全部状态</option>
            <option value="awaiting_confirmation">待确认</option>
            <option value="scheduled">已排期</option>
            <option value="not_uploaded">待上传</option>
            <option value="uploading">上传中</option>
            <option value="uploaded_waiting_publish">待手动发布</option>
            <option value="submitting">发布提交中</option>
            <option value="submitted_review">审核中</option>
            <option value="needs_review">需核查</option>
            <option value="submission_uncertain">发布结果待核查</option>
            <option value="published">已发布</option>
            <option value="cancelled">已取消</option>
          </select>
        </label>
        <label class="filter-select date-filter">
          <span>计划日期</span>
          <input v-model="dateFrom" type="date" aria-label="计划日期起始" />
        </label>
        <span class="date-separator">至</span>
        <label class="filter-select date-filter date-to">
          <span class="visually-hidden">计划日期结束</span>
          <input v-model="dateTo" type="date" aria-label="计划日期结束" />
        </label>
        <button v-if="dateFrom || dateTo || searchText || accountFilter !== 'all' || statusFilter !== 'all'" type="button" class="clear-filters" @click="dateFrom = ''; dateTo = ''; searchText = ''; accountFilter = 'all'; statusFilter = 'all'">清除筛选</button>
      </div>

      <div class="table-meta"><span>共 <b>{{ filteredRows.length }}</b> 条任务</span><span v-if="loading" class="loading-copy">正在读取本地队列…</span></div>
      <div :key="[currentPage, pageSize, accountFilter, statusFilter, searchText, dateFrom, dateTo].join(':')" class="table-wrap product-list-scroll" tabindex="0" aria-label="发布任务列表">
        <table>
          <thead>
            <tr><th>账号</th><th>商品 / 视频</th><th>队列状态</th><th>平台状态</th><th>计划时间</th><th>最近更新</th><th class="action-column">操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="row in visibleRows" :key="row.id" class="product-list-lazy-row">
              <td><span class="account-name"><i :class="{ 'account-a': row.account_id === 1, 'account-c': row.account_id === 3 }"></i>{{ row.account_name }}</span></td>
              <td class="product-cell">
                <b :title="row.product_name || row.title">{{ row.product_name || row.title || '未命名商品' }}</b>
                <small :title="row.product_id">商品 ID：{{ row.product_id || '—' }}<template v-if="row.video_path"> · {{ fileName(row.video_path) }}</template></small>
                <small v-if="row.platform_error" class="row-error" :title="row.platform_error">{{ row.platform_error }}</small>
              </td>
              <td><span class="queue-pill" :class="{ 'queue-pending': row.status === 'awaiting_confirmation', 'queue-cancelled': row.status === 'cancelled' }">{{ queueStatus(row) }}</span></td>
              <td><span class="platform-pill" :class="platformTone(row.platform_status)"><i></i>{{ platformStatus(row.platform_status) }}</span></td>
              <td class="time-cell">{{ formatTime(row.schedule_at) }}</td>
              <td class="time-cell">{{ formatTime(row.updated_at) }}</td>
              <td class="action-column"><button type="button" class="row-action" @click="emit('navigate', '发布队列')">查看任务</button></td>
            </tr>
            <tr v-if="!loading && !loadError && filteredRows.length === 0">
          <td colspan="7" class="empty-state">
                <span class="empty-icon">▤</span>
                <b>{{ rows.length ? '没有符合筛选条件的任务' : '还没有发布任务' }}</b>
                <span>{{ rows.length ? '调整账号、状态或搜索条件后再试。' : '完成选品并生成 9:16 视频后，任务会自动进入发布队列。' }}</span>
                <button v-if="!rows.length" type="button" class="button button-primary" @click="emit('navigate', '选品设置')">去选品</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <footer class="table-footer">
        <span>列表按需处理顺序排列；“需核查”任务请先在创作者中心确认，避免重复上传。</span>
        <div class="table-pagination">
          <span>{{ firstVisibleRow }}–{{ lastVisibleRow }} / {{ filteredRows.length }}</span>
          <button type="button" class="button button-quiet refresh-list" :disabled="loading" @click="refresh">更新列表</button>
        </div>
      </footer>
      <ProductListPageSize label="全部发布任务" :page="currentPage" :size="pageSize" :total="filteredRows.length" @update:size="pageSize = $event; currentPage = 1" @update:page="currentPage = $event" />
      </details>
    </section>
  </section>
</template>

<style scoped>
.overview-card .section-heading h2,.overview-dialog-header h2{display:inline}
.overview-stages{display:grid;grid-template-columns:repeat(auto-fit,minmax(142px,1fr));gap:8px;margin-top:10px}
.overview-stage{display:grid;align-content:start;gap:3px;min-width:0;border:1px solid var(--border);border-radius:7px;padding:8px 10px}
.overview-stage h3{margin:0;font-size:12px;color:var(--text-muted);font-weight:600}
.overview-stage strong{font-size:21px;line-height:1.2;font-variant-numeric:tabular-nums}
.overview-stage progress{width:100%;height:6px;accent-color:var(--brand)}
.overview-stage small,.overview-table small{display:block;font-size:11px;color:var(--text-muted)}
.overview-links,.overview-tabs,.overview-filters,.overview-badges{display:flex;align-items:center;flex-wrap:wrap;gap:7px}
.overview-links{margin-top:9px}
.overview-links button,.overview-tabs button{min-height:29px}
.overview-tabs button[aria-pressed=true]{background:var(--brand-soft);color:var(--brand)}
.overview-dialog{height:min(690px,90vh);width:min(1120px,calc(100vw - 34px));max-width:none;margin:auto;padding:0;border:1px solid var(--border);border-radius:var(--radius);color:var(--text);background:#fff;box-shadow:var(--shadow-card)}
.overview-dialog[open]{display:flex;flex-direction:column}
.overview-dialog::backdrop{background:rgba(24,35,58,.34)}
.overview-dialog-header,.overview-dialog-toolbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;padding:11px 15px;border-bottom:1px solid var(--border)}
.overview-dialog-header h2{font-size:17px}
.overview-dialog-header form{margin:0}
.overview-filters label{display:flex;align-items:center;gap:5px;color:var(--text-muted);font-size:12px}
.overview-filters select{max-width:min(37vw,210px);min-height:32px;border:1px solid var(--border);border-radius:5px;background:#fff;color:var(--text)}
.overview-dialog-body{flex:1;overflow:auto;min-height:0;padding:12px 15px}
.overview-empty{padding:8px 0;color:var(--text-muted);font-size:12px}
.overview-badges{padding-bottom:9px}
.overview-badges span{border:1px solid var(--border);border-radius:5px;padding:3px 6px;font-size:12px}
.overview-account{margin-bottom:8px;border:1px solid var(--border);border-radius:7px;background:#fff}
.overview-account summary{padding:9px 11px;cursor:pointer;font-size:12px}
.overview-account summary span{display:inline-block;margin:0 0 0 12px;color:var(--text-muted)}
.overview-account .overview-empty{padding-left:11px}
.overview-table-wrap{overflow:auto}
.overview-table{min-width:710px;width:100%;border-collapse:collapse;text-align:left;font-size:12px}
.overview-table th,.overview-table td{padding:8px 9px;min-width:80px;border-bottom:1px solid var(--border);vertical-align:top;overflow-wrap:anywhere}
.overview-table th{background:#f7f9fc;color:var(--text-muted);white-space:nowrap}
.overview-table td:first-child{max-width:245px}
.overview-table small.overview-reason{margin-top:3px;color:#9a3d30}
.dashboard { display:flex; flex-direction:column; gap:16px; min-width:0; min-height:0; width:100%; overflow:auto; padding:2px 2px 10px; color:var(--text); }
.dashboard-heading { display:flex; align-items:center; justify-content:space-between; gap:20px; min-height:70px; }
.eyebrow { color:#78839a; font-size:11px; font-weight:700; letter-spacing:.11em; text-transform:uppercase; }
h1,h2,p { margin:0; }
.dashboard-heading h1 { margin-top:2px; font-size:22px; line-height:1.35; font-weight:700; letter-spacing:-.02em; }
.dashboard-heading p { margin-top:4px; color:var(--text-muted); font-size:12px; }
.heading-actions { display:flex; align-items:center; gap:9px; }
.button { display:inline-flex; align-items:center; justify-content:center; gap:7px; min-height:34px; padding:0 13px; border:1px solid var(--border); border-radius:6px; background:#fff; color:var(--text); font-size:12px; font-weight:600; transition:background .15s,border-color .15s,transform .15s; }
.button:hover:not(:disabled) { border-color:#aebdda; background:#f8faff; }
.button:disabled { cursor:wait; opacity:.7; }
.button-primary { border-color:var(--brand); background:var(--brand); color:#fff; box-shadow:0 3px 8px rgba(57,122,245,.16); }
.button-primary:hover:not(:disabled) { border-color:#2768df; background:#2768df; }
.button-quiet { background:#fff; }
.refresh-mark { display:inline-block; font-size:17px; line-height:1; }
.spinning { animation:spin .9s linear infinite; }
@keyframes spin { to { transform:rotate(360deg); } }
.load-error { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:10px 13px; border:1px solid #f0c8c5; border-radius:6px; background:#fff4f3; color:#ad3f3a; font-size:12px; }
.load-error button,.clear-filters { border:0; background:none; color:var(--brand); font:inherit; cursor:pointer; }
.metric-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:11px; }
.metric-card,.workflow-card,.task-card { border:1px solid var(--border); border-radius:var(--radius); background:#fff; box-shadow:var(--shadow-card); }
.metric-card { min-height:112px; padding:13px 15px 12px; border-top:3px solid #a9c4f7; }
.metric-card:nth-child(2) { border-top-color:#e9c181; }.metric-card:nth-child(3) { border-top-color:#8ac8d6; }.metric-card:nth-child(4) { border-top-color:#e6a29e; }.metric-card:nth-child(5) { border-top-color:#8fc9ae; }
.metric-top { display:flex; justify-content:space-between; align-items:center; }
.metric-label { color:var(--text-muted); font-size:12px; font-weight:600; }
.metric-mark { display:grid; place-items:center; width:25px; height:25px; border-radius:7px; font-size:11px; font-weight:700; }
.metric-mark.blue { color:var(--brand); background:var(--brand-soft); }.metric-mark.amber { color:#c88325; background:#fff5e8; }.metric-mark.cyan { color:#198b9b; background:#eaf9fb; }.metric-mark.red { color:#d64c47; background:#fff0ef; }.metric-mark.green { color:#288361; background:#eaf7f1; }
.metric-value { margin-top:2px; color:var(--text); font-size:26px; font-weight:700; line-height:1.25; font-variant-numeric:tabular-nums; }
.metric-note { margin-top:4px; color:var(--text-muted); font-size:10px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.workflow-card { padding:14px 16px 15px; }
.section-heading,.task-heading { display:flex; align-items:center; justify-content:space-between; gap:16px; }
.section-heading h2,.task-heading h2 { color:var(--text); font-size:14px; font-weight:700; }
.section-heading>div:first-child span,.task-heading>div:first-child span { margin-left:9px; color:#97a0b0; font-size:11px; }
.account-scope { display:flex; align-items:center; gap:7px; color:var(--text-muted); font-size:11px; }
.account-scope i { width:7px; height:7px; border-radius:50%; background:#55ae83; }
.workflow-steps { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); margin-top:12px; border:1px solid #edf0f5; border-radius:7px; background:#fbfcfe; }
.workflow-step { display:flex; align-items:center; min-width:0; gap:10px; padding:10px 14px; text-align:left; }
.workflow-step+.workflow-step { border-left:1px solid var(--border); }
.workflow-step:hover { background:#f5f8fd; }
.step-icon { display:grid; place-items:center; width:31px; height:31px; flex-shrink:0; border-radius:8px; font-size:10px; font-weight:700; }
.step-blue { color:var(--brand); background:var(--brand-soft); }.step-purple { color:#7c67d6; background:#f1efff; }.step-green { color:#288361; background:#eaf7f1; }
.step-copy { display:flex; flex-direction:column; min-width:0; gap:2px; }.step-copy b { color:#35405a; font-size:11px; }.step-copy small { color:#909bad; font-size:10px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.step-arrow { margin-left:auto; color:#b1bac8; font-size:20px; line-height:1; }
.task-card { min-height:0; padding:14px 16px 0; display:flex; flex-direction:column; }
.task-heading { padding-bottom:12px; }
.attention-list { display:flex; flex-direction:column; gap:7px; padding-bottom:13px; }
.attention-item { display:flex; align-items:center; justify-content:space-between; gap:12px; width:100%; padding:10px 12px; border:1px solid #edf0f5; border-radius:7px; background:var(--bg-app); text-align:left; color:#35415a; }
.attention-item:hover { background:var(--brand-soft); border-color:#c9d9f6; }
.attention-item span:first-child { display:flex; flex-direction:column; min-width:0; gap:4px; }
.attention-item strong { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; }
.attention-item small { color:#a24d41; font-size:11px; }
.selection-attention-list { display:grid; gap:6px; list-style:none; margin:0; padding:0; }
.attention-arrow { flex-shrink:0; color:var(--brand); font-size:11px; }
.attention-empty { margin:0 0 13px; padding:13px; border-radius:7px; background:#f1f8f4; color:#3f7557; font-size:12px; }
.task-details { border-top:1px solid #edf0f5; padding:11px 0 14px; }
.task-details summary { width:max-content; color:var(--brand); cursor:pointer; font-size:12px; font-weight:600; }
.task-details[open] summary { margin-bottom:12px; }
.text-action { border:0; background:none; color:var(--brand); font-size:11px; font-weight:600; cursor:pointer; }
.text-action span { padding-left:3px; font-size:14px; }
.filters { display:flex; align-items:end; gap:9px; flex-wrap:wrap; padding:10px; border:1px solid var(--border); border-radius:7px; background:#f8f9fb; }
.search-field { display:flex; align-items:center; gap:7px; min-width:215px; height:33px; padding:0 9px; border:1px solid #dfe4ec; border-radius:5px; background:#fff; color:#8a95a8; }
.search-field>span { font-size:20px; line-height:1; transform:rotate(-15deg); }
.search-field input { width:100%; min-width:0; border:0; outline:0; background:transparent; color:#313c53; font:inherit; font-size:11px; }
.search-field input::placeholder { color:#a3aaba; }
.filter-select { display:flex; align-items:center; gap:6px; height:33px; padding:0 8px; border:1px solid #dfe4ec; border-radius:5px; background:#fff; color:#8490a3; font-size:10px; }
.filter-select select,.filter-select input { border:0; outline:0; background:transparent; color:#3a465e; font:inherit; font-size:11px; }
.filter-select select { min-width:84px; cursor:pointer; }
.date-filter { gap:4px; }.date-filter input { width:116px; }.date-to { margin-left:-8px; }
.date-separator { align-self:center; margin:0 -5px; color:#9aa3b1; font-size:10px; }
.clear-filters { height:32px; padding:0 3px; font-size:10px; }
.table-meta { display:flex; justify-content:space-between; padding:10px 2px 7px; color:#8e98aa; font-size:10px; }
.table-meta b { color:#4c5870; }
.loading-copy { color:var(--brand); }
.table-wrap { min-height:140px; overflow:auto; border:1px solid var(--border); border-radius:6px; }
table { width:100%; min-width:920px; border-collapse:collapse; text-align:left; }
thead { position:sticky; top:0; z-index:1; background:#f6f8fb; }
th { height:34px; padding:0 10px; color:#7d879a; font-size:10px; font-weight:600; white-space:nowrap; }
td { height:55px; padding:7px 10px; border-top:1px solid #edf0f4; color:#48536a; font-size:10px; }
tbody tr:hover { background:#fafcff; }
.account-name { display:flex; align-items:center; gap:7px; white-space:nowrap; color:#46516a; font-size:10px; font-weight:600; }
.account-name i { width:7px; height:7px; border-radius:50%; background:#548ef1; }.account-name i.account-c { background:#8b76df; }
.product-cell { max-width:270px; }.product-cell b,.product-cell small { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }.product-cell b { max-width:255px; color:#35415a; font-size:11px; font-weight:600; }.product-cell small { max-width:260px; margin-top:2px; color:#9aa3b1; font-size:9px; }
.product-cell .row-error { color:#d1504a; }
.queue-pill,.platform-pill { display:inline-flex; align-items:center; gap:5px; white-space:nowrap; font-size:10px; }
.queue-pill { padding:3px 7px; border-radius:4px; background:#f0f3f8; color:#67738a; }.queue-pending { background:#fff5e7; color:#bb7c25; }.queue-cancelled { color:#98a0ad; background:#f3f4f6; }
.platform-pill { color:var(--text-muted); }.platform-pill i { width:6px; height:6px; border-radius:50%; background:#a9b1be; }.platform-pill.danger { color:#c84944; }.platform-pill.danger i { background:#dc5a55; }.platform-pill.success { color:#27825f; }.platform-pill.success i { background:#45a67c; }.platform-pill.info { color:var(--brand); }.platform-pill.info i { background:#4788ed; }.platform-pill.warning { color:#be7b22; }.platform-pill.warning i { background:#d59a42; }
.time-cell { color:var(--text-muted); font-size:10px; white-space:nowrap; font-variant-numeric:tabular-nums; }
.action-column { position:sticky; right:0; z-index:2; text-align:right; background:#fff; box-shadow:-5px 0 8px -8px #63718a; }
thead .action-column { z-index:3; background:#f6f8fb; }
tbody tr:hover .action-column { background:#fafcff; }
.row-action { border:1px solid #dce6f8; border-radius:4px; background:#fff; color:var(--brand); padding:4px 8px; font-size:10px; white-space:nowrap; }.row-action:hover { background:var(--brand-soft); }
.empty-state { height:172px; text-align:center; color:var(--text-muted); }.empty-state>* { display:block; margin:4px auto; }.empty-state b { color:var(--text); font-size:12px; }.empty-state>span:not(.empty-icon) { font-size:10px; }.empty-state .button { display:flex; width:max-content; margin-top:10px; }
.empty-icon { color:#b9c3d2; font-size:24px; }
.table-footer { display:flex; align-items:center; justify-content:space-between; gap:14px; min-height:48px; color:var(--text-muted); font-size:10px; }
.table-pagination { display:flex; align-items:center; gap:6px; white-space:nowrap; }
.table-pagination button:not(.button) { display:grid; place-items:center; width:24px; height:24px; border:1px solid var(--border); border-radius:4px; background:#fff; color:var(--text-muted); font-size:16px; }.table-pagination button:disabled { cursor:default; color:#c0c6d0; background:var(--bg-app); }
.table-pagination b { display:grid; place-items:center; width:23px; height:23px; border-radius:4px; background:var(--brand); color:#fff; font-size:10px; }
.page-total { margin-left:-5px; }
.table-footer .refresh-list { min-height:26px; margin-left:7px; padding:0 9px; font-size:10px; }
.visually-hidden { position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip:rect(0,0,0,0); white-space:nowrap; border:0; }
@media (max-width:1450px) { .metric-grid { grid-template-columns:repeat(3,minmax(0,1fr)); }.filters { gap:7px; }.search-field { flex:1 1 220px; }.dashboard-heading { gap:10px; }.heading-actions { flex-wrap:wrap; justify-content:flex-end; } }
@media (max-width:760px) { .dashboard-heading { align-items:flex-start; flex-direction:column; }.heading-actions { width:100%; }.metric-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }.workflow-steps { grid-template-columns:1fr; }.workflow-step+.workflow-step { border-left:0; border-top:1px solid var(--border); }.section-heading,.task-heading { align-items:flex-start; }.account-scope { display:none; } }
/* 统一页面标题、卡片与操作控件，保留现有信息量。 */
.dashboard { gap: 17px; padding: 4px 4px 17px; }
.dashboard-heading { min-height: 66px; }
.dashboard-heading h1 { font-size: 25px; letter-spacing: -.035em; }
.dashboard-heading p { font-size: 13px; }
.button { min-height: 32px; border-radius: var(--radius-control); font-size: 12px; }
.button:hover:not(:disabled) { border-color: var(--border-dark); background: var(--surface-muted); }
.button-primary { box-shadow: none; }
.button-primary:hover:not(:disabled) { border-color: var(--brand-hover); background: var(--brand-hover); color: #fff; }
.metric-grid { gap: 12px; }
.metric-card { min-height: 102px; padding: 15px 16px; border-top: 1px solid var(--border); }
.metric-card:nth-child(n) { border-top-color: var(--border); }
.metric-value { font-size: 27px; letter-spacing: -.03em; }
.workflow-card, .task-card { padding: 16px; }
.section-heading h2, .task-heading h2 { font-size: 16px; }
.filters { padding: 10px; border-radius: var(--radius-control); background: var(--surface-muted); }
.filter-select { min-height: 32px; border-radius: var(--radius-control); color: var(--text-muted); }
.table-wrap { border-radius: var(--radius-control); }
</style>
