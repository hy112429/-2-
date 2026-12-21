<script setup lang="ts">
import ProductListPageSize, { useProductListPage } from './ProductListPageSize.vue'
import ProductSummary from './ProductSummary.vue'
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { notifyGlobal } from '../utils/notifications'
import { useAppRefresh } from '../utils/app_refresh'

/**
 * 本地素材库（「素材与工具」导航）
 *
 * 数据链路：engine:run 拉起 engine/asset_library.py（scan/list/delete/tags/...），
 * 缩略图经主进程 assets:getThumb 转 base64 dataURL 显示。
 */

const props = defineProps<{ showDownloads: boolean }>()

// ---------------------------------------------------------------- 类型

interface AssetRow {
  id: number
  file_path: string
  file_name: string
  file_size: number
  product_id: string | null
  video_id: string | null
  account: string | null
  account_id: number | null
  source_type: 'web_download' | 'detail_generated' | 'unknown'
  category: string
  status: string
  thumb_path: string | null
  tags: string[]
}

interface AccountAssetCount {
  account_key: string
  count: number
}

interface AccountOption { account_id: number; account_name: string }

const DB_PATH = 'D:\\software\\投广客户端\\data\\ad_client.db'
const ROOT = 'D:\\software\\投广客户端\\downloads'
const ASSET_PAGE_SIZE = 60

// ---------------------------------------------------------------- 状态

const assets = ref<AssetRow[]>([])
const accountNames = ref<string[]>([])
const accountCounts = ref<AccountAssetCount[]>([])
const accountOptions = ref<AccountOption[]>([])
const chosenAccountId = ref(0)
const tags = ref<string[]>([])
const categories = ref<string[]>([])
const filter = reactive({ account: '', productId: '', tag: '', date: '', status: 'ready' })
const selected = ref<Set<number>>(new Set())
const viewMode = ref<'all' | 'account'>('all')

const gridWrap = ref<HTMLElement | null>(null)
const scanning = ref(false)
const notice = ref('')
const assetPane = computed(() => props.showDownloads ? 'downloads' : 'library')
const downloads = ref<MaterialDownloadProgress[]>([])
const downloadError = ref('')
const downloadsLoading = ref(true)
const selectedDownloadIds = ref(new Set<string>())
const retryingDownloads = ref(false)
const retrySummary = ref('')
const retryIssues = ref<CartDownloadRetryResult[]>([])
const activeDownloadStatuses = new Set(['queued', 'preparing', 'downloading', 'verifying'])
const currentFileStatuses = new Set(['downloading', 'verifying', 'retrying'])
const downloadStatusLabels: Record<MaterialDownloadProgress['status'], string> = {
  queued: '等待下载', preparing: '准备素材', downloading: '下载中', verifying: '核验中', retrying: '等待重试',
  completed: '已完成', partial: '部分完成', failed: '失败', skipped: '已跳过', exhausted: '候选已耗尽'
}
const waitingToRetry = (row: MaterialDownloadProgress): boolean => row.status === 'retrying' || Boolean(row.retryAt)
const downloadSummary = computed(() => ({
  active: downloads.value.filter(row => activeDownloadStatuses.has(row.status)).length,
  completed: downloads.value.filter(row => row.status === 'completed').length,
  retry: downloads.value.filter(waitingToRetry).length
}))
const downloadRows = computed(() => {
  const active = (row: MaterialDownloadProgress): boolean => activeDownloadStatuses.has(row.status) || waitingToRetry(row)
  return [...downloads.value].sort((a, b) => Number(active(b)) - Number(active(a)) ||
    (active(a) && active(b) ? a.id.localeCompare(b.id) : b.updatedAt - a.updatedAt))
    .map((row) => {
      const screening = row.screening ?? []
      const duplicateCount = screening.filter(entry => entry.kind === 'duplicate').length
      return { ...row, screening, duplicateCount, watermarkCount: screening.length - duplicateCount }
    })
})
const canRetryDownload = (row: MaterialDownloadProgress): boolean =>
  row.source === 'cart' && (row.status === 'failed' || row.status === 'partial')
const retryableDownloads = computed(() => downloadRows.value.filter(canRetryDownload))
const selectedDownloads = computed(() => retryableDownloads.value.filter(row => selectedDownloadIds.value.has(row.id)))
const allRetryableDownloadsSelected = computed(() => retryableDownloads.value.length > 0 &&
  selectedDownloads.value.length === retryableDownloads.value.length)
watch(retryableDownloads, (rows) => {
  const ids = new Set(rows.map(row => row.id))
  for (const id of selectedDownloadIds.value) {
    if (!ids.has(id)) selectedDownloadIds.value.delete(id)
  }
})

function selectRetryableDownloads(checked: boolean): void {
  selectedDownloadIds.value = new Set(checked ? retryableDownloads.value.map(row => row.id) : [])
}

