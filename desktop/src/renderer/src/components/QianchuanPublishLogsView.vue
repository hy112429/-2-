<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import ProductListPageSize from './ProductListPageSize.vue'
import ProductSummary from './ProductSummary.vue'
import { useAppRefresh } from '../utils/app_refresh'

const stages = { douyin: '抖音发布确认', download: '素材下载', upload: '千川上传', plan: '千川计划' }
type Stage = keyof typeof stages

interface ProductLog {
  key: string
  planId: number | null
  publishQueueId: number
  accountId: number
  accountName: string
  productId: string
  productName: string
  advertiserId: string
  remotePlanId: string
  publishedAt: string | null
  updatedAt: string
  stage: Stage
  status: string
  reason: string
  stages: Record<Stage, string>
  downloaded: number
  downloadTarget: number
  downloadReason: string
  uploadReason: string
  uploadIssues?: Array<{ status: string; stage: string; reason: string; count: number; screenshotPath?: string }>
  planReason: string
  uploadSummary: {
    total: number
    succeeded: number
    needsReview: number
    failed: number
    pending: number
    queued?: number
    uploading?: number
    remoteMaterialIds?: string[]
  }
}

interface PlanSnapshot {
  plan_name: string
  daily_budget_yuan: number
  roi_target: number
  scheduled_at: string
  schedule_state: string
  strategy_snapshot_json?: string
  screenshot_path?: string
}

interface LogEvent {
  id: string
  stage: Stage
  step?: string
  status: string
  message: string
  created_at: string
  event_type?: string
  job_id?: number
  supplement_id?: number
  screenshot_path?: string
  remote_plan_id?: string
  detail?: string
}
interface AccountOption { accountId: number; accountName: string }

const statusLabels: Record<string, string> = {
  complete: '已确认', published: '已发布', ready: '待发布', submitting: '发布中',
  blocked: '已阻塞', needs_review: '待核查', waiting: '等待中', running: '处理中',
  failed: '失败', partial: '待补齐', unknown: '未记录', not_required: '无需上传',
  awaiting_review: '等待素材审核'
}
const statusFilters = ['waiting', 'running', 'partial', 'failed', 'needs_review', 'blocked', 'ready', 'submitting', 'published']
const uploadStepLabels: Record<string, string> = {
  file_input: '选择上传文件', upload_wait: '等待上传完成', verify: '回读素材 ID',
  product_authorization: '商品投放授权', video_spec: '视频规格检查', local_quality: '本地素材质量检查'
}

function mainLogReason(item: ProductLog): string {
  const issue = item.stage === 'upload' ? item.uploadIssues?.[0] : undefined
  const step = issue && uploadStepLabels[issue.stage]
  return step && item.reason ? `${step} · ${item.reason}` : item.reason
}

function additionalUploadIssues(item: ProductLog): NonNullable<ProductLog['uploadIssues']> {
  return item.uploadIssues?.slice(item.stage === 'upload' ? 1 : 0) ?? []
}

function nextLogStep(item: ProductLog): string {
  if (item.status === 'awaiting_review') return '等待千川审核并回读结果'
  if (item.status === 'needs_review') {
    return item.stage === 'upload' ? '先核查对应素材的千川回执' : '先核对平台处理结果'
  }
  if (item.stage === 'upload' && item.status === 'waiting' && item.uploadSummary.queued) return '等待上传队列处理'
  return ''
}

