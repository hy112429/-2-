<script setup lang="ts">
import ProductListPageSize, { useProductListPage, useProductTableChunks } from './ProductListPageSize.vue'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { notifyGlobal } from '../utils/notifications'
import { useAppRefresh } from '../utils/app_refresh'
import { createSelectionFilterSettings } from '../utils/selection_filters'

const emit = defineEmits<{
  (event: 'navigate', page: string): void
  (event: 'create-publish-task', product: { accountId: number; productId: string; title: string; sourceUrl: string }): void
}>()

type ProductState = 'pending' | 'cart_added' | 'selection_failed' | 'needs_review' | 'publish_failed' | 'published' | 'uploaded'
interface ProductRow extends ProductListRow {
  candidateSnapshot: Record<string, unknown>
}
interface AccountOption { id: number; name: string }
interface ProductDraft { title: string; sku: string; categoryText: string }
interface MaterialRecord {
  id: number
  materialName: string
  remoteMaterialId: string
  reviewStatus: string
  materialEvaluation: string
  evaluationCheckedAt: string
  completedAt: string
}

const STATUS_LABELS: Record<ProductState, string> = {
  pending: '待选品',
  cart_added: '已加入选品车',
  selection_failed: '选品失败',
  needs_review: '待核查',
  publish_failed: '发布失败',
  published: '已发布',
  uploaded: '已上传'
}

const rows = ref<ProductRow[]>([])
const { chunks, visible: visibleChunks, vProductChunk } = useProductTableChunks(rows, 64)
let listRequest = 0
const accounts = ref<AccountOption[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const accountFilter = ref(0)
const statusFilter = ref('')
const searchText = ref('')
const loading = ref(false)
const busy = ref(false)
const notice = ref('')
const noticeError = ref(false)
const progressText = ref('')
const selectedKeys = ref(new Set<string>())
const editing = ref<ProductRow | null>(null)
const editDraft = reactive<ProductDraft>({ title: '', sku: '', categoryText: '' })
const materialProduct = ref<ProductRow | null>(null)
const materialRecords = ref<MaterialRecord[]>([])
const materialPage = useProductListPage(materialRecords)
const { items: visibleMaterials, bind: materialPager, list: materialList } = materialPage
watch(materialProduct, () => materialPage.setPage(1))
const materialLoading = ref(false)
const materialError = ref('')
const materialRefreshingId = ref(0)
let searchTimer: number | undefined

const pageCount = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))
const selectedRows = computed(() => rows.value.filter((row) => selectedKeys.value.has(rowKey(row))))
const pendingSelected = computed(() => selectedRows.value.filter(canAddToCart))
const allVisibleSelected = computed(() => rows.value.length > 0 && selectedRows.value.length === rows.value.length)
const pageLabel = computed(() => `${total.value ? (page.value - 1) * pageSize.value + 1 : 0}–${Math.min(page.value * pageSize.value, total.value)} / ${total.value}`)

function rowKey(row: ProductRow): string { return `${row.accountId}:${row.productId}` }
function isDiscarded(row: ProductRow): boolean {
  return row.status === 'selection_failed' && String(row.failureReason || '').includes('已废弃')
}
function canAddToCart(row: ProductRow): boolean {
  return row.status === 'pending' || (row.status === 'selection_failed' && !isDiscarded(row))
}
function statusLabel(row: ProductRow): string {
  return isDiscarded(row) ? '已废弃' : (STATUS_LABELS[row.status as ProductState] ?? '待核查')
}
function displayDate(value: string): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value.replace('T', ' ') : date.toLocaleString('zh-CN', { hour12: false })
}

async function copyId(value: string, label: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(value)
    notifyGlobal(`${label}已复制`, 'success')
  } catch {
    notifyGlobal(`${label}复制失败，剪贴板不可用`, 'error')
  }
}

function materialQuality(record: MaterialRecord): string {
  const value = (record.materialEvaluation ?? '').trim()
  if (!record.evaluationCheckedAt || !value || value === '-') return '待判定'
  if (value.includes('搬运')) return '搬运'
  if (value.includes('首发')) return '首发'
  return value
}

function platformStatus(value: string, checkedAt: string): string {
  return checkedAt && value && value !== '-' ? value : '平台暂未显示'
}

async function loadMaterialRecords(row: ProductRow): Promise<void> {
  materialLoading.value = true
  materialError.value = ''
  try {
    const result = await window.api.qianchuan.materialRecords({ accountId: row.accountId, productId: row.productId })
    if (result.ok === false) throw new Error(String(result.error ?? '读取千川素材失败'))
    materialRecords.value = Array.isArray(result.rows) ? result.rows as MaterialRecord[] : []
  } catch (error) {
    materialError.value = String(error)
  } finally {
    materialLoading.value = false
  }
}

function openMaterialRecords(row: ProductRow): void {
  materialProduct.value = row
  materialRecords.value = []
  void loadMaterialRecords(row)
}