async function retryDownloads(rows: MaterialDownloadProgress[]): Promise<void> {
  if (retryingDownloads.value || !rows.length) return
  retryingDownloads.value = true
  retrySummary.value = ''
  retryIssues.value = []
  try {
    const reply = await window.api.assets.retryCartDownloads(rows.map(({ accountId, productId }) => ({ accountId, productId })))
    if (!reply.ok) {
      retrySummary.value = reply.error || '无法重试下载任务。'
      return
    }
    const queued = reply.items.filter(item => item.status === 'queued')
    const waiting = reply.items.filter(item => item.status === 'waiting').length
    retryIssues.value = reply.items.filter(item => item.status !== 'queued')
    const skipped = retryIssues.value.length - waiting
    retrySummary.value = `已排队 ${queued.length} 个商品，等待 ${waiting} 个，跳过 ${skipped} 个。`
    for (const { accountId, productId } of queued) selectedDownloadIds.value.delete(`cart:${accountId}:${productId}`)
  } catch {
    retrySummary.value = '无法提交下载重试，请刷新进度后再试。'
  } finally {
    retryingDownloads.value = false
  }
}
const thumbMap = reactive<Record<number, string>>({})
const UNASSIGNED_ACCOUNT = '__unassigned__'
const assetPager = useProductListPage(assets, ASSET_PAGE_SIZE)
const { items: pageAssets, bind: assetPage } = assetPager
const downloadPager = useProductListPage(downloadRows)
const { items: visibleDownloads, bind: downloadPage, list: downloadList } = downloadPager
const thumbLoading = new Set<number>()
const thumbTargets = new Map<number, Element>()
let thumbObserver: IntersectionObserver | null = null

const assetsById = computed(() => new Map(assets.value.map(row => [row.id, row])))
const groupedAssets = computed(() => {
  const grouped = new Map<string, AssetRow[]>()
  for (const asset of pageAssets.value) {
    const key = asset.account?.trim() || UNASSIGNED_ACCOUNT
    const rows = grouped.get(key) ?? []
    rows.push(asset)
    grouped.set(key, rows)
  }
  const counts = new Map(accountCounts.value.map((item) => [item.account_key, item.count]))
  return [...grouped.entries()]
    .sort(([left], [right]) => {
      if (left === UNASSIGNED_ACCOUNT) return 1
      if (right === UNASSIGNED_ACCOUNT) return -1
      return left.localeCompare(right, 'zh-CN')
    })
    .map(([key, rows]) => ({
      key,
      label: key === UNASSIGNED_ACCOUNT ? '未归属账号' : key,
      rows,
      count: counts.get(key) ?? rows.length
    }))
})

// ---------------------------------------------------------------- 引擎调用

/** 跑 asset_library.py，返回 result.data；stage 事件实时回调 */
function runCli(args: string[], onStage?: (s: string, p: number) => void): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    let settled = false
    let taskId: string | null = null
    let off: () => void = () => undefined
    const settle = (fn: () => void): void => {
      if (settled) return
      settled = true
      off()
      fn()
    }
    off = window.api.engine.onEvent((e) => {
      if (taskId && e.taskId !== taskId) return
      if (e.type === 'stage') {
        onStage?.(e.stage ?? '', e.percent ?? 0)
      } else if (e.type === 'result') {
        settle(() => resolve((e.data ?? {}) as Record<string, unknown>))
      } else if (e.type === 'error') {
        settle(() => reject(new Error(e.message ?? '引擎返回错误')))
      }
    })
    window.setTimeout(() => settle(() => reject(new Error('素材库命令超时（30 秒）'))), 30_000)
    void window.api.engine
      .run({ script: 'asset_library.py', args })
      .then((reply) => {
        if (!reply.taskId) settle(() => reject(new Error(reply.error ?? '命令启动失败')))
        else taskId = reply.taskId
      })
  })
}

// ---------------------------------------------------------------- 数据加载

async function loadList(): Promise<void> {
  const args = ['--db', DB_PATH, '--root', ROOT, 'list', '--all-rows']
  if (filter.account) args.push('--account', filter.account)
  if (filter.productId.trim()) args.push('--product-id', filter.productId.trim())
  if (filter.tag) args.push('--tag', filter.tag)
  if (filter.date.trim()) args.push('--date', filter.date.trim())
  if (filter.status) args.push('--status', filter.status)
  const data = await runCli(args)
  assets.value = (data.rows ?? []) as AssetRow[]
  accountCounts.value = (data.account_counts ?? []) as AccountAssetCount[]
}

async function loadAccountNames(): Promise<void> {
  const data = await runCli(['--db', DB_PATH, 'accounts'])
  accountNames.value = (data.accounts ?? []) as string[]
}

async function loadAccountOptions(): Promise<void> {
  const result = await window.api.qianchuan.uploadTargets()
  if (result.ok === false) return
  const targets = Array.isArray(result.rows) ? result.rows as AccountOption[] : []
  accountOptions.value = [...new Map(targets.map((row) => [row.account_id, row])).values()]
}

async function loadTags(): Promise<void> {
  const data = await runCli(['--db', DB_PATH, 'tags'])
  tags.value = (data.tags ?? []) as string[]
}

async function loadCategories(): Promise<void> {
  const data = await runCli(['--db', DB_PATH, 'categories'])
  categories.value = (data.categories ?? []) as string[]
}