function downloadIssue(item: ProductLog): string {
  return item.stage !== 'download' && ['partial', 'failed', 'blocked', 'needs_review'].includes(item.stages.download)
    ? item.downloadReason : ''
}
const emptyFilters = () => ({ accountId: '', keyword: '', stage: '' as Stage | '', status: '', startDate: '', endDate: '' })
const filters = ref(emptyFilters())
const items = ref<ProductLog[]>([])
const accountOptions = ref<AccountOption[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(25)
const selectedKey = ref('')
const selected = ref<ProductLog | null>(null)
const plan = ref<PlanSnapshot | null>(null)
const events = ref<LogEvent[]>([])
const loading = ref(false)
const detailLoading = ref(false)
const error = ref('')
const detailError = ref('')
const screenshotError = ref('')
let detailRequest = 0

const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))
const strategy = computed(() => {
  try {
    return (JSON.parse(plan.value?.strategy_snapshot_json || '{}') || {}) as {
      delivery_mode?: string; video_source?: string; long_running?: number
      delivery_start_date?: string; delivery_end_date?: string
    }
  } catch {
    return {}
  }
})
const materialSource = computed(() => ({
  smart: '仅智能优选', uploaded: '智能优选 + 自选上传视频',
  my_video: '智能优选 + 自选已发布视频', both: '智能优选 + 自选上传与已发布视频'
} as Record<string, string>)[strategy.value.video_source ?? ''] || '')
const scheduleLabel = computed(() => ({
  scheduled: '已确认定时', confirm_required: '已暂停，需重新确认', cancelled: '已取消', completed: '定时提交已完成'
} as Record<string, string>)[plan.value?.schedule_state ?? ''] || '已记录')

function statusLabel(status: string): string {
  return statusLabels[status] ?? status
}

function statusTone(status: string): string {
  if (['published', 'complete', 'succeeded', 'completed'].includes(status)) return 'success'
  if (['needs_review', 'blocked', 'failed', 'partial', 'rejected_quality', 'blocked_auth', 'blocked_binding'].includes(status)) return 'warning'
  return 'info'
}

function eventLabel(event: LogEvent): string {
  const labels: Record<string, string> = {
    PLAN_DRAFT_CREATED: '生成待发布计划',
    PLAN_SCHEDULE_SAVED: '保存或修改定时',
    PLAN_SCHEDULE_CANCELLED: '取消定时，保留草稿',
    PLAN_SCHEDULE_CONFIRM_REQUIRED: '定时授权需重新确认',
    PLAN_DEFERRED: '等待前置条件',
    PLAN_WAITING_BATCH: '等待所属抖音批次',
    PLAN_WAITING_MATERIALS: '等待可投放素材',
    PLAN_SUBMIT_STARTED: '开始提交千川',
    PLAN_PUBLISHED: '回读唯一千川计划 ID',
    PLAN_SUBMISSION_UNCERTAIN: '提交后等待核查回执',
    PLAN_RECEIPT_CONFLICT: '计划 ID 登记冲突',
    PLAN_BLOCKED: '发布前停止',
    PLAN_RECOVERED_TO_REVIEW: '中断后转待核查',
    PLAN_RETRY_QUEUED: '重新排队',
    PLAN_MANUALLY_RESOLVED: '人工核查结论',
    SUPPLEMENT_SUBMIT_STARTED: '开始追加素材',
    SUPPLEMENT_APPLIED: '追加素材成功',
    SUPPLEMENT_ALREADY_PRESENT: '原计划已含该素材',
    SUPPLEMENT_TARGET_MET: '回读原计划已达标',
    SUPPLEMENT_BASELINE_VERIFIED: '已核对原计划素材数量',
    SUPPLEMENT_DEFERRED: '保存前条件变化，等待续行',
    SUPPLEMENT_WAITING: '追加重新排队',
    SUPPLEMENT_SUBMISSION_UNCERTAIN: '追加结果待核查',
    SUPPLEMENT_BLOCKED: '追加前停止',
    video_query: '查询同款视频',
    download_started: '开始下载素材',
    baiying_fill_wait: '核对同款素材缺额',
    step17_enqueue_existing: '本地素材加入上传队列',
    step17_enqueue: '新增素材加入上传队列',
    file_input: '定位文件选择控件',
    product_authorization: '核对商品投放授权'
  }
  return labels[event.event_type || event.step || ''] || stages[event.stage]
}