async function refreshMaterialRecord(record: MaterialRecord): Promise<void> {
  if (!materialProduct.value) return
  materialRefreshingId.value = record.id
  materialError.value = ''
  try {
    const result = await window.api.qianchuan.refreshMaterialStatus(record.id)
    if (result.ok === false) throw new Error(String(result.error ?? '平台状态查询失败'))
    await loadMaterialRecords(materialProduct.value)
    await load()
  } catch (error) {
    materialError.value = String(error)
  } finally {
    materialRefreshingId.value = 0
  }
}

async function load(): Promise<void> {
  const request = ++listRequest
  loading.value = true
  try {
    const result = await window.api.productList.list({
      accountId: accountFilter.value || null,
      status: statusFilter.value,
      query: searchText.value.trim(),
      limit: pageSize.value,
      offset: (page.value - 1) * pageSize.value
    })
    if (request !== listRequest) return
    rows.value = result.rows as ProductRow[]
    total.value = result.total
    accounts.value = result.accounts
    const visibleKeys = new Set(rows.value.map(rowKey))
    selectedKeys.value = new Set([...selectedKeys.value].filter((key) => visibleKeys.has(key)))
  } catch (error) {
    if (request !== listRequest) return
    noticeError.value = true
    notice.value = `商品列表读取失败：${String(error)}`
    notifyGlobal(notice.value, 'error')
  } finally {
    if (request === listRequest) loading.value = false
  }
}

watch([accountFilter, statusFilter, pageSize], () => { page.value = 1; void load() })
watch(searchText, () => {
  if (searchTimer) window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(() => { page.value = 1; void load() }, 280)
})

function toggleRow(row: ProductRow): void {
  const next = new Set(selectedKeys.value)
  if (next.has(rowKey(row))) next.delete(rowKey(row))
  else next.add(rowKey(row))
  selectedKeys.value = next
}

function toggleVisible(): void {
  const next = new Set(selectedKeys.value)
  const all = rows.value.length > 0 && rows.value.every((row) => next.has(rowKey(row)))
  for (const row of rows.value) all ? next.delete(rowKey(row)) : next.add(rowKey(row))
  selectedKeys.value = next
}

function openEdit(row: ProductRow): void {
  editing.value = row
  editDraft.title = row.title
  editDraft.sku = row.sku
  editDraft.categoryText = row.categoryLabels.join('，')
}

async function saveEdit(): Promise<void> {
  if (!editing.value || busy.value) return
  busy.value = true
  try {
    await window.api.productList.update({
      accountId: editing.value.accountId,
      productId: editing.value.productId,
      title: editDraft.title.trim(),
      sku: editDraft.sku.trim(),
      categoryLabels: editDraft.categoryText.split(/[，,、]/).map((item) => item.trim()).filter(Boolean).slice(0, 6)
    })
    editing.value = null
    noticeError.value = false
    notice.value = '商品信息已保存。'
    await load()
  } catch (error) {
    noticeError.value = true
    notice.value = `保存失败：${String(error)}`
  } finally {
    busy.value = false
  }
}

async function deleteRow(row: ProductRow): Promise<void> {
  if (busy.value || !window.confirm(`从商品列表移除「${row.title || row.productId}」？关联发布任务、千川上传记录或待核查商品会被保护。`)) return
  busy.value = true
  try {
    await window.api.productList.delete({ accountId: row.accountId, productId: row.productId })
    selectedKeys.value.delete(rowKey(row))
    noticeError.value = false
    notice.value = '商品已从列表移除。'
    await load()
  } catch (error) {
    noticeError.value = true
    notice.value = `无法删除：${String(error)}`
  } finally {
    busy.value = false
  }
}

function createPublishTask(row: ProductRow): void {
  emit('create-publish-task', {
    accountId: row.accountId,
    productId: row.productId,
    title: row.title,
    sourceUrl: row.sourceUrl || `https://haohuo.jinritemai.com/views/product/item2?id=${encodeURIComponent(row.productId)}`
  })
}

function engineCommand(script: string, args: string[]): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    let taskId = ''
    let settled = false
    let off = (): void => undefined
    let timer = 0
    const pendingEvents: EngineEventPayload[] = []
    const handleEvent = (event: EngineEventPayload): void => {
      if (!taskId || event.taskId !== taskId) return
      if (event.type === 'result') finish(() => resolve((event.data ?? {}) as Record<string, unknown>))
      if (event.type === 'error') finish(() => reject(new Error(event.message ?? '引擎操作失败')))
    }
    const finish = (action: () => void): void => {
      if (settled) return
      settled = true
      if (timer) window.clearTimeout(timer)
      off()
      action()
    }
    off = window.api.engine.onEvent((event) => {
      if (!taskId) pendingEvents.push(event)
      else handleEvent(event)
    })
    timer = window.setTimeout(() => finish(() => reject(new Error('操作超时'))), 30_000)
    void window.api.engine.run({ script, args }).then((reply) => {
      if (!reply.taskId) finish(() => reject(new Error(reply.error ?? '操作启动失败')))
      else {
        taskId = reply.taskId
        for (const event of pendingEvents.splice(0)) handleEvent(event)
      }
    }).catch((error) => finish(() => reject(error)))
  })
}