/** 卡片进入素材滚动区域附近时才读取缩略图，避免页面打开后串行读取几十张图片。 */
function registerThumbTarget(asset: AssetRow, target: unknown): void {
  const previous = thumbTargets.get(asset.id)
  if (previous) {
    thumbObserver?.unobserve(previous)
    thumbTargets.delete(asset.id)
  }
  if (!(target instanceof Element) || !asset.thumb_path || thumbMap[asset.id] || thumbLoading.has(asset.id)) return

  thumbTargets.set(asset.id, target)
  if (typeof IntersectionObserver === 'undefined') {
    void loadThumb(asset)
    return
  }

  thumbObserver ??= new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue
      const id = Number((entry.target as HTMLElement).dataset.assetId)
      thumbObserver?.unobserve(entry.target)
      thumbTargets.delete(id)
      const visibleAsset = assetsById.value.get(id)
      if (visibleAsset) void loadThumb(visibleAsset)
    }
  }, { root: gridWrap.value, rootMargin: '160px' })
  ;(target as HTMLElement).dataset.assetId = String(asset.id)
  thumbObserver.observe(target)
}

async function loadThumb(asset: AssetRow): Promise<void> {
  if (!asset.thumb_path || thumbMap[asset.id] || thumbLoading.has(asset.id)) return
  thumbLoading.add(asset.id)
  try {
    const url = await window.api.assets.getThumb(asset.thumb_path)
    if (url) thumbMap[asset.id] = url
  } catch {
    // 缩略图失败时保留占位图，不阻断素材列表和其他操作。
  } finally {
    thumbLoading.delete(asset.id)
  }
}

function goToAssetPage(nextPage: number): void {
  assetPager.setPage(nextPage)
  gridWrap.value?.scrollTo({ top: 0 })
}

async function scan(): Promise<void> {
  scanning.value = true
  notice.value = ''
  try {
    const data = await runCli(['--db', DB_PATH, '--root', ROOT, 'scan'], (stage, p) => {
      notice.value = `${stage}（${p}%）`
    })
    notice.value = `扫描完成：新增 ${data.added ?? 0}，更新 ${data.updated ?? 0}，缩略图 ${data.thumbs_ok ?? 0}，清理失效 ${data.removed_missing ?? 0}`
    await Promise.all([loadList(), loadAccountNames(), loadAccountOptions(), loadTags(), loadCategories()])
    notifyAssetChanged()
    notifyGlobal(notice.value, 'success')
  } catch (err) {
    notice.value = `扫描失败：${String(err)}`
    notifyGlobal(notice.value, 'error')
  } finally {
    scanning.value = false
  }
}

/** 广播素材库变更（供底部状态栏刷新记录数） */
function notifyAssetChanged(): void {
  window.dispatchEvent(new CustomEvent('asset-library-changed'))
}

async function refresh(): Promise<void> {
  await Promise.all([loadList(), loadAccountNames(), loadAccountOptions(), loadTags(), loadCategories()])
}

/** 网页下载流程不携带唯一抖音账号时，由操作人一次性确认素材归属。 */
async function assignSelectedAccount(): Promise<void> {
  if (!chosenAccountId.value || !selected.value.size) return
  let assigned = 0
  const errors: string[] = []
  for (const id of selected.value) {
    try {
      const result = await runCli(['--db', DB_PATH, 'assign-account', '--id', String(id), '--account-id', String(chosenAccountId.value)])
      if (result.ok) assigned += 1
      else errors.push(`#${id} ${String(result.error ?? '归属失败')}`)
    } catch (error) { errors.push(`#${id} ${String(error)}`) }
  }
  selected.value = new Set()
  await refresh()
  notice.value = `账号归属已确认 ${assigned} 条${errors.length ? `；失败 ${errors.length} 条：${errors[0]}` : ''}。来源未知的素材仍不能自动上传。`
  notifyGlobal(notice.value, errors.length ? 'error' : 'success')
}

/** 旧素材没有可靠下载记录时，仅允许用户明确核对后标记网页来源。 */
async function confirmSelectedWebSource(): Promise<void> {
  if (!chosenAccountId.value || !selected.value.size) return
  if (!window.confirm('请确认所选 MP4 都是从网页下载的素材，不含商品详情图生成视频。确认后将同时登记所属账号。')) return
  let registered = 0
  const errors: string[] = []
  for (const id of selected.value) {
    const row = assets.value.find((asset) => asset.id === id)
    if (!row) continue
    const args = ['--db', DB_PATH, 'register', '--file-path', row.file_path,
      '--source-type', 'web_download', '--account-id', String(chosenAccountId.value)]
    if (row.product_id) args.push('--product-id', row.product_id)
    try {
      const result = await runCli(args)
      if (result.ok) registered += 1
      else errors.push(`#${id} ${String(result.error ?? '来源确认失败')}`)
    } catch (error) { errors.push(`#${id} ${String(error)}`) }
  }
  selected.value = new Set()
  await refresh()
  notice.value = `已确认网页下载来源 ${registered} 条${errors.length ? `；失败 ${errors.length} 条：${errors[0]}` : ''}。`
  notifyGlobal(notice.value, errors.length ? 'error' : 'success')
}