function format(value?: string | null): string { return value ? value.replace('T', ' ') : '未记录' }

function checked(result: Record<string, unknown>): Record<string, unknown> {
  if (result.ok === false) throw new Error(String(result.error ?? '读取千川发布日志失败'))
  return result
}

async function loadDetails(item?: ProductLog): Promise<void> {
  const request = ++detailRequest
  selectedKey.value = item?.key ?? ''
  selected.value = null
  plan.value = null
  events.value = []
  detailError.value = ''
  screenshotError.value = ''
  detailLoading.value = !!item
  if (!item) return
  try {
    const result = checked(await window.api.qianchuan.planLogs({
      productLogs: true,
      ...(item.planId ? { id: item.planId } : { publishQueueId: item.publishQueueId })
    }))
    if (request !== detailRequest) return
    selected.value = result.item as ProductLog
    plan.value = result.plan as PlanSnapshot | null
    events.value = Array.isArray(result.events) ? result.events as LogEvent[] : []
  } catch (e) {
    if (request === detailRequest) detailError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (request === detailRequest) detailLoading.value = false
  }
}

async function load(): Promise<void> {
  if (loading.value) return
  loading.value = true
  error.value = ''
  try {
    const query = {
      productLogs: true,
      accountId: filters.value.accountId ? Number(filters.value.accountId) : undefined,
      keyword: filters.value.keyword.trim(),
      stage: filters.value.stage || undefined,
      status: filters.value.status || undefined,
      startDate: filters.value.startDate || undefined,
      endDate: filters.value.endDate || undefined,
      limit: pageSize.value
    }
    let result = checked(await window.api.qianchuan.planLogs({ ...query, offset: (page.value - 1) * pageSize.value }))
    total.value = Number(result.total ?? 0)
    if (page.value > pageCount.value) {
      page.value = pageCount.value
      result = checked(await window.api.qianchuan.planLogs({ ...query, offset: (page.value - 1) * pageSize.value }))
      total.value = Number(result.total ?? 0)
    }
    items.value = Array.isArray(result.items) ? result.items as ProductLog[] : []
    accountOptions.value = Array.isArray(result.accountOptions) ? result.accountOptions as AccountOption[] : []
    await loadDetails(items.value.find(item => item.key === selectedKey.value) ?? items.value[0])
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
    items.value = []
    total.value = 0
    await loadDetails()
  } finally {
    loading.value = false
  }
}

function search(): void { page.value = 1; void load() }
function reset(): void { filters.value = emptyFilters(); search() }
function move(next: number): void { if (next < 1 || next > pageCount.value || next === page.value) return; page.value = next; void load() }

async function openScreenshot(path: string): Promise<void> {
  screenshotError.value = ''
  try {
    const result = await window.api.publish.openScreenshot(path)
    if (!result.ok) throw new Error(result.error ?? '无法打开诊断截图')
  } catch (e) {
    screenshotError.value = e instanceof Error ? e.message : String(e)
  }
}

useAppRefresh(() => load())
onMounted(() => { void load() })
</script>

