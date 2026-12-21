<script setup lang="ts">
import ProductListPageSize, { useProductListPage } from './ProductListPageSize.vue'
import ProductSummary from './ProductSummary.vue'
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { notifyGlobal } from '../utils/notifications'
import { useAppRefresh } from '../utils/app_refresh'
import QianchuanViolationsView from './QianchuanViolationsView.vue'

interface Target { account_id: number; account_name: string; qianchuan_account_id: number | null; principal_account_id: number | null; target_ready?: boolean; target_error?: string; qc_name: string | null; qc_id: string | null }
interface QianchuanAccount { id: number; qc_name: string | null; qc_id: string | null; subject?: string | null; login_state?: string }
interface Asset { assetId: number; fileName: string; productId: string; eligible: boolean; reason?: string; qualityVerdict?: string }
interface Job { id: number; materialName: string; productId: string; status: string; scheduledDate: string; remoteMaterialId?: string; reviewStatus?: string; materialEvaluation?: string; evaluationCheckedAt?: string; reason?: string; screenshotPath?: string; autoRetryCount?: number; nextRetryAt?: string | null; verificationName?: string; verificationCheckedAt?: string }
interface PostPublishRun { publishQueueId: number; accountId: number; productId: string; productName: string; status: string; stage: string; reason: string; attemptCount: number; videoCount: number; assetIds: number[]; uploadJobIds: number[]; updatedAt: string; canRetry: boolean; cartDownload?: { status: string; targetCount: number; uniqueCount: number; availableCount: number; error: string; nextRetryAt: string } }
interface Limits { perProductVideos: number; perAccountProducts: number; perAccountVideos: number; perGroupProducts: number; perGroupVideos: number; maxConcurrentUploads: number; minStepDelayMs: number; maxStepDelayMs: number }