// ---------------------------------------------------------------- 检索

function applyFilter(): void {
  selected.value = new Set()
  goToAssetPage(1)
  void refresh()
}

// ---------------------------------------------------------------- 删除（二次确认）

async function removeSelected(): Promise<void> {
  if (selected.value.size === 0) return
  const ok = window.confirm(
    `确定删除选中的 ${selected.value.size} 个素材吗？\n对应的文件也会被永久删除。`
  )
  if (!ok) return
  notice.value = ''
  let deleted = 0
  let failed = 0
  let firstFailure = ''
  for (const id of selected.value) {
    try {
      const data = await runCli(['--db', DB_PATH, '--root', ROOT, 'delete', '--id', String(id)])
      if (data.ok) deleted += 1
      else {
        failed += 1
        firstFailure ||= String(data.error ?? '未知')
      }
    } catch (err) {
      failed += 1
      firstFailure ||= String(err)
    }
  }
  selected.value = new Set()
  await refresh()
  if (failed > 0) {
    notice.value = `删除完成：成功 ${deleted} 项，失败 ${failed} 项。首个失败原因：${firstFailure}`
    notifyGlobal(notice.value, 'error')
  }
  if (deleted > 0) {
    if (failed === 0) notice.value = `已删除 ${deleted} 个素材（文件已移除）`
    notifyAssetChanged()
    if (failed === 0) notifyGlobal(notice.value, 'success')
  }
}

function toggleRow(id: number): void {
  const next = new Set(selected.value)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  selected.value = next
}

function toggleAll(): void {
  const all = assets.value.map((a) => a.id)
  const allSelected = all.every((id) => selected.value.has(id))
  selected.value = allSelected ? new Set() : new Set(all)
}

// ---------------------------------------------------------------- 标签 / 打开文件夹

async function editTags(row: AssetRow): Promise<void> {
  const input = window.prompt('设置标签（逗号分隔）：', row.tags.join(','))
  if (input === null) return
  await runCli(['--db', DB_PATH, 'tag-set', '--id', String(row.id), '--tags', input])
  await refresh()
}

function openFolder(row: AssetRow): void {
  void window.api.assets.openFolder(row.file_path)
}

// ---------------------------------------------------------------- 格式化

function fmtSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

let downloadRevision = -1
let waitingForDownloadSnapshot = true
let downloadViewMounted = false
let pendingDownloadUpdates: MaterialDownloadUpdate[] = []
let stopDownloadProgress: (() => void) | undefined

function applyDownloadUpdate(update: MaterialDownloadUpdate): void {
  if (waitingForDownloadSnapshot) {
    pendingDownloadUpdates.push(update)
    return
  }
  if (update.revision <= downloadRevision) return
  const byId = new Map(downloads.value.map(row => [row.id, row]))
  for (const id of update.removedIds) byId.delete(id)
  for (const row of update.rows) byId.set(row.id, row)
  downloads.value = [...byId.values()]
  downloadRevision = update.revision
}

async function refreshDownloadSnapshot(): Promise<void> {
  try {
    const snapshot = await window.api.assets.downloadSnapshot()
    if (!downloadViewMounted) return
    if (snapshot.revision >= downloadRevision) {
      downloads.value = snapshot.rows
      downloadRevision = snapshot.revision
    }
    downloadError.value = ''
  } catch {
    if (downloadViewMounted) downloadError.value = '无法读取下载进度，请刷新重试。'
  } finally {
    if (downloadViewMounted) {
      waitingForDownloadSnapshot = false
      downloadsLoading.value = false
      for (const update of pendingDownloadUpdates) applyDownloadUpdate(update)
      pendingDownloadUpdates = []
    }
  }
}

// ---------------------------------------------------------------- 生命周期

let offEngine: (() => void) | undefined
useAppRefresh(() => props.showDownloads ? refreshDownloadSnapshot() : refresh())
watch(() => props.showDownloads, (showDownloads) => {
  if (!showDownloads) void refresh()
})
onMounted(() => {
  downloadViewMounted = true
  stopDownloadProgress = window.api.assets.onDownloadProgress(applyDownloadUpdate)
  void refreshDownloadSnapshot()
  if (!props.showDownloads) void refresh()
})
onBeforeUnmount(() => {
  downloadViewMounted = false
  stopDownloadProgress?.()
  pendingDownloadUpdates = []
  offEngine?.()
  thumbObserver?.disconnect()
  thumbTargets.clear()
})
</script>