<template>
  <section class="logs-page">
    <header class="page-header">
      <h1>千川发布日志</h1>
      <button class="btn" type="button" :disabled="loading" @click="load">刷新</button>
    </header>
    <form class="filters-card" data-workspace-section="qc-log-filter" @submit.prevent="search">
      <label>商品<input v-model="filters.keyword" type="search" placeholder="商品名称或 ID" maxlength="120" :disabled="loading"></label>
      <label>账号
        <select v-model="filters.accountId" :disabled="loading">
          <option value="">全部账号</option>
          <option v-for="account in accountOptions" :key="account.accountId" :value="String(account.accountId)">
            {{ account.accountName || '账号' }}（ID {{ account.accountId }}）
          </option>
        </select>
      </label>
      <label>当前阶段
        <select v-model="filters.stage" :disabled="loading">
          <option value="">全部阶段</option>
          <option value="download">{{ stages.download }}</option>
          <option value="upload">{{ stages.upload }}</option>
          <option value="plan">{{ stages.plan }}</option>
        </select>
      </label>
      <label>状态
        <select v-model="filters.status" :disabled="loading">
          <option value="">全部状态</option>
          <option v-for="status in statusFilters" :key="status" :value="status">{{ statusLabel(status) }}</option>
        </select>
      </label>
      <label>开始日期<input v-model="filters.startDate" type="date" :disabled="loading"></label>
      <label>结束日期<input v-model="filters.endDate" type="date" :disabled="loading"></label>
      <div class="filter-actions">
        <button class="btn primary" type="submit" :disabled="loading">筛选</button>
        <button class="btn" type="button" :disabled="loading" @click="reset">重置</button>
      </div>
    </form>
    <p v-if="error" class="error-banner" role="alert">{{ error }}</p>
    <div class="logs-layout">
      <section class="plan-panel" data-workspace-section="qc-log-list">
        <div class="panel-title"><strong>商品发布记录</strong><span>{{ total }} 条</span></div>
        <div v-if="loading" class="panel-message">正在读取千川发布日志…</div>
        <div v-else-if="!items.length" class="panel-message">没有符合条件的商品发布记录。</div>
        <div v-else :key="[page, pageSize].join(':')" class="product-list-scroll log-list" role="region" aria-label="商品发布记录" tabindex="0">
          <article v-for="item in items" :key="item.key" class="plan-item product-list-lazy-row"
            :class="{ selected: selectedKey === item.key }">
            <span class="plan-head">
              <b>{{ stages[item.stage] }}</b><i class="state-pill" :class="'is-' + statusTone(item.status)">{{ statusLabel(item.status) }}</i>
              <button class="log-record-trigger" type="button" :aria-pressed="selectedKey === item.key" @click="loadDetails(item)">查看记录</button>
            </span>
            <ProductSummary details :product-id="item.productId" :title="item.productName"
              :account-name="item.accountName || ('账号 ' + item.accountId)" @details="loadDetails(item)">
              <small>发布队列 #{{ item.publishQueueId }}</small>
            </ProductSummary>
            <span>已下载 {{ item.downloaded }} · 已回读上传 {{ item.uploadSummary.succeeded }}/{{ item.uploadSummary.total }} · {{ format(item.updatedAt) }}</span>
            <span v-if="item.reason" class="list-reason">{{ mainLogReason(item) }}</span>
            <span v-if="item.uploadSummary.queued || item.uploadSummary.needsReview || item.uploadSummary.failed" class="list-counts">
              <template v-if="item.uploadSummary.queued">待上传 {{ item.uploadSummary.queued }} 条 </template>
              <template v-if="item.uploadSummary.needsReview">待核查 {{ item.uploadSummary.needsReview }} 条 </template>
              <template v-if="item.uploadSummary.failed">失败 {{ item.uploadSummary.failed }} 条</template>
            </span>
            <span v-for="(issue, index) in additionalUploadIssues(item).slice(0, 2)" :key="index" class="list-reason is-issue">
              {{ uploadStepLabels[issue.stage] || stages.upload }} · {{ issue.count }} 条{{ statusLabel(issue.status) }} · {{ issue.reason }}
            </span>
            <span v-if="additionalUploadIssues(item).length > 2">另有 {{ additionalUploadIssues(item).length - 2 }} 类上传问题，见详情</span>
            <span v-if="downloadIssue(item)" class="list-reason is-issue">百应补素材 · {{ downloadIssue(item) }}</span>
            <span v-if="nextLogStep(item)">{{ nextLogStep(item) }}</span>
            <span v-if="item.remotePlanId">计划 ID {{ item.remotePlanId }}</span>
          </article>
        </div>
        <ProductListPageSize label="商品发布记录" :page="page" :size="pageSize" :total="total" :disabled="loading"
          @update:size="pageSize = $event; search()" @update:page="move" />
      </section>
      <section class="detail-panel" data-workspace-section="qc-log-detail" aria-label="商品发布详情">
        <div v-if="detailLoading" class="panel-message">正在读取商品详情…</div>
        <p v-else-if="detailError" class="error-banner" role="alert">{{ detailError }}</p>
        <div v-else-if="selected" class="plan-detail">
          <header class="detail-header">
            <h2>{{ selected.productName || selected.productId }}</h2>
            <p>{{ selected.accountName || ('账号 ' + selected.accountId) }} · 商品 {{ selected.productId }} · 队列 #{{ selected.publishQueueId }}</p>
            <p>广告主 {{ selected.advertiserId || '未记录' }} · 最近更新 {{ format(selected.updatedAt) }}</p>
          </header>
          <div v-if="selected.reason || nextLogStep(selected)" class="log-checkpoint">
            <strong>{{ stages[selected.stage] }} · {{ statusLabel(selected.status) }}</strong>
            <p v-if="selected.reason">{{ mainLogReason(selected) }}</p>
            <p v-if="nextLogStep(selected)">{{ nextLogStep(selected) }}</p>
          </div>
          <div class="stage-grid">
            <article v-for="(name, stage) in stages" :key="stage" class="stage-card" :class="{ 'current-stage': stage === selected.stage }">
              <strong>{{ name }}</strong>
              <span class="state-pill" :class="'is-' + statusTone(selected.stages[stage])">{{ statusLabel(selected.stages[stage]) }}</span>
              <span v-if="stage === 'douyin' && selected.publishedAt">{{ format(selected.publishedAt) }}</span>
              <template v-if="stage === 'download' && selected.stages.download !== 'not_required'">
                <span>本地 {{ selected.downloaded }} 条<template v-if="selected.downloadTarget"> / 目标 {{ selected.downloadTarget }} 条</template></span>
                <span v-if="selected.downloadReason">{{ selected.downloadReason }}</span>
              </template>
              <template v-if="stage === 'upload' && selected.stages.upload !== 'not_required'">
                <span>已回读 {{ selected.uploadSummary.succeeded }} / {{ selected.uploadSummary.total }} 条任务</span>
                <span>待上传 {{ selected.uploadSummary.queued ?? selected.uploadSummary.pending }} · 上传中 {{ selected.uploadSummary.uploading ?? 0 }} · 待核查 {{ selected.uploadSummary.needsReview }} · 失败 {{ selected.uploadSummary.failed }}</span>
                <div v-for="(issue, index) in selected.uploadIssues" :key="index" class="upload-issue">
                  <b>{{ uploadStepLabels[issue.stage] || stages.upload }} · {{ issue.count }} 条{{ statusLabel(issue.status) }}</b>
                  <span>{{ issue.reason }}</span>
                  <button v-if="issue.screenshotPath" class="link-button" type="button" @click="openScreenshot(issue.screenshotPath)">查看上传诊断截图</button>
                </div>
                <span v-if="!selected.uploadIssues?.length && selected.uploadReason">{{ selected.uploadReason }}</span>
              </template>
              <template v-if="stage === 'plan'">
                <span v-if="selected.remotePlanId">计划 ID {{ selected.remotePlanId }}</span>
                <span v-else-if="!selected.planId">尚未生成计划</span>
                <span v-if="selected.planReason">{{ selected.planReason }}</span>
              </template>
            </article>
          </div>
          <details v-if="plan" class="record-details">
            <summary>计划设置与回执 · 任务 #{{ selected.planId }}</summary>
            <p>{{ plan.plan_name }} · 日预算 {{ plan.daily_budget_yuan }} 元<template v-if="strategy.delivery_mode"> · {{ strategy.delivery_mode }}</template>
              <template v-if="strategy.delivery_mode !== '放量投放'"> · 净成交 ROI {{ Number(plan.roi_target || 0).toFixed(2) }}</template></p>
            <p v-if="materialSource">{{ materialSource }}</p>
            <p v-if="strategy.delivery_mode">投放时间 {{ strategy.long_running ? '长期投放' : [strategy.delivery_start_date, strategy.delivery_end_date].filter(Boolean).join(' 至 ') || '未记录' }}</p>
            <p v-if="plan.scheduled_at">定时提交（北京时间）{{ format(plan.scheduled_at) }} · {{ scheduleLabel }}</p>
            <button v-if="plan.screenshot_path" class="link-button" type="button" @click="openScreenshot(plan.screenshot_path)">打开诊断截图</button>
          </details>
          <details v-if="selected.uploadSummary.remoteMaterialIds?.length" class="record-details">
            <summary>查看远端素材 ID</summary>
            <p>{{ selected.uploadSummary.remoteMaterialIds.join('、') }}</p>
          </details>
          <p v-if="screenshotError" class="error-banner" role="alert">{{ screenshotError }}</p>
          <section class="timeline">
            <div class="timeline-title"><h3>过程记录</h3><span>{{ events.length }} 条</span></div>
            <p v-if="!events.length" class="panel-message">该商品暂无过程记录。</p>
            <article v-for="event in events" :key="event.id" class="event">
              <div class="event-head"><strong>{{ eventLabel(event) }}</strong><time>{{ format(event.created_at) }}</time></div>
              <div class="event-meta">
                <span>{{ stages[event.stage] }}</span>
                <i v-if="event.status" class="state-pill" :class="'is-' + statusTone(event.status)">{{ statusLabel(event.status) }}</i>
                <span v-if="event.job_id">上传任务 #{{ event.job_id }}</span>
                <span v-if="event.supplement_id">追加任务 #{{ event.supplement_id }}</span>
              </div>
              <p v-if="event.message" class="message">{{ event.message }}</p>
              <small v-if="event.remote_plan_id">事件记录的计划 ID {{ event.remote_plan_id }}</small>
              <details v-if="event.detail || event.step || event.screenshot_path">
                <summary>查看诊断详情</summary>
                <p v-if="event.step">{{ event.step }}</p>
                <pre v-if="event.detail">{{ event.detail }}</pre>
                <button v-if="event.screenshot_path" class="link-button" type="button" @click="openScreenshot(event.screenshot_path)">打开诊断截图</button>
              </details>
            </article>
          </section>
        </div>
        <div v-else class="panel-message">选择商品查看发布过程。</div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.logs-page { display: flex; flex: 1; flex-direction: column; min-width: 0; min-height: 0; gap: 12px; overflow: auto; color: var(--text); }