async function resolveCartContext(accountId: number, productId: string): Promise<{ settings: Record<string, unknown>; profilePath?: string; downloadPath: string }> {
  const paths = await window.api.appPaths.get()
  const saved = await engineCommand('selection_settings.py', ['--db', paths.databasePath, 'get', '--account-id', String(accountId)])
  const settingsRoot = (saved.settings ?? {}) as { global?: Record<string, unknown>; account?: Record<string, unknown> }
  const globalSettings = { ...(settingsRoot.global ?? {}) }
  const accountSettings = settingsRoot.account ?? {}
  const settings: Record<string, unknown> = { ...globalSettings }
  settings.categoryTree = Array.isArray(saved.categories) ? saved.categories : []
  const accountMode = String(accountSettings.selectionMode ?? 'inherit')
  const accountCategoryMode = String(accountSettings.categoryMode ?? 'inherit')
  settings.selectionMode = accountMode === 'inherit' ? globalSettings.selectionMode : accountMode
  settings.categoryMode = accountCategoryMode === 'inherit' ? globalSettings.categoryMode : accountCategoryMode
  if (accountMode === 'category' && accountSettings.categorySelection) settings.categorySelection = accountSettings.categorySelection
  if (accountSettings.filterOverrides && typeof accountSettings.filterOverrides === 'object') {
    Object.assign(
      settings,
      createSelectionFilterSettings(
        accountSettings.filterOverrides,
        createSelectionFilterSettings(globalSettings)
      )
    )
  }
  const profileKey = `account-${accountId}`
  const profilePathValue = String(accountSettings.browserProfilePath ?? '').trim()
  const profile = await window.api.browser.validateProfilePath({ profileKey, profilePath: profilePathValue || undefined })
  if (!profile.ok || !profile.path) throw new Error(profile.error ?? '账号浏览器缓存路径未通过校验')
  const downloadRoot = (await window.api.dir.getDownloadDir()).replace(/[\\/]+$/, '')
  const configuredDownload = String(accountSettings.downloadPath ?? '').trim()
  const path = await window.api.dir.canonicalizePath(configuredDownload || `${downloadRoot}\\账号-${accountId}`)
  if (!path.ok || !path.path) throw new Error(path.error ?? '账号下载目录未通过校验')
  const locks = await engineCommand('publish_queue.py', ['--db', paths.databasePath, 'product-locks', '--account-id', String(accountId)])
  const lockedIds = Array.isArray(locks.locks)
    ? (locks.locks as Array<Record<string, unknown>>).map((item) => String(item.product_id ?? item.productId ?? ''))
    : []
  if (lockedIds.includes(productId)) throw new Error('该商品已关联发布队列或已发布，本次不重复加车。')
  return { settings, profilePath: profilePathValue ? profile.path : undefined, downloadPath: path.path }
}

async function addOneToCart(row: ProductRow): Promise<boolean> {
  if (row.status === 'needs_review') throw new Error('该商品加车结果待核查，核查前不能重试。')
  const context = await resolveCartContext(row.accountId, row.productId)
  const savedCandidate = row.candidateSnapshot
  const cardIndex = Number(savedCandidate.cardIndex)
  if (!Number.isInteger(cardIndex)) throw new Error('商品缺少原候选快照，无法安全重试。')
  const candidate = { ...savedCandidate, productId: row.productId, title: row.title, cartAdded: false, cartAttempted: false }
  progressText.value = `${row.accountName} · ${row.title || row.productId}：正在复核并加入百应选品车…`
  let reply: Record<string, unknown>
  try {
    reply = await window.api.browser.runBaiyingSelection({
      profileKey: `account-${row.accountId}`,
      profilePath: context.profilePath,
      settings: context.settings,
      accountId: row.accountId,
      accountKey: `local:${row.accountId}`,
      downloadPath: context.downloadPath,
      selectedIndexes: [cardIndex],
      candidateSnapshot: [candidate],
      allowCandidateFallback: false,
      recoverExistingCart: false,
      refreshCandidatesById: true,
      analyzeBeforeCart: true,
      maxSelectedProducts: 1,
      stopAfterCart: true,
      previewOnly: false
    })
  } catch (error) {
    const reason = String(error)
    if (!/未向百应发送加车命令|本机登记前已停止平台操作|未执行加车/.test(reason)) {
      await window.api.productList.cartOutcome({ accountId: row.accountId, productId: row.productId, status: 'needs_review', reason })
    }
    throw error
  }
  const completed = Array.isArray(reply.completed) ? reply.completed as Array<Record<string, unknown>> : []
  const result = completed.find((item) => String(item.productId ?? '') === row.productId)
  if (result?.cartAdded === true) {
    await window.api.productList.cartOutcome({ accountId: row.accountId, productId: row.productId, status: 'cart_added' })
    const paths = await window.api.appPaths.get()
    try {
      await engineCommand('selection_settings.py', [
        '--db', paths.databasePath, 'quota', 'record', '--account-id', String(row.accountId), '--product-id', row.productId, '--videos', '0'
      ])
    } catch (error) {
      throw new Error(`百应已确认加车，但本机加车记录写入失败：${String(error)}`)
    }
    return true
  }
  if (result?.skipped === true || result?.cartAttempted === true) {
    const reason = String(result.status ?? result.error ?? '百应操作结果未能确认；请先核查选品车。')
    await window.api.productList.cartOutcome({ accountId: row.accountId, productId: row.productId, status: 'needs_review', reason })
    throw new Error(`结果待核查：${reason}`)
  }
  const reason = String(result?.status ?? result?.error ?? reply.error ?? '未确认加入选品车。')
  await window.api.productList.cartOutcome({ accountId: row.accountId, productId: row.productId, status: 'selection_failed', reason })
  throw new Error(reason)
}