<template>
  <section class="lib">
    <template v-if="assetPane === 'downloads'">
      <header class="download-header">
        <h2>素材下载进度</h2>
        <button type="button" class="btn" @click="refreshDownloadSnapshot">刷新进度</button>
      </header>
      <div class="download-summary" aria-label="自动下载任务概况">
        <span>进行中 <b>{{ downloadSummary.active }}</b></span>
        <span>已完成 <b>{{ downloadSummary.completed }}</b></span>
        <span>待重试 <b>{{ downloadSummary.retry }}</b></span>
      </div>
      <div v-if="retryableDownloads.length" class="download-retry-controls">
        <label>
          <input
            type="checkbox"
            :checked="allRetryableDownloadsSelected"
            :indeterminate.prop="selectedDownloads.length > 0 && !allRetryableDownloadsSelected"
            :disabled="retryingDownloads"
            @change="selectRetryableDownloads(($event.target as HTMLInputElement).checked)"
          />
          全选可重试
        </label>
        <button type="button" class="btn primary" :disabled="retryingDownloads || !selectedDownloads.length"
          @click="retryDownloads(selectedDownloads)">
          批量重试<span v-if="selectedDownloads.length">（{{ selectedDownloads.length }}）</span>
        </button>
      </div>
      <p v-if="downloadError" class="notice" role="status">{{ downloadError }}</p>
      <p v-if="retrySummary" class="notice" role="status">{{ retrySummary }}</p>
      <details v-if="retryIssues.length" class="download-retry-issues">
        <summary>查看未排队原因（{{ retryIssues.length }}）</summary>
        <ul>
          <li v-for="(item, index) in retryIssues" :key="index">
            <template v-if="item.productId">账号 {{ item.accountId }} · 商品 {{ item.productId }} · </template>{{ item.reason }}
          </li>
        </ul>
      </details>
      <div ref="downloadList" class="grid-wrap download-list" aria-label="自动素材下载">
        <p v-if="downloadsLoading" class="empty">正在读取下载进度…</p>
        <p v-else-if="!downloadRows.length && !downloadError" class="empty">本次会话暂无自动下载任务。</p>
        <article v-for="row in visibleDownloads" :key="row.id" class="download-row product-list-lazy-row">
          <header class="download-row-head">
            <div class="download-row-product">
              <input v-if="canRetryDownload(row)" v-model="selectedDownloadIds" type="checkbox" :value="row.id"
                :disabled="retryingDownloads" :aria-label="`选择账号 ${row.accountName || row.accountId} 的商品 ${row.productId}`" />
              <ProductSummary :product-id="row.productId" :account-name="row.accountName || `账号 ${row.accountId}`"
                :source="row.source === 'cart' ? '百应加车后素材' : '抖音发布后素材'" />
            </div>
            <div class="download-row-actions">
              <span class="download-status" :data-status="row.status" :class="{ 'wait-retry': waitingToRetry(row) }">
                {{ waitingToRetry(row) ? '待重试' : downloadStatusLabels[row.status] }}
              </span>
              <button v-if="canRetryDownload(row)" type="button" class="btn small" :disabled="retryingDownloads"
                @click="retryDownloads([row])">重试下载</button>
            </div>
          </header>
          <div class="download-metrics">
            <span>{{ row.source === 'cart' ? '不同素材' : '本轮入库' }} {{ row.completedCount }}<template v-if="row.targetCount !== undefined"> / {{ row.targetCount }}</template> 条</span>
            <span v-if="row.fileIndex && currentFileStatuses.has(row.status)">当前视频 {{ row.fileIndex }} / {{ row.fileTotal }}</span>
            <span v-if="row.retryAt">下次重试 {{ row.retryAt.replace('T', ' ') }}</span>
          </div>
          <div v-if="row.status === 'downloading'" class="download-file-progress">
            <progress :value.attr="row.filePercent" max="100" :aria-label="`商品 ${row.productId} 当前视频下载进度`"></progress>
            <span>{{ row.filePercent === undefined ? '下载中' : `${row.filePercent}%` }}</span>
          </div>
          <p v-if="row.reason" class="download-reason">{{ row.reason }}</p>
          <details v-if="row.screening.length" class="download-screening">
            <summary>
              <span>筛查明细</span>
              <span>重复跳过 {{ row.duplicateCount }} 条</span>
              <span>确认水印拦截 {{ row.watermarkCount }} 条</span>
            </summary>
            <ul>
              <li v-for="entry in row.screening" :key="`${entry.kind}:${entry.item}`">
                <strong>{{ entry.item }}</strong>
                <span>{{ entry.kind === 'duplicate' ? '重复跳过' : '确认水印拦截' }} · {{ entry.reason }}</span>
                <small v-if="entry.overlap !== undefined || entry.matched">
                  <template v-if="entry.overlap !== undefined">画面重合 {{ Math.round(entry.overlap * 100) }}%</template>
                  <template v-if="entry.overlap !== undefined && entry.matched"> · </template>
                  <template v-if="entry.matched">匹配 {{ entry.matched }}</template>
                </small>
              </li>
            </ul>
          </details>
        </article>
      </div>
      <ProductListPageSize label="素材下载进度" v-bind="downloadPage" @update:size="downloadPager.setSize" @update:page="downloadPager.setPage" />
    </template>

    <!-- ---------- 工具栏 ---------- -->
    <div v-show="assetPane === 'library'" class="toolbar" data-workspace-section="asset-filters">
      <label class="fld">
        <span class="lbl">账号</span>
        <select v-model="filter.account" class="input account-input" @change="applyFilter">
          <option value="">全部账号</option>
          <option v-for="name in accountNames" :key="name" :value="name">{{ name }}</option>
          <option :value="UNASSIGNED_ACCOUNT">未归属账号</option>
        </select>
      </label>

      <label class="fld">
        <span class="lbl">商品 ID</span>
        <input v-model="filter.productId" class="input id-input" placeholder="如 7076521897453267950" @keyup.enter="applyFilter" />
      </label>

      <label class="fld">
        <span class="lbl">标签</span>
        <select v-model="filter.tag" class="input" @change="applyFilter">
          <option value="">全部</option>
          <option v-for="t in tags" :key="t" :value="t">{{ t }}</option>
        </select>
      </label>

      <label class="fld">
        <span class="lbl">日期</span>
        <input v-model="filter.date" class="input date-input" type="date" @change="applyFilter" />
      </label>

      <label class="fld">
        <span class="lbl">状态</span>
        <select v-model="filter.status" class="input" @change="applyFilter">
          <option value="ready">已就绪</option>
          <option value="archived">已归档</option>
        </select>
      </label>

      <button class="btn primary" :disabled="scanning" @click="scan">
        {{ scanning ? '扫描中…' : '重新扫描目录' }}
      </button>
      <button class="btn" @click="refresh">刷新</button>
      <select v-model.number="chosenAccountId" class="input account-input" aria-label="为所选素材指定抖音账号">
        <option :value="0">指定所属账号…</option>
        <option v-for="account in accountOptions" :key="account.account_id" :value="account.account_id">{{ account.account_name }}</option>
      </select>
      <button class="btn" :disabled="selected.size === 0 || !chosenAccountId" @click="assignSelectedAccount">确认所选归属</button>
      <button class="btn" :disabled="selected.size === 0 || !chosenAccountId" @click="confirmSelectedWebSource">确认旧素材网页来源</button>
      <button class="btn danger" :disabled="selected.size === 0" @click="removeSelected">
        删除所选（{{ selected.size }}）
      </button>
    </div>

    <p v-if="notice && assetPane === 'library'" class="notice">{{ notice }}</p>

    <div v-show="assetPane === 'library'" class="view-toolbar">
      <div class="view-switch" role="group" aria-label="素材展示方式">
        <button type="button" :class="{ active: viewMode === 'all' }" @click="viewMode = 'all'">全部素材</button>
        <button type="button" :class="{ active: viewMode === 'account' }" @click="viewMode = 'account'">按账号分组</button>
      </div>
      <span class="muted">{{ filter.account ? '当前账号筛选结果' : '当前筛选结果' }}：{{ assets.length }} 个素材</span>
    </div>

    <!-- ---------- 素材网格 ---------- -->
    <div v-show="assetPane === 'library'" ref="gridWrap" class="grid-wrap" data-workspace-section="asset-list">
      <div v-if="assets.length === 0" class="empty">
        <p>当前筛选条件下没有素材。清除筛选后可重新查看，或点「重新扫描目录」登记下载目录里的成品素材。</p>
        <p class="sub">约定目录：{下载目录}/{账号}/{日期}/{商品ID}/{文件}.mp4</p>
      </div>

      <div v-else-if="viewMode === 'all'" class="grid">
        <div v-for="a in pageAssets" :key="a.id" class="card product-list-lazy-row" :class="{ selected: selected.has(a.id) }">
          <div :ref="(el) => registerThumbTarget(a, el)" class="cover" role="button" tabindex="0" :aria-label="`${selected.has(a.id) ? '取消选择' : '选择'}素材 ${a.file_name}`" @click="toggleRow(a.id)" @keydown.enter.prevent="toggleRow(a.id)" @keydown.space.prevent="toggleRow(a.id)">
            <img v-if="thumbMap[a.id]" :src="thumbMap[a.id]" alt="" />
            <div v-else class="cover-ph">{{ a.file_name.slice(-3) }}</div>
          </div>

          <div class="meta">
            <div class="name" :title="a.file_name">{{ a.file_name }}</div>
            <div class="owner">账号：{{ a.account?.trim() || '未归属账号' }}</div>
            <div class="line muted">来源：{{ a.source_type === 'web_download' ? '网页下载' : a.source_type === 'detail_generated' ? '详情图生成' : '待确认' }}</div>
            <div class="line">
              <span v-if="a.category !== (a.account?.trim() || '')" class="badge">{{ a.category }}</span>
              <span v-if="a.product_id" class="prod mono" :title="a.product_id">ID {{ a.product_id }}</span>
            </div>
            <div v-if="a.tags.length" class="tags">
              <span v-for="t in a.tags" :key="t" class="tag">{{ t }}</span>
            </div>
            <div class="line muted">{{ fmtSize(a.file_size) }} · {{ a.status }}</div>
          </div>

          <div class="ops">
            <input type="checkbox" :aria-label="`选择素材 ${a.file_name}`" :checked="selected.has(a.id)" @change="toggleRow(a.id)" />
            <button class="btn small" title="打开所在文件夹" aria-label="打开所在文件夹" @click="openFolder(a)">📁</button>
            <button class="btn small" title="设置标签" aria-label="设置标签" @click="editTags(a)">🏷</button>
          </div>
        </div>
      </div>

      <div v-else class="account-groups">
        <section v-for="group in groupedAssets" :key="group.key" class="account-group">
          <header class="account-group-head">
            <h3>{{ group.label }}</h3>
            <span>{{ group.count }} 个素材</span>
          </header>
          <div class="grid">
            <div v-for="a in group.rows" :key="a.id" class="card" :class="{ selected: selected.has(a.id) }">
              <div :ref="(el) => registerThumbTarget(a, el)" class="cover" role="button" tabindex="0" :aria-label="`${selected.has(a.id) ? '取消选择' : '选择'}素材 ${a.file_name}`" @click="toggleRow(a.id)" @keydown.enter.prevent="toggleRow(a.id)" @keydown.space.prevent="toggleRow(a.id)">
                <img v-if="thumbMap[a.id]" :src="thumbMap[a.id]" alt="" />
                <div v-else class="cover-ph">{{ a.file_name.slice(-3) }}</div>
              </div>
              <div class="meta">
                <div class="name" :title="a.file_name">{{ a.file_name }}</div>
                <div class="owner">账号：{{ a.account?.trim() || '未归属账号' }}</div>
                <div class="line muted">来源：{{ a.source_type === 'web_download' ? '网页下载' : a.source_type === 'detail_generated' ? '详情图生成' : '待确认' }}</div>
                <div class="line">
                  <span v-if="a.category !== (a.account?.trim() || '')" class="badge">{{ a.category }}</span>
                  <span v-if="a.product_id" class="prod mono" :title="a.product_id">ID {{ a.product_id }}</span>
                </div>
                <div v-if="a.tags.length" class="tags">
                  <span v-for="t in a.tags" :key="t" class="tag">{{ t }}</span>
                </div>
                <div class="line muted">{{ fmtSize(a.file_size) }} · {{ a.status }}</div>
              </div>
              <div class="ops">
                <input type="checkbox" :aria-label="`选择素材 ${a.file_name}`" :checked="selected.has(a.id)" @change="toggleRow(a.id)" />
                <button class="btn small" title="打开所在文件夹" aria-label="打开所在文件夹" @click="openFolder(a)">📁</button>
                <button class="btn small" title="设置标签" aria-label="设置标签" @click="editTags(a)">🏷</button>
              </div>
            </div>
          </div>
        </section>
      </div>
    </div>

    <ProductListPageSize v-if="assetPane === 'library'" label="素材库" v-bind="assetPage" @update:size="assetPager.setSize($event); goToAssetPage(1)" @update:page="goToAssetPage" />
  </section>