.page-header, .panel-title, .timeline-title, .plan-head, .event-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.page-header h1 { margin: 0; font-size: 24px; }
.filters-card { display: flex; flex-wrap: wrap; align-items: end; gap: 8px 10px; padding: 12px; }
.filters-card, .plan-panel, .detail-panel { min-width: 0; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); box-shadow: var(--shadow-card); }
.filters-card label { display: grid; flex: 1 1 115px; min-width: 0; gap: 4px; color: var(--text-muted); font-size: 11px; }
.filters-card label:first-child { flex-grow: 2; }
.filters-card input, .filters-card select, .btn { width: 100%; min-width: 0; min-height: 32px; padding: 0 8px; border: 1px solid var(--border); border-radius: var(--radius-control); background: var(--bg-panel); color: var(--text); }
.btn { width: auto; padding: 0 12px; cursor: pointer; white-space: nowrap; }
.btn.primary { border-color: var(--brand); background: var(--brand); color: #fff; }
.btn:disabled { cursor: default; opacity: .5; }
.filter-actions { display: flex; gap: 7px; }
.logs-layout { display: grid; grid-template-columns: minmax(265px, 1fr) minmax(0, 2fr); align-items: start; gap: 12px; }
.plan-panel { display: flex; flex-direction: column; }
.panel-title, .timeline-title { padding: 10px 12px; border-bottom: 1px solid var(--border); font-size: 13px; }
.panel-title span, .timeline-title span, .plan-item span, .event-head time, .event-meta, .event small { color: var(--text-muted); font-size: 11px; }
.log-list { max-height: min(60vh, 560px); overflow: auto; }
.plan-item { display: grid; box-sizing: border-box; gap: 4px; width: 100%; padding: 8px 12px; border: 0; border-bottom: 1px solid var(--border); background: transparent; color: var(--text); text-align: left; overflow-wrap: anywhere; }
.plan-head { flex-wrap: wrap; }
.log-record-trigger { margin-left: auto; padding: 3px 7px; border: 1px solid var(--border); border-radius: var(--radius-control); background: var(--bg-panel); color: var(--brand); cursor: pointer; }
.plan-item:hover, .plan-item.selected { background: var(--brand-soft); }
.plan-item.selected { box-shadow: inset 3px 0 var(--brand); }
.plan-item strong { font-size: 12px; }
.plan-item .list-reason { color: var(--text); line-height: 1.45; }
.plan-item .list-reason.is-issue, .plan-item .list-counts { color: #8a452a; }
.state-pill { display: inline-flex; align-items: center; width: fit-content; min-height: 19px; padding: 1px 7px; border-radius: 10px; font-size: 10px; font-style: normal; }
.is-success { background: #e7f6ee; color: #087443; }
.is-info { background: var(--brand-soft); color: var(--brand); }
.is-warning { background: #fff4dc; color: #8a5b00; }
.plan-detail { max-height: min(70vh, 670px); overflow: auto; padding: 13px; }
.detail-header h2 { margin: 0; font-size: 15px; overflow-wrap: anywhere; }
.detail-header p, .record-details, .message { margin: 5px 0; font-size: 12px; overflow-wrap: anywhere; }
.detail-header p { color: var(--text-muted); }
.log-checkpoint { margin-top: 8px; padding: 7px 10px; border: 1px solid var(--border); border-radius: var(--radius-control); font-size: 12px; line-height: 1.4; overflow-wrap: anywhere; }
.log-checkpoint p { margin: 3px 0 0; }
.stage-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 7px; margin: 10px 0; }
.stage-card { display: flex; flex-direction: column; align-items: flex-start; gap: 4px; min-width: 0; padding: 8px 10px; border: 1px solid var(--border); border-radius: var(--radius-control); font-size: 11px; overflow-wrap: anywhere; }
.stage-card.current-stage { border-color: var(--brand); }
.stage-card > span:not(.state-pill) { color: var(--text-muted); }
.upload-issue { display: grid; gap: 3px; width: 100%; padding-top: 5px; border-top: 1px solid var(--border); }
.upload-issue .link-button { justify-self: start; }
.record-details { padding: 6px 0; border-bottom: 1px solid var(--border); }
.timeline-title { padding: 9px 0; }
.timeline-title h3 { margin: 0; font-size: 13px; }
.event { padding: 8px 0; border-bottom: 1px solid var(--border); }
.event-head strong { font-size: 12px; }
.event-meta { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; margin-top: 4px; }
.event details { margin-top: 4px; color: var(--text-muted); font-size: 11px; }
summary { cursor: pointer; }
.event pre { max-height: 200px; margin: 5px 0; padding: 8px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; border-radius: var(--radius); background: var(--bg-app); }
.link-button { padding: 0; border: 0; background: none; color: var(--brand); cursor: pointer; }
.panel-message, .error-banner { padding: 12px; color: var(--text-muted); text-align: center; font-size: 12px; }
.error-banner { margin: 0; border: 1px solid var(--border); border-radius: var(--radius); background: #fdecea; color: #a33125; }
@media (max-width: 760px) { .logs-layout { grid-template-columns: 1fr; } .log-list { max-height: 36vh; } .plan-detail { max-height: none; } }
</style>