const props = defineProps<{
  settingsDialogOpen: boolean
  settingsTab: 'plan' | 'upload' | 'limits'
}>()
const emit = defineEmits<{
  (event: 'navigate', value: string): void
  (event: 'open-qianchuan-accounts'): void
}>()
const targets = ref<Target[]>([])
const qianchuanAccounts = ref<QianchuanAccount[]>([])
const accountId = ref(0)
const qcId = ref(0)
const assets = ref<Asset[]>([])
const jobs = ref<Job[]>([])
const refreshingStatus = ref<Set<number>>(new Set())
const selected = ref<Set<number>>(new Set())
const busy = ref(false)
const loading = ref(false)
const message = ref('')
const progress = ref('')
const retryEnabled = ref(true)
const postPublishEnabled = ref(true)
const postPublishRuns = ref<PostPublishRun[]>([])
const runPage = useProductListPage(postPublishRuns, 30)
const settingsRunPage = useProductListPage(postPublishRuns, 30)
const uploadPage = useProductListPage(jobs)
const assetPage = useProductListPage(assets)
const { items: visibleRuns, bind: runPager, list: runList } = runPage
const { items: visibleSettingsRuns, bind: settingsRunPager, list: settingsRunList } = settingsRunPage
const { items: visibleUploads, bind: uploadPager, list: uploadList } = uploadPage
const { items: visibleAssets, bind: assetPager, list: assetList } = assetPage
const limits = reactive<Limits>({ perProductVideos: 10, perAccountProducts: 5, perAccountVideos: 50, perGroupProducts: 25, perGroupVideos: 250, maxConcurrentUploads: 1, minStepDelayMs: 800, maxStepDelayMs: 2000 })
const accounts = computed(() => [...new Map(targets.value.map(row => [row.account_id, { id: row.account_id, name: row.account_name }])).values()])
const linked = computed(() => targets.value.filter(row => row.account_id === accountId.value && row.qianchuan_account_id != null && row.target_ready === true))
const linkedQianchuanAccounts = computed(() => qianchuanAccounts.value.filter(row => linked.value.some(target => target.qianchuan_account_id === row.id)))
const qcBoundToSelectedAccount = computed(() => linked.value.some(row => row.qianchuan_account_id === qcId.value))
const eligible = computed(() => assets.value.filter(row => row.eligible))
const bulkEligible = computed(() => assets.value.slice(0, 500).filter(row => row.eligible))
const due = computed(() => jobs.value.slice(0, 200).filter(row => row.status === 'queued' && row.scheduledDate <= today() && (!row.nextRetryAt || row.nextRetryAt <= localNow())))
const uploadSummary = computed(() => {
  const succeeded = jobs.value.filter(row => row.status === 'succeeded' && row.remoteMaterialId)
  const unique = new Map<string, Job>()
  for (const job of succeeded) unique.set(`${job.productId}:${job.remoteMaterialId}`, job)
  return {
    tasks: succeeded.length,
    unique: unique.size,
    approved: [...unique.values()].filter(job => /审核通过|已通过/.test(job.reviewStatus ?? '')).length,
    moved: [...unique.values()].filter(job => job.materialEvaluation === '搬运').length,
    unchecked: [...unique.values()].filter(job => !job.evaluationCheckedAt).length
  }
})
const postPublishStages = [
  '抖音回执与账号/额度检查', '查询商品视频', '下载视频文件',
  '素材入库与资格复核', '加入 Step17', '千川上传回读'
]
const postPublishStageIndexes: Record<string, number> = {
  queue: 0, enqueued: 0, trigger: 0, reconcile: 0, retry: 0,
  validate_product_id: 0, binding_preflight: 0, local_material_before_binding: 0,
  authorization_preflight: 0, quota_preflight: 0, feature_disabled: 0,
  video_query: 1, download_started: 2, download_failed: 2, baiying_fill_wait: 2,
  existing_asset_check: 3, existing_asset_enqueue: 3, eligible_read: 3,
  asset_registration_check: 3, feature_disabled_after_download: 3,
  step17_enqueue: 4, step17_enqueue_existing: 4, feature_disabled_before_enqueue: 4,
  upload_wait: 5, remote_unique_complete: 5
}
const postPublishActiveStatuses = new Set(['enqueued', 'running', 'awaiting_upload', 'needs_fill'])
const postPublishAttentionStatuses = new Set([
  'blocked_auth', 'blocked_binding', 'skipped_no_video', 'skipped_quota',
  'failed_query', 'failed_download', 'needs_review', 'candidate_exhausted'
])
const postPublishSummary = computed(() => ({
  total: postPublishRuns.value.length,
  active: postPublishRuns.value.filter(run => postPublishActiveStatuses.has(run.status)).length,
  completed: postPublishRuns.value.filter(run => run.status === 'completed').length,
  attention: postPublishRuns.value.filter(run => postPublishAttentionStatuses.has(run.status)).length,
  assetIds: postPublishRuns.value.reduce((sum, run) => sum + (run.assetIds?.length ?? 0), 0),
  uploadJobs: postPublishRuns.value.reduce((sum, run) => sum + (run.uploadJobIds?.length ?? 0), 0)
}))
function postPublishCurrentIndex(run: PostPublishRun): number {
  const index = postPublishStageIndexes[run.stage]
  if (index == null) return -1
  // 素材已加入 Step17、等待上传时，流程图继续指向上传回读节点。
  return run.status === 'awaiting_upload' && index === 4 ? 5 : index
}
function postPublishStepState(run: PostPublishRun, index: number): 'done' | 'current' | 'blocked' | 'stopped' | 'pending' {
  if (run.status === 'completed') return 'done'
  const current = postPublishCurrentIndex(run)
  if (current < 0) return 'pending'
  if (index < current) return 'done'
  if (index > current) return 'pending'
  if (run.status === 'disabled') return 'stopped'
  if (postPublishAttentionStatuses.has(run.status)) return 'blocked'
  return postPublishActiveStatuses.has(run.status) ? 'current' : 'pending'
}
function postPublishStageLabel(run: PostPublishRun): string {
  const index = postPublishCurrentIndex(run)
  return index < 0 ? '处理阶段待核查' : (postPublishStages[index] ?? '等待处理')
}
function postPublishVideoCountLabel(run: PostPublishRun): string {
  if (run.stage === 'step17_enqueue_existing') return '新入队素材'
  if (['upload_wait', 'remote_unique_complete', 'baiying_fill_wait'].includes(run.stage)) return '千川确认素材'
  if (run.stage === 'video_query') return run.status === 'skipped_no_video' ? '视频候选' : ''
  if ([
    'download_started', 'download_failed', 'eligible_read', 'asset_registration_check',
    'feature_disabled_after_download', 'feature_disabled_before_enqueue', 'step17_enqueue'
  ].includes(run.stage) || (run.stage === 'feature_disabled' && run.videoCount > 0)) return '视频候选'
  return ''
}
function postPublishNeedsAttention(run: PostPublishRun): boolean {
  return postPublishAttentionStatuses.has(run.status)
}
function today(): string { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}` }
function localNow(): string { return new Date().toLocaleString('sv-SE').replace(' ', 'T') }
function rows<T>(data: Record<string, unknown>): T[] { return Array.isArray(data.rows) ? data.rows as T[] : [] }
function checked(data: Record<string, unknown>): Record<string, unknown> { if (data.ok === false) throw new Error(String(data.error ?? '操作失败')); return data }
function runAccountCli(args: string[]): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    let taskId: string | null = null
    let settled = false
    let unsubscribe = (): void => undefined
    const finish = (action: () => void): void => {
      if (settled) return
      settled = true
      window.clearTimeout(timeout)
      unsubscribe()
      action()
    }
    const timeout = window.setTimeout(() => finish(() => reject(new Error('读取千川账户超时（30 秒）'))), 30_000)
    unsubscribe = window.api.engine.onEvent((event) => {
      if (taskId && event.taskId !== taskId) return
      if (event.type === 'result') finish(() => resolve((event.data ?? {}) as Record<string, unknown>))
      else if (event.type === 'error') finish(() => reject(new Error(event.message ?? '读取千川账户失败')))
    })
    void window.api.engine.run({ script: 'account_manager.py', args: ['--db', 'D:\\software\\投广客户端\\data\\ad_client.db', ...args] })
      .then((reply) => {
        if (!reply.taskId) finish(() => reject(new Error(reply.error ?? '启动千川账户查询失败')))
        else taskId = reply.taskId
      })
      .catch((error: unknown) => finish(() => reject(error instanceof Error ? error : new Error(String(error)))))
  })
}
function statusText(job: Job): string { if (job.status === 'queued' && job.nextRetryAt) return '重试等待'; return ({ queued: '待上传', uploading: '上传中', succeeded: '已上传', failed: '未上传', needs_review: job.verificationName ? '核验中' : '等待核验证据', rejected_quality: '未上传' } as Record<string, string>)[job.status] ?? job.status }
function platformStatusText(value: string | undefined, checkedAt: string | undefined): string {
  if (!checkedAt) return '未获取'
  return value && value !== '-' ? value : '平台未显示'
}

async function loadTargets(): Promise<void> {
  targets.value = rows<Target>(checked(await window.api.qianchuan.uploadTargets()))
  if (!accounts.value.some(row => row.id === accountId.value)) accountId.value = accounts.value[0]?.id ?? 0
}
async function loadQianchuanAccounts(): Promise<void> {
  const data = checked(await runAccountCli(['qianchuan-list']))
  qianchuanAccounts.value = Array.isArray(data.qianchuan_accounts) ? data.qianchuan_accounts as QianchuanAccount[] : []
}
async function loadJobs(): Promise<void> {
  const account = accountId.value
  if (!account) return
  const result = rows<Job>(checked(await window.api.qianchuan.uploadJobs(account, true)))
  if (accountId.value === account) jobs.value = result
}
function syncQianchuanSelection(): void {
  if (!linkedQianchuanAccounts.value.some(row => row.id === qcId.value)) {
    qcId.value = linkedQianchuanAccounts.value[0]?.id ?? 0
  }
}
async function loadAccount(): Promise<void> {
  selected.value = new Set()
  syncQianchuanSelection()
  const account = accountId.value
  if (!account) { assets.value = []; jobs.value = []; loading.value = false; return }
  loading.value = true
  try {
    const [a, j, q] = await Promise.all([window.api.qianchuan.eligibleAssets(account, true), window.api.qianchuan.uploadJobs(account, true), window.api.qianchuan.quotaConfig(account)])
    if (accountId.value !== account) return
    assets.value = rows<Asset>(checked(a)); jobs.value = rows<Job>(checked(j)); Object.assign(limits, checked(q).limits ?? {})
  } catch (error) { if (accountId.value === account) message.value = String(error) }
  finally { if (accountId.value === account) loading.value = false }
}
async function refresh(): Promise<void> {
  try {
    const previous = accountId.value
    const config = checked(await window.api.qianchuan.retryConfig())
    retryEnabled.value = config.autoRetryEnabled !== false
    const [postConfig, postRuns] = await Promise.all([
      window.api.qianchuan.postPublishSettings(), window.api.qianchuan.postPublishRuns(true),
      loadTargets(), loadQianchuanAccounts()
    ])
    postPublishEnabled.value = postConfig.enabled !== false
    postPublishRuns.value = rows<PostPublishRun>(checked(postRuns))
    if (!previous && postPublishRuns.value.length && accounts.value.some(row => row.id === postPublishRuns.value[0].accountId)) {
      accountId.value = postPublishRuns.value[0].accountId
    }
    syncQianchuanSelection()
    if (previous === accountId.value) await loadAccount()
  } catch (error) { message.value = String(error) }
}
watch(accountId, () => {
  assets.value = []
  jobs.value = []
  uploadPage.setPage(1)
  assetPage.setPage(1)
  void loadAccount()
})
function toggle(row: Asset): void { if (!row.eligible) return; const next = new Set(selected.value); if (next.has(row.assetId)) next.delete(row.assetId); else next.add(row.assetId); selected.value = next }
function selectAll(): void {
  const ids = bulkEligible.value.map(row => row.assetId)
  selected.value = ids.every(id => selected.value.has(id)) ? new Set() : new Set(ids)
}
async function openBrowser(): Promise<void> {
  const binding = linked.value.find(row => row.qianchuan_account_id === qcId.value)
  if (!binding || !Number.isSafeInteger(binding.principal_account_id) || !binding.qc_id) return
  const result = await window.api.qianchuan.openLogin(accountId.value, {
    advertiserId: binding.qc_id,
    principalAccountId: binding.principal_account_id as number
  })
  const account = qianchuanAccounts.value.find(row => row.id === qcId.value)
  const name = account?.qc_name || account?.qc_id || `档案 #${qcId.value}`
  let pageAccount = ''
  try { pageAccount = new URL(result.url).searchParams.get('aavid') ?? '' } catch { /* 登录跳转页不一定含账户参数 */ }
  message.value = result.ok
    ? `已按百应账号「${accounts.value.find(row => row.id === accountId.value)?.name ?? accountId.value}」打开主体「${binding.principal_account_id}」的专属千川资料目录：${result.profilePath ?? '未返回目录'}。${pageAccount ? `页面当前广告主 ID：${pageAccount}。` : ''}本窗口会搜索并核对广告主 ${binding.qc_id}。`
    : result.error ?? '浏览器未能打开'
}
async function runJobs(ids: number[]): Promise<void> {
  let success = 0; let failed = 0; let deferred = 0; let retryPending = 0; let qualityRejected = 0
  for (let i = 0; i < ids.length; i += 1) {
    progress.value = `上传 ${i + 1}/${ids.length} · 任务 #${ids[i]}`
    const result = await window.api.qianchuan.runUpload(ids[i])
    if (result.status === 'succeeded') success += 1
    else if (result.status === 'deferred') deferred += 1
    else if (result.status === 'queued' || result.status === 'retry_wait') retryPending += 1
    else if (result.status === 'rejected_quality') qualityRejected += 1
    else {
      failed += 1
      message.value = `任务 #${ids[i]}：${String(result.error ?? '上传结果待核查')}`
      if (result.status === 'needs_review' || result.manualActionRequired === true || /登录|验证码|无权限/.test(String(result.error ?? ''))) break
    }
    await loadJobs()
  }
  progress.value = ''; await loadAccount()
  message.value = `本次确认上传 ${success} 条，劣质拦截 ${qualityRejected} 条，顺延 ${deferred} 条，自动重试等待 ${retryPending} 条，失败或待核查 ${failed} 条。`
  notifyGlobal(message.value, failed ? 'error' : qualityRejected || retryPending ? 'warning' : 'success')
}
async function enqueue(): Promise<void> {
  if (!accountId.value || !qcBoundToSelectedAccount.value || !selected.value.size || busy.value) return
  busy.value = true
  try {
    const created: Array<{ id: number; status: string; scheduledDate: string }> = []
    const rejectedRows: Array<{ assetId: number; reason: string }> = []
    const ids = [...selected.value]
    for (let offset = 0; offset < ids.length; offset += 50) {
      const result = checked(await window.api.qianchuan.enqueueUpload({
        accountId: accountId.value, qianchuanAccountId: qcId.value,
        assetIds: ids.slice(offset, offset + 50)
      }))
      if (Array.isArray(result.jobs)) created.push(...result.jobs as typeof created)
      if (Array.isArray(result.rejected)) rejectedRows.push(...result.rejected as typeof rejectedRows)
    }
    const runnable = created.filter(row => row.status === 'queued' && row.scheduledDate <= today())
    message.value = `入队 ${created.length} 条，顺延 ${created.length - runnable.length} 条，未入队 ${rejectedRows.length} 条。${rejectedRows.length ? `首条：素材 #${rejectedRows[0].assetId} ${rejectedRows[0].reason}` : ''}`
    await loadJobs()
    if (runnable.length) await runJobs(runnable.map(row => row.id))
    else await loadAccount()
  } catch (error) { message.value = String(error); notifyGlobal(message.value, 'error') }
  finally { busy.value = false; progress.value = '' }
}
async function runDue(): Promise<void> { if (busy.value || !due.value.length) return; busy.value = true; try { await runJobs(due.value.map(row => row.id)) } finally { busy.value = false; progress.value = '' } }
async function retrySafe(id: number): Promise<void> {
  try { checked(await window.api.qianchuan.retrySafeUpload(id)); await loadJobs(); message.value = `任务 #${id} 已安全重排，按当前额度执行。` }
  catch (error) { message.value = String(error) }
}
async function refreshMaterialStatus(id: number): Promise<void> {
  if (refreshingStatus.value.has(id)) return
  refreshingStatus.value = new Set([...refreshingStatus.value, id])
  try {
    const result = checked(await window.api.qianchuan.refreshMaterialStatus(id))
    await loadJobs()
    message.value = `任务 #${id} 判定已更新：审核状态 ${platformStatusText(String(result.reviewStatus ?? ''), String(result.checkedAt ?? ''))}，素材评估 ${platformStatusText(String(result.materialEvaluation ?? ''), String(result.checkedAt ?? ''))}。`
  } catch (error) { message.value = String(error) }
  finally { const next = new Set(refreshingStatus.value); next.delete(id); refreshingStatus.value = next }
}
function openScreenshot(path: string): void { void window.api.assets.openFolder(path) }
async function resolveReviewAbsent(id: number): Promise<void> {
  const note = window.prompt('请先在对应千川账户按素材名称核实确实不存在，再写明核查依据（至少 6 字）。')
  if (note === null) return
  try { checked(await window.api.qianchuan.reviewUploadAbsent({ id, note })); await loadJobs(); message.value = `任务 #${id} 已按人工核查结论重新排队。` }
  catch (error) { message.value = String(error) }
}
async function resolveReviewPresent(id: number): Promise<void> {
  const remoteMaterialId = window.prompt('请先在对应千川账户确认素材已存在，再输入页面上的千川素材 ID。')
  if (remoteMaterialId === null) return
  try { checked(await window.api.qianchuan.reviewUploadPresent({ id, remoteMaterialId })); await loadJobs(); message.value = `任务 #${id} 已补录远端素材 ID。` }
  catch (error) { message.value = String(error) }
}
async function saveLimits(): Promise<void> {
  if (!accountId.value) return
  try { const result = checked(await window.api.qianchuan.setQuotaConfig({ accountId: accountId.value, ...limits })); Object.assign(limits, result.limits ?? {}); message.value = '额度与执行间隔已保存。' }
  catch (error) { message.value = String(error) }
}
async function saveRetry(): Promise<void> {
  try { checked(await window.api.qianchuan.setRetryConfig(retryEnabled.value)); message.value = retryEnabled.value ? '提交前失败自动重试已开启。' : '提交前失败自动重试已关闭；额度顺延和离线续行仍会执行。' }
  catch (error) { retryEnabled.value = !retryEnabled.value; message.value = String(error) }
}
async function loadPostPublishRuns(): Promise<void> {
  postPublishRuns.value = rows<PostPublishRun>(checked(await window.api.qianchuan.postPublishRuns(true)))
}
async function savePostPublishSetting(): Promise<void> {
  const requested = postPublishEnabled.value
  try {
    checked(await window.api.qianchuan.setPostPublishEnabled(requested))
    message.value = requested
      ? '发布成功后自动获取视频已开启；按该账号下载额度取片，并受 Step17 当日额度限制。'
      : '发布后自动获取视频已关闭；当前正在执行的下载不会撤销，之后不再入队。'
    await loadPostPublishRuns()
  } catch (error) {
    postPublishEnabled.value = !requested
    message.value = String(error)
  }
}
function postPublishStatus(status: string): string {
  return ({ running: '处理中', disabled: '已关闭', blocked_auth: '等待千川授权', blocked_binding: '等待账号绑定',
    skipped_no_video: '无可下载视频', skipped_quota: '额度已用完', failed_query: '查询失败',
    failed_download: '下载失败', needs_review: '需要核查', enqueued: '等待抖音回执',
    awaiting_upload: '等待上传与核对', needs_fill: '自动补位中', candidate_exhausted: '候选已耗尽',
    completed: '不同素材已达标' } as Record<string, string>)[status] ?? status
}
function cartStatus(status: string): string {
  return ({ queued: '待下载', running: '下载中', completed: '下载达标', partial: '下载待补齐',
    failed: '下载失败待重试', exhausted: '候选已耗尽' } as Record<string, string>)[status] ?? status
}
async function retryPostPublish(run: PostPublishRun): Promise<void> {
  try {
    checked(await window.api.qianchuan.retryPostPublishRun(run.publishQueueId))
    message.value = `已重新启动发布队列 #${run.publishQueueId} 的千川素材编排。`
    await loadPostPublishRuns()
  } catch (error) { message.value = String(error) }
}
let refreshTimer: ReturnType<typeof setInterval> | null = null
useAppRefresh(() => refresh())
onMounted(() => {
  void refresh()
  refreshTimer = setInterval(() => {
    if (!busy.value) {
      void loadPostPublishRuns().catch(() => undefined)
      if (accountId.value) void loadJobs().catch(() => undefined)
    }
  }, 10_000)
})
onBeforeUnmount(() => { if (refreshTimer) clearInterval(refreshTimer) })
</script>