</template>

<style scoped>
.lib {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 12px;
  overflow: hidden;
  box-shadow: var(--shadow-card);
}

.toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  flex-shrink: 0;
  padding-bottom: 11px;
  border-bottom: 1px solid var(--border);
}

.download-header, .download-summary, .download-row-head, .download-metrics, .download-file-progress {
  display: flex;
  align-items: center;
  gap: 10px;
}
.download-header, .download-summary { flex: 0 0 auto; justify-content: space-between; }
.download-header h2 { margin: 0; color: var(--text); font-size: 18px; }
.download-summary { justify-content: flex-start; flex-wrap: wrap; color: var(--text-muted); font-size: 13px; }
.download-summary span { padding: 5px 10px; border: 1px solid var(--border); border-radius: 8px; }
.download-summary b { color: var(--text); margin-left: 3px; }
.download-list { padding-right: 4px; }
.download-row { padding: 12px; margin-bottom: 8px; border: 1px solid var(--border); border-radius: 8px; }
.download-row-head { justify-content: space-between; align-items: flex-start; flex-wrap: wrap; }
.download-row-head > div { display: flex; flex-wrap: wrap; align-items: baseline; gap: 5px 10px; min-width: 0; }
.download-row-head > .download-row-product { flex: 1 1 260px; flex-wrap: nowrap; align-items: flex-start; }
.download-row-product > input { flex: 0 0 auto; }
.download-row-head > .download-row-actions { align-items: center; justify-content: flex-end; }
.download-retry-controls, .download-retry-controls label { display: flex; align-items: center; gap: 8px; }
.download-retry-controls { flex: 0 0 auto; flex-wrap: wrap; font-size: 13px; }
.download-retry-issues { flex: 0 0 auto; max-height: 128px; overflow: auto; color: var(--text-muted); font-size: 12px; }
.download-retry-issues ul { margin: 6px 0; padding-left: 20px; }
.download-status { flex-shrink: 0; border-radius: 12px; background: var(--brand-soft); color: var(--brand); padding: 3px 8px; font-size: 12px; }
.download-status[data-status='completed'] { background: #e6f7ed; color: #16834d; }
.download-status[data-status='failed'], .download-status.wait-retry { background: #fff1eb; color: #9a3412; }
.download-metrics, .download-file-progress, .download-reason { margin: 7px 0 0; font-size: 12px; }
.download-metrics { color: var(--text-muted); flex-wrap: wrap; }
.download-file-progress progress { width: min(100%, 480px); height: 11px; accent-color: var(--brand); }
.download-file-progress span { flex-shrink: 0; }
.download-reason { color: var(--text-muted); overflow-wrap: anywhere; }
.download-screening { margin-top: 8px; font-size: 12px; }
.download-screening summary { cursor: pointer; padding-block: 3px; color: var(--brand); }
.download-screening summary span + span { margin-inline-start: 10px; color: var(--text-muted); }
.download-screening ul { list-style: none; padding: 0; margin: 4px 0 0; }
.download-screening li { display: flex; flex-wrap: wrap; gap: 4px 10px; border-top: 1px solid var(--border); padding: 6px 0; overflow-wrap: anywhere; }
.download-screening li small { color: var(--text-muted); }

.fld {
  display: flex;
  align-items: center;
  gap: 6px;
}

.lbl {
  color: var(--text-muted);
  font-size: 13px;
}

.input {
  height: 28px;
  padding: 0 8px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--bg-panel);
  color: var(--text);
  font-size: 13px;
  font-family: inherit;
}

.id-input {
  width: 220px;
}

.date-input {
  width: 130px;
}

.account-input {
  min-width: 150px;
  max-width: 220px;
}

.btn {
  height: 28px;
  padding: 0 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--bg-status);
  color: var(--text);
  font-size: 13px;
  cursor: pointer;
}