async function runCart(rowsToAdd: ProductRow[], label: string): Promise<void> {
  const uniqueRows = [...new Map(rowsToAdd.map((row) => [rowKey(row), row])).values()]
    .filter(canAddToCart)
  if (!uniqueRows.length || busy.value) return
  if (!window.confirm(`将使用每个商品所属账号的百应隔离登录态，逐个复核并加入 ${uniqueRows.length} 个商品。遇到登录失效、限流或结果不明时会停止并保留核查状态。继续？`)) return
  busy.value = true
  let succeeded = 0
  let failed = 0
  try {
    for (const [index, row] of uniqueRows.entries()) {
      try {
        const added = await addOneToCart(row)
        if (added) succeeded++
      } catch (error) {
        failed++
        const message = String(error)
        noticeError.value = true
        notice.value = `${row.title || row.productId}：${message}`
        if (/登录|验证码|限流|超时|待核查|不确定|连接/.test(message)) break
      }
      progressText.value = `${label} ${Math.min(index + 1, uniqueRows.length)}/${uniqueRows.length} · 成功 ${succeeded} · 需处理 ${failed}`
      await load()
    }
    if (!failed) {
      noticeError.value = false
      notice.value = `加车处理完成：已确认加入 ${succeeded} 个商品。`
    }
  } finally {
    busy.value = false
    progressText.value = ''
    selectedKeys.value = new Set()
    await load()
    notifyGlobal(notice.value || '加车批次已结束。', noticeError.value ? 'warning' : 'success')
  }
}

async function addAllPending(): Promise<void> {
  if (busy.value) return
  busy.value = true
  try {
    const pending: ProductRow[] = []
    let offset = 0
    while (true) {
      const result = await window.api.productList.list({ accountId: accountFilter.value || null, status: 'pending', limit: 100, offset })
      pending.push(...result.rows as ProductRow[])
      offset += 100
      if (offset >= result.total || !result.rows.length) break
    }
    busy.value = false
    await runCart(pending, '一键加车')
  } catch (error) {
    busy.value = false
    noticeError.value = true
    notice.value = `读取待选品失败：${String(error)}`
  }
}

function goPage(next: number): void { page.value = Math.max(1, Math.min(pageCount.value, next)); void load() }
function applyPageSize(size: number): void {
  if (size === pageSize.value) goPage(1)
  else pageSize.value = size
}

useAppRefresh(() => load())
onMounted(() => { void load() })
</script>