<template>
  <section class="qc-page">
    <div class="toolbar">
      <label>抖音账号 <select v-model.number="accountId"><option :value="0">选择账号</option><option v-for="account in accounts" :key="account.id" :value="account.id">{{ account.name }}</option></select></label>
      <label>千川账户 <select v-model.number="qcId" :disabled="!linkedQianchuanAccounts.length"><option :value="0">选择已绑定账户</option><option v-for="qc in linkedQianchuanAccounts" :key="qc.id" :value="qc.id">{{ qc.qc_name || `千川档案 #${qc.id}` }}{{ qc.qc_id ? `（ID ${qc.qc_id}）` : '' }}</option></select></label>
      <button class="btn primary" :disabled="!qcId || !qcBoundToSelectedAccount" @click="openBrowser">打开专属浏览器</button>
      <button class="btn" @click="refresh">刷新</button>
      <div class="heading-actions">
        <button class="btn" @click="emit('navigate', '商品列表')">查看商品素材</button>
        <button class="btn" @click="emit('open-qianchuan-accounts')">账号与登录</button>
        <button class="btn" @click="emit('navigate', '素材与工具')">素材库</button>
      </div>
    </div>
    <div v-if="!qianchuanAccounts.length" class="setup-callout"><div><strong>还没有千川账户档案</strong><p>先新增一个千川账户档案，再从这里打开独立登录页。登录后可绑定到抖音账号用于素材上传。</p></div><button class="btn primary" @click="emit('open-qianchuan-accounts')">新增千川账户并登录</button></div>
    <p v-else-if="accountId && !linked.length" class="hint">此账号尚未绑定千川账户，请先在账号管理完成关联。</p>
    <p v-else-if="qcId && !qcBoundToSelectedAccount" class="hint">当前千川账户尚未绑定到所选抖音账号；登录不受影响，上传前请在「账号管理 → 千川账户」完成绑定。</p>
    <p v-if="message && !props.settingsDialogOpen" class="hint">{{ message }}</p><p v-if="progress" class="progress" role="status">{{ progress }}</p>
    <div class="qc-material-scroll" role="region" aria-label="素材与上传列表" tabindex="0">
      <section v-if="!props.settingsDialogOpen" class="post-material-panel" aria-label="发布后获取素材进度">
        <header class="post-material-head">
          <div><h2>发布后获取素材进度</h2><small>最近 {{ postPublishSummary.total }} 条任务 · 每 10 秒更新</small></div>
          <div class="post-material-metrics">
            <span>处理中 {{ postPublishSummary.active }}</span><span>已完成 {{ postPublishSummary.completed }}</span>
            <span>待关注 {{ postPublishSummary.attention }}</span><span>关联素材 {{ postPublishSummary.assetIds }}</span>
            <span>上传任务 {{ postPublishSummary.uploadJobs }}</span>
          </div>
        </header>
        <div v-if="!postPublishRuns.length" class="empty">暂无发布后素材任务。</div>
        <div v-else ref="runList" class="post-material-list">
          <details v-for="run in visibleRuns" :key="run.publishQueueId" class="post-material-run product-list-lazy-row">
            <summary class="post-material-run-head">
              <span class="post-material-chevron" aria-hidden="true">›</span>
              <span class="post-material-product">
                <strong :title="run.productName || run.productId">{{ run.productName || `商品 ${run.productId}` }}</strong>
                <small>商品 {{ run.productId }} · 账号 {{ run.accountId }} · 队列 #{{ run.publishQueueId }}</small>
              </span>
              <span class="post-material-current">
                {{ postPublishStageLabel(run) }}
                <small v-if="run.reason || run.cartDownload?.error" class="post-material-short-reason"
                  :class="{ reason: postPublishNeedsAttention(run) }">{{ run.reason || run.cartDownload?.error }}</small>
              </span>
              <span class="post-material-count">素材 {{ run.assetIds?.length ?? 0 }} · 上传 {{ run.uploadJobIds?.length ?? 0 }}</span>
              <span class="status" :class="run.status">{{ postPublishStatus(run.status) }}</span>
            </summary>
            <div class="post-material-detail">
              <ProductSummary :product-id="run.productId" :title="run.productName"
                :account-name="accounts.find(account => account.id === run.accountId)?.name || `账号 ${run.accountId}`">
                <small>发布任务 #{{ run.publishQueueId }}</small>
              </ProductSummary>
              <ol class="post-material-steps" aria-label="素材获取阶段">
                <li v-for="(stage, index) in postPublishStages" :key="stage" :class="`step-${postPublishStepState(run, index)}`" :aria-current="postPublishStepState(run, index) === 'current' ? 'step' : undefined">
                  <span class="post-material-step-index">{{ index + 1 }}</span><span>{{ stage }}</span>
                </li>
              </ol>
              <div class="post-material-meta">
                <span>第 {{ run.attemptCount }} 次</span>
                <span v-if="postPublishVideoCountLabel(run)">{{ postPublishVideoCountLabel(run) }} {{ run.videoCount }} 条</span>
                <span v-if="run.cartDownload">百应补采：{{ cartStatus(run.cartDownload.status) }} · 不同内容 {{ run.cartDownload.uniqueCount }}/{{ run.cartDownload.targetCount }}</span>
                <span>更新于 {{ (run.updatedAt || '').replace('T', ' ') || '—' }}</span>
              </div>
              <p v-if="run.reason" class="post-material-reason" :class="{ reason: postPublishNeedsAttention(run) }">{{ run.reason }}</p>
              <p v-if="run.cartDownload?.error" class="post-material-reason reason">百应补采：{{ run.cartDownload.error }}</p>
            </div>
          </details>
        </div>
        <ProductListPageSize label="发布后获取素材" v-bind="runPager" @update:size="runPage.setSize" @update:page="runPage.setPage" />
      </section>
      <QianchuanViolationsView v-if="linked.some(row => row.qianchuan_account_id === qcId)" :account-id="accountId" :qianchuan-account-id="qcId" :principal-account-id="linked.find(row => row.qianchuan_account_id === qcId)?.principal_account_id ?? 0" :advertiser-id="linked.find(row => row.qianchuan_account_id === qcId)?.qc_id ?? ''" />
      <div class="columns">
        <section class="panel" data-workspace-section="qc-upload-records"><header class="panel-head"><div><h2>上传记录</h2><small>{{ jobs.length }} 条任务 · 上传成功 {{ uploadSummary.tasks }} · 审核通过 {{ uploadSummary.approved }} · 搬运 {{ uploadSummary.moved }} · 待查审核判定 {{ uploadSummary.unchecked }}</small></div><button class="btn" :disabled="busy || !due.length" @click="runDue">执行待上传任务</button></header>
          <div v-if="!jobs.length" class="empty">暂无上传记录。商品发布并准备好素材后，这里会显示进度。</div><div v-else ref="uploadList" class="list"><article v-for="job in visibleUploads" :key="job.id" class="job product-list-lazy-row"><div class="job-title"><strong :title="job.materialName">{{ job.materialName }}</strong><span :class="['status', job.status]">{{ statusText(job) }}</span></div><small>任务 #{{ job.id }} · 商品 {{ job.productId }} · 排程 {{ job.scheduledDate }}</small><small v-if="job.nextRetryAt">自动重试 {{ job.autoRetryCount ?? 0 }}/3 · 预计 {{ job.nextRetryAt.replace('T', ' ') }}</small><small v-else-if="job.autoRetryCount">已自动重试 {{ job.autoRetryCount }}/3 次</small><small v-if="job.remoteMaterialId">千川素材 ID：{{ job.remoteMaterialId }}</small><small v-if="job.status === 'needs_review' && job.verificationCheckedAt">最近核验 {{ job.verificationCheckedAt.replace('T', ' ') }}</small><small v-if="job.status === 'succeeded'">审核状态：{{ platformStatusText(job.reviewStatus, job.evaluationCheckedAt) }} · 素材评估：<span :class="{ reason: job.materialEvaluation === '搬运' }">{{ platformStatusText(job.materialEvaluation, job.evaluationCheckedAt) }}</span><span v-if="job.evaluationCheckedAt"> · 核对于 {{ job.evaluationCheckedAt.replace('T', ' ') }}</span></small><button v-if="job.status === 'succeeded'" class="btn" :disabled="busy || refreshingStatus.has(job.id)" @click="refreshMaterialStatus(job.id)">{{ refreshingStatus.has(job.id) ? '查询中…' : '刷新平台判定' }}</button><small v-if="job.reason" class="reason">{{ job.reason }}</small><button v-if="job.screenshotPath" class="btn" @click="openScreenshot(job.screenshotPath)">查看失败截图</button><button v-if="job.status === 'failed'" class="btn" :disabled="busy" @click="retrySafe(job.id)">确认未上传后重排</button><template v-if="job.status === 'needs_review'"><button class="btn" :disabled="busy" @click="resolveReviewPresent(job.id)">已在千川，补录 ID</button><button class="btn" :disabled="busy" @click="resolveReviewAbsent(job.id)">核实未上传后重排</button></template></article></div>
          <ProductListPageSize label="千川素材上传记录" v-bind="uploadPager" @update:size="uploadPage.setSize" @update:page="uploadPage.setPage" />
        </section>
      </div>
      <details class="settings" data-workspace-section="qc-manual-assets"><summary>手动添加素材（可用 {{ eligible.length }} 条）</summary>
      <div class="columns manual-columns">
        <section class="panel"><header class="panel-head"><div><h2>可选素材</h2><small>可入队 {{ eligible.length }} / {{ assets.length }}</small></div><button class="btn" :disabled="!bulkEligible.length" @click="selectAll">{{ assets.length > 500 ? '全选前 500 条中的可用素材' : '全选可用' }}</button></header>
          <p class="explainer">仅显示已归属此账号的网页下载素材；发布未完成会显示原因。</p>
          <div v-if="loading" class="empty">读取中…</div><div v-else-if="!assets.length" class="empty">暂无符合来源和账号归属的素材，请先在素材库核对。</div>
          <div v-else ref="assetList" class="list"><label v-for="asset in visibleAssets" :key="asset.assetId" class="asset product-list-lazy-row" :class="{ unavailable: !asset.eligible }"><input type="checkbox" :disabled="!asset.eligible" :checked="selected.has(asset.assetId)" @change="toggle(asset)" /><span><strong :title="asset.fileName">{{ asset.fileName }}</strong><small>商品 {{ asset.productId }} · 素材 #{{ asset.assetId }}</small><small v-if="asset.qualityVerdict === 'poor_quality'" class="reason">本地质检：劣质，确认移动水印</small><small v-else-if="asset.qualityVerdict === 'suspected'">本地质检：疑似移动文字，按配置继续</small><small v-if="!asset.eligible" class="reason">{{ asset.reason }}</small></span></label></div>
          <ProductListPageSize label="千川可选素材" v-bind="assetPager" @update:size="assetPage.setSize" @update:page="assetPage.setPage" />
          <footer class="panel-actions"><span>已选 {{ selected.size }} 条</span><button class="btn primary" :disabled="busy || !selected.size || !qcBoundToSelectedAccount" @click="enqueue">{{ busy ? '处理中…' : '入队并上传今日额度' }}</button></footer>
        </section>
      </div>
      </details>
    </div>
  </section>
  <Teleport to="#qianchuan-settings-content">
    <div v-if="props.settingsDialogOpen && props.settingsTab === 'upload'" class="qc-settings-tab">
      <p v-if="message" class="hint" role="status">{{ message }}</p>
      <section class="settings" data-workspace-section="qc-upload-settings">
        <h2>自动上传与重试设置</h2>
        <p class="scope-note">当前额度按本机数据库登记；多台电脑共用额度时须接入共享原子登记服务。</p>
        <label class="scope-note"><input v-model="retryEnabled" type="checkbox" @change="saveRetry" /> 提交前失败自动重试（最多 3 次：5 / 15 / 60 分钟）</label>
      </section>
      <section class="settings post-publish-settings">
        <h2>发布后自动获取素材</h2>
        <label class="scope-note"><input v-model="postPublishEnabled" type="checkbox" @change="savePostPublishSetting" /> 自动获取并下载商品视频（默认开启；按账号下载额度，受 Step17 当日剩余额度限制）</label>
        <p class="scope-note">仅在抖音发布状态确认成功后触发。下载素材以发布队列商品 ID 和账号 ID 登记为 web_download；千川上传仍由 Step17 原队列、登录态与额度规则执行。</p>
        <div v-if="!postPublishRuns.length" class="empty">暂无发布后素材记录。</div>
        <div v-else ref="settingsRunList" class="post-publish-list product-list-scroll"><article v-for="run in visibleSettingsRuns" :key="run.publishQueueId" class="post-publish-row product-list-lazy-row">
          <div>
            <ProductSummary :product-id="run.productId" :title="run.productName"
              :account-name="accounts.find(account => account.id === run.accountId)?.name || `账号 ${run.accountId}`">
              <small>发布任务 #{{ run.publishQueueId }} · 第 {{ run.attemptCount }} 次</small>
              <small v-if="run.cartDownload">百应同款下载：{{ cartStatus(run.cartDownload.status) }} · 不同内容 {{ run.cartDownload.uniqueCount }}/{{ run.cartDownload.targetCount }}<span v-if="run.cartDownload.nextRetryAt"> · 下次重试 {{ run.cartDownload.nextRetryAt.replace('T', ' ') }}</span></small>
              <small v-if="run.cartDownload?.error" class="reason">{{ run.cartDownload.error }}</small>
              <small :class="{ reason: ['blocked_auth','blocked_binding','failed_query','failed_download','needs_review','candidate_exhausted'].includes(run.status) }">{{ run.reason || postPublishStatus(run.status) }}</small>
            </ProductSummary>
          </div>
          <span class="status" :class="run.status">{{ postPublishStatus(run.status) }}</span>
          <button v-if="run.canRetry" class="btn" :disabled="busy" @click="retryPostPublish(run)">重试</button>
        </article></div>
        <ProductListPageSize label="发布后素材记录" v-bind="settingsRunPager" @update:size="settingsRunPage.setSize" @update:page="settingsRunPage.setPage" />
      </section>
    </div>
    <div v-else-if="props.settingsDialogOpen && props.settingsTab === 'limits'" class="qc-settings-tab">
      <div class="qc-settings-account"><label>抖音账号（额度配置按账号保存）<select v-model.number="accountId"><option v-for="account in accounts" :key="account.id" :value="account.id">{{ account.name }}（{{ account.id }}）</option></select></label></div>
      <p v-if="message" class="hint" role="status">{{ message }}</p>
      <section class="settings" data-workspace-section="qc-upload-limits">
        <h2>上传额度与执行间隔</h2>
        <div class="settings-grid"><label>每品条数<input v-model.number="limits.perProductVideos" type="number" min="1" /></label><label>账号每日品数<input v-model.number="limits.perAccountProducts" type="number" min="1" /></label><label>账号每日条数<input v-model.number="limits.perAccountVideos" type="number" min="1" /></label><label>五账号组每日品数<input v-model.number="limits.perGroupProducts" type="number" min="1" /></label><label>五账号组每日条数<input v-model.number="limits.perGroupVideos" type="number" min="1" /></label><label>最大并发<input v-model.number="limits.maxConcurrentUploads" type="number" min="1" /></label><label>最小间隔（毫秒）<input v-model.number="limits.minStepDelayMs" type="number" min="1" /></label><label>最大间隔（毫秒）<input v-model.number="limits.maxStepDelayMs" type="number" min="1" /></label></div>
        <button class="btn primary" :disabled="!accountId || busy" @click="saveLimits">保存该账号配置</button>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.qc-page{display:flex;flex-direction:column;gap:12px;width:100%;min-width:0;min-height:0;overflow:auto;padding:2px 2px 14px;color:var(--text)}.heading,.toolbar,.panel-head,.panel-actions,.job-title{display:flex;align-items:center;justify-content:space-between;gap:12px}.heading-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.heading h1{margin:0;font-size:21px}.heading p,.explainer,.scope-note{margin:4px 0 0;color:var(--text-muted);font-size:12px;line-height:1.5}.toolbar{justify-content:flex-start;flex-wrap:wrap;padding:13px;border:1px solid var(--border);border-radius:7px;background:#fff}.toolbar label,.settings-grid label{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--text-muted)}select,input[type=number]{min-height:30px;border:1px solid var(--border);border-radius:5px;padding:4px 7px;background:#fff;color:var(--text)}.toolbar select{min-width:170px}.btn{min-height:30px;border:1px solid var(--border);border-radius:5px;padding:4px 10px;background:#fff;color:var(--text);cursor:pointer;font-size:12px}.btn.primary{background:var(--brand);border-color:var(--brand);color:#fff}.btn:disabled{opacity:.48;cursor:not-allowed}.hint,.progress{margin:0;padding:9px 11px;border-radius:5px;background:#fff7e9;color:#835c19;font-size:12px}.progress{background:var(--brand-soft);color:#285bad}.setup-callout{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:13px 15px;border:1px solid #c9dcff;border-radius:7px;background:linear-gradient(100deg,#f3f7ff,#fff);box-shadow:var(--shadow-card)}.setup-callout strong{font-size:13px;color:#244a88}.setup-callout p{margin:4px 0 0;color:var(--text-muted);font-size:12px;line-height:1.5}.scope-note{margin:0}.columns{display:grid;grid-template-columns:1fr 1fr;gap:12px;min-height:390px}.panel{display:flex;flex-direction:column;min-width:0;border:1px solid var(--border);border-radius:7px;background:#fff}.panel-head{padding:12px;border-bottom:1px solid var(--border)}.panel-head h2{margin:0;font-size:15px}.panel-head small{color:#8290a2}.explainer{padding:0 12px}.list{flex:1;min-height:0;max-height:380px;overflow:auto;padding:5px 12px}.asset,.job{display:flex;align-items:flex-start;gap:9px;border-bottom:1px solid #eef1f5;padding:10px 0;font-size:12px}.asset.unavailable{opacity:.7}.asset span{display:flex;flex-direction:column;min-width:0;gap:4px}.asset strong,.job-title strong{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}.asset small,.job small{display:block;color:var(--text-muted)}.reason{color:#b54743!important}.job{display:block}.job-title{margin-bottom:5px}.job small{margin-top:3px}.status{flex-shrink:0;padding:2px 6px;border-radius:9px;background:#edf1f7;color:#5c6a7c}.status.succeeded{background:#e6f7ed;color:#16834d}.status.failed,.status.needs_review{background:#fff0ed;color:#b3483d}.panel-actions{padding:12px;border-top:1px solid var(--border);font-size:12px}.empty{padding:35px 14px;text-align:center;color:#8a95a5;font-size:12px}.settings{border:1px solid var(--border);border-radius:7px;background:#fff;padding:12px}.settings summary{cursor:pointer;font-size:13px;font-weight:600}.settings-grid{display:flex;flex-wrap:wrap;gap:12px;margin:14px 0}.settings-grid label{flex-direction:column;align-items:flex-start}.settings-grid input{width:128px}@media(max-width:950px){.columns{grid-template-columns:1fr}}
@media (max-width: 1350px) {
  .columns { grid-template-columns: 1fr; min-height: 0; }
  .list { max-height: 270px; }
  .panel-actions { flex-wrap: wrap; }
  .heading { flex-wrap: wrap; }
}
.qc-page .panel, .qc-page .toolbar, .qc-page .settings { box-shadow: var(--shadow-card); }
.qc-settings-tab { display:flex; flex:1 1 auto; flex-direction:column; gap:12px; min-width:0; }
.qc-settings-account { display:flex; flex:0 0 auto; align-items:flex-end; gap:12px; flex-wrap:wrap; padding:11px 12px; border:1px solid var(--border); border-radius:var(--radius-control); background:var(--bg-app); }
.qc-settings-account label { display:flex; flex-direction:column; gap:5px; color:var(--text-muted); font-size:12px; font-weight:600; }
.qc-settings-account select { min-width:220px; min-height:32px; border:1px solid var(--border); border-radius:var(--radius-control); padding:4px 8px; background:#fff; color:var(--text); font:inherit; }
.qc-settings-tab > .settings { padding:14px; }
.qc-settings-tab > .settings h2 { margin:0 0 9px; font-size:15px; }
.qc-page > .columns { grid-template-columns: minmax(0, 1fr); min-height: 0; }
.manual-columns { display: block; min-height: 0; margin-top: 12px; }
.manual-columns .panel { min-height: 300px; }
.post-publish-settings .scope-note{display:flex;align-items:flex-start;gap:7px;margin-top:10px}.post-publish-list{display:flex;flex-direction:column;max-height:240px;overflow:auto;margin-top:8px}.post-publish-row{display:grid;grid-template-columns:minmax(0,1fr) auto auto;align-items:center;gap:10px;padding:9px 0;border-top:1px solid #eef1f5;font-size:12px}.post-publish-row>div{display:flex;flex-direction:column;gap:3px;min-width:0}.post-publish-row strong,.post-publish-row small{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.post-publish-row small{color:var(--text-muted)}.status.blocked_auth,.status.blocked_binding,.status.failed_query,.status.failed_download,.status.needs_review{background:#fff0ed;color:#b3483d}.status.enqueued{background:#e6f7ed;color:#16834d}
.post-material-panel{display:flex;flex-direction:column;gap:10px;min-width:0;padding:12px;border:1px solid var(--border);border-radius:7px;background:#fff;box-shadow:var(--shadow-card)}.post-material-head{display:flex;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;gap:10px}.post-material-head h2{margin:0;font-size:15px}.post-material-head small,.post-material-run-head small{display:block;margin-top:3px;color:var(--text-muted);font-size:11px}.post-material-metrics{display:flex;flex-wrap:wrap;gap:6px}.post-material-metrics span{padding:4px 8px;border:1px solid var(--border);border-radius:14px;background:var(--bg-app);color:var(--text-muted);font-size:11px}.post-material-list{display:flex;flex-direction:column;gap:8px;max-height:420px;overflow:auto;padding-right:3px}.post-material-run{min-width:0;padding:10px;border:1px solid var(--border);border-radius:7px;background:#fff}.post-material-run-head{display:flex;align-items:flex-start;justify-content:space-between;gap:8px}.post-material-run-head>div{min-width:0}.post-material-run-head strong{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:13px}.post-material-steps{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:5px;margin:9px 0 7px;padding:0;list-style:none}.post-material-steps li{display:flex;align-items:center;gap:5px;min-width:0;min-height:34px;padding:5px 7px;border:1px solid var(--border);border-radius:6px;background:var(--bg-app);color:var(--text-muted);font-size:10px;line-height:1.25}.post-material-step-index{display:inline-flex;flex:0 0 19px;align-items:center;justify-content:center;width:19px;height:19px;border-radius:50%;background:#e8edf5;color:var(--text-muted);font-size:10px;font-weight:700}.post-material-steps .step-done{border-color:#bfe3ce;background:#f1fbf5;color:#197044}.post-material-steps .step-done .post-material-step-index{background:#d7f0e1;color:#197044}.post-material-steps .step-current{border-color:var(--brand);background:var(--brand-soft);color:var(--brand);font-weight:600}.post-material-steps .step-current .post-material-step-index{background:var(--brand);color:#fff}.post-material-steps .step-blocked{border-color:#efc2bd;background:#fff4f2;color:#a23d35;font-weight:600}.post-material-steps .step-blocked .post-material-step-index{background:#f8ddda;color:#a23d35}.post-material-steps .step-stopped{border-color:#ead8af;background:#fff9ed;color:#8a6725}.post-material-meta{display:flex;flex-wrap:wrap;gap:5px 14px;color:var(--text-muted);font-size:11px}.post-material-meta strong{color:var(--text)}.post-material-reason{margin:6px 0 0;color:var(--text-muted);font-size:11px;line-height:1.45;overflow-wrap:anywhere}
.status.completed{background:#e6f7ed;color:#16834d}.status.running,.status.awaiting_upload,.status.needs_fill{background:var(--brand-soft);color:var(--brand)}.status.disabled,.status.skipped_quota,.status.skipped_no_video,.status.candidate_exhausted{background:#fff9ed;color:#8a6725}
@media(max-width:1050px){.post-material-steps{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:580px){.post-material-steps{grid-template-columns:repeat(2,minmax(0,1fr))}}
.qc-page .asset:hover, .qc-page .job:hover { background: #f7faff; }
.qc-page .btn:hover:not(:disabled) { border-color: var(--brand); color: var(--brand); background: var(--brand-soft); }
.qc-page .btn.primary:hover:not(:disabled) { background: var(--brand); color: #fff; }
.qc-page { gap:7px; padding:3px 4px 7px; overflow:hidden; }
.qc-page > :not(.qc-material-scroll) { flex:0 0 auto; }
.toolbar .heading-actions { margin-inline-start:auto; gap:5px; }
.toolbar, .panel, .settings { border-radius:var(--radius); }
.toolbar { gap:6px 9px; padding:5px 8px; }
.panel-head, .setup-callout { padding:6px 9px; }
.setup-callout { border-color:var(--border); border-radius:var(--radius); background:var(--bg-panel); }
.setup-callout strong { color:var(--text); }
.hint, .progress { padding:5px 8px; }
.btn, select, input[type=number] { min-height:28px; border-radius:var(--radius-control); }
.asset, .job { padding:6px 0; }
.asset strong, .job-title strong { display:-webkit-box; white-space:normal; -webkit-box-orient:vertical; -webkit-line-clamp:2; line-height:1.4; }
.qc-material-scroll {
  display:flex; flex:1 1 auto; flex-direction:column; gap:7px; min-height:0; min-width:0;
  overflow:auto; overscroll-behavior:contain; scrollbar-gutter:stable;
}
.qc-material-scroll > * { flex-shrink:0; }
.post-material-panel { gap:0; padding:0; overflow:hidden; }
.post-material-head { gap:5px 8px; padding:6px 9px; }
.post-material-head small { margin-top:1px; }
.post-material-metrics { gap:4px; }
.post-material-metrics span { padding:2px 6px; }
.post-material-list { gap:0; max-height:none; overflow:visible; padding:0; }
.post-material-run { padding:0; border:0; border-top:1px solid var(--border); border-radius:0; }
.post-material-run-head {
  display:grid; grid-template-columns:auto minmax(0,2fr) minmax(0,1.4fr) auto auto;
  align-items:center; gap:3px 9px; padding:5px 9px; cursor:pointer; list-style:none;
}
.post-material-run-head::-webkit-details-marker { display:none; }
.post-material-run-head:hover, .post-material-run[open] > .post-material-run-head { background:var(--brand-soft); }
.post-material-chevron { color:var(--text-muted); font-size:16px; line-height:1; }
.post-material-run[open] .post-material-chevron { transform:rotate(90deg); }
.post-material-product { min-width:0; }
.post-material-run-head small { margin-top:1px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.post-material-current { min-width:0; font-size:12px; }
.post-material-count { color:var(--text-muted); font-size:11px; white-space:nowrap; }
.post-material-run-head > .status { justify-self:end; white-space:nowrap; }
.post-material-detail { padding:0 11px 7px; }
.post-material-detail .post-material-steps { margin:5px 0; }
.post-material-detail .post-material-steps li { min-height:27px; padding:3px 5px; }
@media (max-width:820px) {
  .post-material-run-head { grid-template-columns:auto minmax(0,1fr) auto; }
  .post-material-run-head > .status { grid-column:3; grid-row:1; }
  .post-material-current { grid-column:2; grid-row:2; }
  .post-material-count { grid-column:3; grid-row:2; justify-self:end; }
  .heading-actions, .toolbar { gap:5px; }
  .toolbar select { min-width:0; max-width:210px; }
}
</style>