.btn:hover:not(:disabled) {
  border-color: var(--brand);
  color: var(--brand);
  background: var(--brand-soft);
}

.btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.btn.primary {
  background: var(--brand);
  border-color: var(--brand);
  color: #fff;
}

.btn.primary:hover:not(:disabled) {
  background: var(--brand);
}

.btn.danger {
  border-color: #dc2626;
  color: #dc2626;
}

.btn.small {
  height: 22px;
  padding: 0 6px;
  font-size: 12px;
}

.notice {
  margin: 0;
  padding: 6px 10px;
  background: #fff8e6;
  border: 1px solid #f0d9a0;
  border-radius: var(--radius);
  color: #7a5a10;
  font-size: 12px;
  flex-shrink: 0;
}

.grid-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
}

.asset-pagination {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex: 0 0 auto;
  color: var(--text-muted);
  font-size: 12px;
}

.asset-pagination > div {
  display: flex;
  gap: 6px;
}

.empty {
  padding: 40px;
  text-align: center;
  color: var(--text-muted);
}

.empty .sub {
  font-size: 12px;
  opacity: 0.8;
}

.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(152px, 1fr));
  gap: 8px;
}

.view-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-shrink: 0;
}

.view-switch {
  display: inline-flex;
  padding: 2px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--bg-status);
}