<template>
  <section class="product-list-view">
    <header class="page-header">
      <div>
        <h1>商品列表</h1>
      </div>
      <div class="header-actions">
        <button class="btn" :disabled="loading || busy" @click="load">刷新</button>
        <button class="btn primary" :disabled="busy" @click="addAllPending">一键加入选品车</button>
      </div>
    </header>

    <div v-if="notice" class="notice" :class="{ error: noticeError }">{{ notice }}</div>
    <div v-if="progressText" class="progress-line"><span class="spinner"></span>{{ progressText }}</div>

    <div class="table-card card">
      <div class="toolbar" data-workspace-section="product-filters">
        <label>账号
          <select v-model.number="accountFilter">
            <option :value="0">全部账号</option>
            <option v-for="account in accounts" :key="account.id" :value="account.id">{{ account.name }}</option>
          </select>
        </label>
        <label>状态
          <select v-model="statusFilter">
            <option value="">全部状态</option>
            <option v-for="(label, status) in STATUS_LABELS" :key="status" :value="status">{{ label }}</option>
          </select>
        </label>
        <label class="search">搜索
          <input v-model="searchText" placeholder="商品名称、商品 ID 或账号" />
        </label>
        <div class="toolbar-end">
          <button class="btn primary" :disabled="!pendingSelected.length || busy" @click="runCart(pendingSelected, '批量加车')">批量加入选品车<span v-if="pendingSelected.length">（{{ pendingSelected.length }}）</span></button>
        </div>
      </div>

      <div class="table-caption">
        <div class="table-caption-summary">
          <strong>商品记录</strong><span>{{ pageLabel }}</span>
          <span v-if="selectedRows.length">已选 {{ selectedRows.length }} 件</span>
        </div>
      </div>
      <div :key="[accountFilter, statusFilter, page, pageSize, searchText].join(':')" class="table-scroll" role="region" aria-label="商品列表，可横向和纵向滚动" tabindex="0" data-workspace-section="product-list">
        <table :aria-rowcount="rows.length + 1">
          <thead>
            <tr>
              <th scope="col" class="check-col"><input type="checkbox" aria-label="选择本页商品" :title="pageSize > 100 ? '批量全选需要每页 100 条以内' : undefined" :checked="allVisibleSelected" :disabled="loading || pageSize > 100 || !rows.length" @change="toggleVisible"></th>
              <th scope="col">商品与账号</th><th scope="col">状态</th><th scope="col" class="code-col">推广 ID</th>
              <th scope="col">最后更新</th><th scope="col" class="action-col">操作</th>
            </tr>
          </thead>
          <template v-if="!loading && rows.length">
          <tbody v-for="chunk in chunks" :key="chunk.index" v-product-chunk="chunk.index">
            <template v-if="rows.length <= 100 || visibleChunks.has(chunk.index)">
            <tr v-for="(row, rowIndex) in chunk.rows" :key="rowKey(row)" :aria-rowindex="chunk.start + rowIndex + 2">
              <td><input type="checkbox" :aria-label="'选择商品 ' + row.productId" :checked="selectedKeys.has(rowKey(row))" @change="toggleRow(row)" /></td>
              <td>
                <div class="product-cell">
                  <div class="thumb">
                    <img v-if="row.coverUrl" loading="lazy" :src="row.coverUrl" :alt="row.title" @error="($event.target as HTMLImageElement).style.display='none'" />
                    <span v-else>商品</span>
                  </div>
                  <div class="product-copy">
                    <strong :title="row.title">{{ row.title || '未获取商品名称' }}</strong>
                    <small :title="row.accountName">{{ row.accountName }}</small>
                    <div class="product-id-row">
                      <span :title="`商品 ID ${row.productId}`">商品 ID {{ row.productId }}</span>
                      <button type="button" class="copy-id-button" :aria-label="`复制商品 ID ${row.productId}`" @click.stop="copyId(row.productId, '商品 ID')">复制</button>
                    </div>
                    <small>规格：{{ row.sku || '—' }}　分类：{{ row.categoryLabels.join(' / ') || '—' }}</small>
                    <button v-if="row.materialCount" type="button" class="material-summary" @click="openMaterialRecords(row)">千川已上传 {{ row.materialCount }} · 首发 {{ row.materialFirstCount }} · 搬运 {{ row.materialMovedCount }} · 待判定 {{ row.materialPendingCount }}<template v-if="row.materialOtherCount"> · 其他 {{ row.materialOtherCount }}</template>　查看素材质量</button>

                  </div>
                </div>
              </td>
              <td><span class="status-pill" :class="`status-${row.status}`">{{ statusLabel(row) }}</span></td>
              <td class="code-cell">
                <div class="code-id-row">
                  <span :title="row.commodityId || '—'">{{ row.commodityId || '—' }}</span>
                  <button v-if="row.commodityId" type="button" class="copy-id-button" :aria-label="`复制推广 ID ${row.commodityId}`" @click.stop="copyId(row.commodityId, '推广 ID')">复制</button>
                </div>
              </td>
              <td class="date-cell" :title="`更新时间：${displayDate(row.updatedAt)} · 选品时间：${displayDate(row.selectedAt)}`">{{ displayDate(row.updatedAt) }}</td>
              <td>
                <div class="row-actions">
                  <button v-if="canAddToCart(row)" class="text-button" :disabled="busy" @click="runCart([row], '单品加车')">加入选品车</button>
                  <button class="text-button" :disabled="row.status !== 'cart_added'" :title="row.status !== 'cart_added' ? '商品确认加车后才可创建发布计划' : '创建发布计划'" @click="createPublishTask(row)">创建发布计划</button>
                  <button v-if="row.recordSource === 'selection'" class="text-button" @click="openEdit(row)">编辑</button>
                </div>
                <details v-if="row.failureReason || row.recordSource === 'selection'" class="product-row-detail">
                  <summary>{{ row.failureReason ? '查看原因与操作' : '更多操作' }}</summary>
                  <p v-if="row.failureReason" class="failure-reason">{{ row.failureReason }}</p>
                  <button v-if="row.recordSource === 'selection'" class="text-button danger" :disabled="busy" @click="deleteRow(row)">删除商品记录</button>
                </details>
              </td>
            </tr>
            </template>
            <tr v-else aria-hidden="true"><td colspan="6" class="table-row-space" :style="{ height: chunk.height + 'px' }" /></tr>
          </tbody>
          </template>
          <tbody v-else-if="!loading">
            <tr><td colspan="6" class="empty-state"><div class="empty-state-content">
              <strong>{{ accountFilter || statusFilter || searchText.trim() ? '没有符合筛选条件的商品' : '还没有商品记录' }}</strong>
              <button v-if="!accountFilter && !statusFilter && !searchText.trim()" class="btn" @click="emit('navigate', '选品设置')">前往选品设置</button>
            </div></td></tr>
          </tbody>
          <tbody v-else><tr><td colspan="6" class="loading-state">正在读取商品列表…</td></tr></tbody>
        </table>
      </div>
      <ProductListPageSize label="商品列表" :page="page" :size="pageSize" :total="total" :disabled="loading" @update:size="applyPageSize" @update:page="goPage" />
    </div>

    <div v-if="materialProduct" class="modal-backdrop" @click.self="materialProduct = null">
      <section class="material-dialog" role="dialog" aria-modal="true" aria-label="商品素材质量">
        <header><div><h2>商品素材质量</h2><span>{{ materialProduct.accountName }} · {{ materialProduct.title || materialProduct.productId }}</span></div><button class="close-button" @click="materialProduct = null">×</button></header>
        <p class="material-hint">千川视频库的判定会在这里更新。上传成功不代表审核通过；没有返回判定时显示“待判定”。</p>
        <div class="material-dialog-actions"><span>已上传 {{ materialRecords.length }} 条</span><button class="btn" :disabled="materialLoading" @click="loadMaterialRecords(materialProduct)">刷新记录</button></div>
        <p v-if="materialError" class="notice error">{{ materialError }}</p>
        <p v-if="materialLoading" class="material-empty">正在读取素材状态…</p>
        <p v-else-if="!materialRecords.length" class="material-empty">暂未找到该商品的千川上传记录。</p>
        <div v-else ref="materialList" class="material-list">
          <article v-for="record in visibleMaterials" :key="record.id" class="material-record product-list-lazy-row">
            <div class="material-record-title"><strong :title="record.materialName">{{ record.materialName }}</strong><span class="quality-pill" :class="{ moved: materialQuality(record) === '搬运', first: materialQuality(record) === '首发' }">{{ materialQuality(record) }}</span></div>
            <div class="material-meta"><span>素材 ID：{{ record.remoteMaterialId }}</span><span>审核：{{ platformStatus(record.reviewStatus, record.evaluationCheckedAt) }}</span><span>核对：{{ displayDate(record.evaluationCheckedAt) }}</span><button class="text-button" :disabled="materialRefreshingId === record.id" @click="refreshMaterialRecord(record)">{{ materialRefreshingId === record.id ? '查询中…' : '查询平台' }}</button></div>
          </article>
        </div>
        <ProductListPageSize label="商品素材质量" v-bind="materialPager" @update:size="materialPage.setSize" @update:page="materialPage.setPage" />
      </section>
    </div>

    <div v-if="editing" class="modal-backdrop" @click.self="editing = null">
      <section class="edit-dialog" role="dialog" aria-modal="true" aria-label="编辑商品信息">
        <header><div><h2>编辑商品信息</h2><span>{{ editing.accountName }} · {{ editing.productId }}</span></div><button class="close-button" @click="editing = null">×</button></header>
        <label>商品名称<input v-model="editDraft.title" maxlength="500" /></label>
        <label>规格 / SKU<input v-model="editDraft.sku" maxlength="200" placeholder="可选" /></label>
        <label>分类标签<input v-model="editDraft.categoryText" placeholder="多个分类用逗号分隔" /></label>
        <p>编辑仅更新本机商品列表显示，不会修改百应平台商品信息。</p>
        <footer><button class="btn" @click="editing = null">取消</button><button class="btn primary" :disabled="busy || !editDraft.title.trim()" @click="saveEdit">保存</button></footer>
      </section>
    </div>
  </section>