.view-switch button {
  border: 0;
  border-radius: calc(var(--radius) - 2px);
  padding: 5px 10px;
  background: transparent;
  color: var(--text-muted);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}

.view-switch button.active {
  background: var(--brand);
  color: #fff;
}

.account-groups {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.account-group-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  margin-bottom: 8px;
  padding-bottom: 6px;
  border-bottom: 1px solid var(--border);
}

.account-group-head h3 {
  margin: 0;
  color: var(--text);
  font-size: 14px;
}

.account-group-head span,
.owner {
  color: var(--text-muted);
  font-size: 11px;
}

.card {
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
  background: var(--bg-panel);
  display: flex;
  flex-direction: column;
  box-shadow: 0 2px 8px rgba(32, 55, 94, .035);
  transition: border-color .15s ease, box-shadow .15s ease;
}

.card:hover { border-color: #b4c8eb; box-shadow: 0 5px 15px rgba(32, 55, 94, .10); }

.card.selected {
  border-color: var(--brand);
  box-shadow: 0 0 0 1px var(--brand);
}

.cover {
  aspect-ratio: 16 / 9;
  background: linear-gradient(145deg, #e9f0fb, #f6f8fd);
  cursor: pointer;
  display: grid;
  place-items: center;
  overflow: hidden;
}
.cover:focus-visible { outline: 2px solid var(--brand); outline-offset: -3px; }

.cover img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.cover-ph {
  color: var(--text-muted);
  font-size: 18px;
  text-transform: uppercase;
}

.meta {
  padding: 8px 9px;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 12px;
}

.name {
  display: -webkit-box;
  font-weight: 600;
  color: var(--text);
  line-height: 1.35;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  text-overflow: ellipsis;
}

.line {
  display: flex;
  align-items: center;
  gap: 6px;
}

.badge {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--brand-soft);
  color: var(--brand);
  font-size: 11px;
}

.prod {
  color: var(--text-muted);
  font-size: 11px;
}

.muted {
  color: var(--text-muted);
}

.tags {
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
}

.tag {
  padding: 0 5px;
  border-radius: 4px;
  background: var(--bg-placeholder);
  color: var(--text-muted);
  font-size: 11px;
}

.ops {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 9px;
  border-top: 1px solid var(--border);
  background: var(--bg-app);
}

.mono {
  font-family: Consolas, 'Courier New', monospace;
}
.lib { gap: 12px; padding: 14px; }
.toolbar { gap: 9px; padding-bottom: 12px; }
.btn { min-height: 32px; border-radius: var(--radius-control); }
.btn.primary { border-color: var(--brand); background: var(--brand); color: #fff; }
.card { border-radius: var(--radius); box-shadow: var(--shadow-card); }
.card:hover { border-color: var(--border-dark); box-shadow: var(--shadow-card); }
</style>