</template>

<style scoped>
.product-list-view { display:flex; flex-direction:column; gap:14px; min-height:0; height:100%; color:var(--text); }
.page-header { display:flex; align-items:flex-end; justify-content:space-between; gap:18px; padding:4px 2px 2px; }
h1 { margin:0; font-size:22px; letter-spacing:.01em; }
.page-header p { margin:6px 0 0; color:var(--text-muted); font-size:12px; }
.header-actions,.toolbar-end { display:flex; align-items:center; gap:8px; flex:0 0 auto; }
.card { border:1px solid var(--border); border-radius:10px; background:var(--bg-card,#fff); box-shadow:0 2px 8px rgba(20,45,90,.045); }
.btn { min-height:32px; padding:0 11px; border:1px solid var(--border); border-radius:7px; background:#fff; color:var(--text); font-size:12px; cursor:pointer; white-space:nowrap; }
.btn:hover:not(:disabled) { border-color:#80a9fa; color:#2563eb; }
.btn:disabled { opacity:.48; cursor:not-allowed; }
.btn.primary { color:#fff; background:var(--brand); border-color:var(--brand); }
.notice,.progress-line { padding:9px 12px; border-radius:8px; color:var(--brand); background:var(--brand-soft); font-size:12px; }
.notice.error { color:#b42318; background:#fef2f2; }
.progress-line { display:flex; align-items:center; gap:8px; }
.spinner { width:13px; height:13px; border:2px solid #bfd4ff; border-top-color:var(--brand); border-radius:50%; animation:spin .8s linear infinite; }
@keyframes spin { to { transform:rotate(360deg); } }
.toolbar { display:flex; align-items:flex-end; gap:11px; padding:11px 12px; flex-wrap:wrap; }
.toolbar label,.pagination label { display:flex; flex-direction:column; gap:4px; color:var(--text-muted); font-size:10px; }
select,input { height:32px; min-width:135px; padding:0 9px; border:1px solid var(--border); border-radius:6px; color:var(--text); background:#fff; font-size:12px; }
.search { flex:1 1 220px; min-width:190px; }
.search input { width:100%; }
.toolbar-end { margin-left:auto; }
.table-card { display:flex; flex-direction:column; flex:1; min-height:0; overflow:hidden; }
.table-card > :not(.table-scroll) { flex-shrink: 0; }
.table-caption { display:flex; align-items:center; justify-content:space-between; gap:10px; padding:12px 14px; border-bottom:1px solid var(--border); }
.table-caption-summary { display:flex; align-items:baseline; flex-wrap:wrap; gap:5px 9px; }
.table-caption strong { font-size:13px; }
.table-caption-summary span { color:var(--text-muted); font-size:11px; }
.table-scroll { min-height:0; flex:1; overflow:auto; overscroll-behavior:contain; }
table { width:100%; min-width:1020px; border-collapse:collapse; table-layout:fixed; }
thead { position:sticky; top:0; z-index:1; background:#f7f9fc; }
th { padding:8px 8px; color:var(--text-muted); font-size:11px; font-weight:600; text-align:left; white-space:nowrap; }
td { padding:7px 8px; border-top:1px solid #edf0f5; font-size:12px; vertical-align:middle; }
.check-col { width:34px; }.action-col { width:186px; }.code-col { width:178px; }
th:nth-child(3) { width:96px; } th:nth-child(5) { width:145px; }
.product-cell { display:flex; align-items:center; min-width:0; gap:8px; }
.thumb { width:40px; height:40px; flex:0 0 40px; display:grid; place-items:center; overflow:hidden; border:1px solid #e6eaf0; border-radius:7px; color:#98a3b5; background:#f3f5f8; font-size:10px; }
.thumb img { width:100%; height:100%; object-fit:cover; }
.product-copy { display:flex; flex-direction:column; min-width:0; gap:3px; }
.product-copy strong { display:-webkit-box; overflow:hidden; -webkit-box-orient:vertical; -webkit-line-clamp:2; line-height:1.35; }
.product-copy span,.product-copy small { color:var(--text-muted); font-size:10px; }
.product-row-detail { margin-top:4px; color:var(--text-muted); font-size:11px; }
.product-row-detail summary { color:var(--brand); width:fit-content; }
.failure-reason { margin:5px 0; color:var(--danger); overflow-wrap:anywhere; line-height:1.4; }
.material-summary { align-self:flex-start; padding:0; border:0; background:transparent; color:#2563eb; font-size:10px; text-align:left; cursor:pointer; }
.material-summary:hover { text-decoration:underline; }
.status-pill { display:inline-flex; align-items:center; min-height:24px; padding:0 8px; border-radius:99px; background:var(--brand-soft); color:#2563eb; font-size:10px; white-space:nowrap; }
.status-cart_added,.status-published,.status-uploaded { color:#168044; background:#e9f8ef; }
.status-selection_failed,.status-publish_failed { color:#b42318; background:#fff0ef; }
.status-needs_review { color:#a15c00; background:#fff5dc; }
.code-cell { overflow:hidden; color:#475569; font-variant-numeric:tabular-nums; }
.code-id-row { display:flex; align-items:center; gap:5px; min-width:0; }
.code-id-row span { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.product-id-row { display:flex; align-items:center; gap:6px; min-width:0; }
.product-id-row span { min-width:0; overflow-wrap:anywhere; font-variant-numeric:tabular-nums; }
.copy-id-button { flex:0 0 auto; padding:2px 5px; border:1px solid var(--border); border-radius:5px; background:var(--bg-panel); color:var(--brand); font-size:10px; line-height:1.3; cursor:pointer; white-space:nowrap; }
.copy-id-button:hover { border-color:var(--brand); background:var(--brand-soft); }
.date-cell { overflow:hidden; color:var(--text-muted); font-size:11px; text-overflow:ellipsis; white-space:nowrap; }
.row-actions { display:flex; align-items:center; flex-wrap:wrap; gap:5px; }
.text-button { padding:3px 0; border:0; color:var(--brand); background:transparent; font-size:11px; cursor:pointer; white-space:nowrap; }
.text-button:disabled { color:#a5adba; cursor:not-allowed; }.text-button.danger { color:#cf3f3f; }
.empty-state,.loading-state { height:220px; color:var(--text-muted); text-align:center; }
.empty-state-content { display:flex; align-items:center; justify-content:center; flex-direction:column; gap:8px; }
.empty-state strong { color:var(--text); font-size:14px; }
.loading-state { padding-top:90px; }
.pagination { display:flex; align-items:center; justify-content:flex-start; flex-wrap:wrap; gap:7px; color:var(--text-muted); font-size:11px; }
.pagination label { flex-direction:row; align-items:center; }
.table-scroll input[type="checkbox"] { height:15px; min-height:0; width:15px; min-width:0; margin:0; padding:0; }
.table-row-space { border:0; padding:0; }
.table-scroll tbody tr:nth-child(even) { background:var(--bg-app); }
.table-scroll tbody tr:hover { background:var(--surface-muted); }
.pagination select { min-width:84px; height:29px; }
.pagination .btn { min-height:29px; }
.modal-backdrop { position:fixed; inset:0; z-index:30; display:grid; place-items:center; background:rgba(15,23,42,.42); }
.edit-dialog { width:min(480px,calc(100vw - 36px)); padding:18px; border:1px solid var(--border); border-radius:12px; background:#fff; box-shadow:0 18px 48px rgba(15,23,42,.22); }
.edit-dialog header,.edit-dialog footer { display:flex; align-items:center; justify-content:space-between; gap:12px; }
.edit-dialog h2 { margin:0 0 4px; font-size:16px; }.edit-dialog header span,.edit-dialog p { color:var(--text-muted); font-size:11px; }
.close-button { border:0; background:transparent; color:var(--text-muted); font-size:24px; cursor:pointer; }
.edit-dialog label { display:flex; flex-direction:column; gap:5px; margin-top:14px; font-size:11px; color:var(--text-muted); }
.edit-dialog input { width:100%; }.edit-dialog p { margin:13px 0; }.edit-dialog footer { justify-content:flex-end; margin-top:14px; }
.material-dialog { display:flex; flex-direction:column; gap:10px; width:min(760px,calc(100vw - 36px)); max-height:min(720px,calc(100vh - 36px)); padding:18px; border:1px solid var(--border); border-radius:12px; background:#fff; box-shadow:0 18px 48px rgba(15,23,42,.22); }
.material-dialog header,.material-dialog-actions,.material-record-title,.material-meta { display:flex; align-items:center; justify-content:space-between; gap:10px; }
.material-dialog h2 { margin:0 0 4px; font-size:16px; }.material-dialog header span,.material-hint,.material-dialog-actions,.material-meta { color:var(--text-muted); font-size:11px; }
.material-hint { margin:0; line-height:1.5; }.material-dialog-actions { padding:5px 0; }.material-empty { padding:24px; color:var(--text-muted); text-align:center; }
.material-list { display:flex; flex-direction:column; gap:8px; overflow:auto; }.material-record { padding:11px; border:1px solid var(--border); border-radius:8px; }.material-record-title strong { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:12px; }.material-meta { justify-content:flex-start; flex-wrap:wrap; margin-top:7px; }.material-meta .text-button { margin-left:auto; }
.quality-pill { flex-shrink:0; padding:3px 8px; border-radius:99px; color:#64748b; background:#f1f5f9; font-size:11px; }.quality-pill.first { color:#168044; background:#e9f8ef; }.quality-pill.moved { color:#b42318; background:#fff0ef; }
@media (max-width:1100px) { .action-col { width:176px; } }
@media (max-width:920px) { .page-header { align-items:flex-start; flex-direction:column; }.header-actions { align-self:flex-end; }.toolbar-end { width:100%; justify-content:flex-end; }.action-col { width:160px; }.row-actions { gap:5px; } }
.product-list-view { width: 100%; min-width: 0; overflow: hidden; color: var(--text); gap: 8px; }
.page-header { padding: 3px 2px 6px; }
.page-header h1 { font-size: 24px; letter-spacing: -.03em; }
.card { border-radius: var(--radius); background: var(--bg-panel); box-shadow: var(--shadow-card); }
.btn { min-height: 32px; border-radius: var(--radius-control); color: var(--text); }
.btn:hover:not(:disabled) { border-color: var(--brand); color: var(--brand); background: var(--brand-soft); }
.btn.primary { background: var(--brand); border-color: var(--brand); color: #fff; }
select, input { min-height: 32px; border-radius: var(--radius-control); color: var(--text); }
.toolbar { padding: 12px 14px; }
.table-caption { flex-wrap:wrap; padding: 8px 14px; }
.toolbar { border-bottom:1px solid var(--border); }
.code-col { width:194px; }
thead { background: var(--surface-muted); }
td { border-top-color: var(--border); }
.modal-backdrop { background: rgb(29 29 31 / 40%); }
.edit-dialog, .material-dialog { border-radius: 20px; box-shadow: var(--shadow-float); }
</style>
