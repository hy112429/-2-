<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps<{ accountId?: number }>()
const downloads = ref<MaterialDownloadProgress[]>([])
const error = ref('')
const loading = ref(true)
const expanded = ref(false)
let mounted = false
let revision = -1
let pending: MaterialDownloadUpdate[] = []
let stop: (() => void) | undefined
const labels: Record<MaterialDownloadProgress['status'], string> = {
  queued: '排队中', preparing: '准备素材', downloading: '下载中', verifying: '核验素材',
  retrying: '等待重试', completed: '下载完成', partial: '部分完成', failed: '下载失败',
  skipped: '已跳过', exhausted: '可用素材已耗尽'
}
const scopedRows = computed(() => downloads.value.filter(row => !props.accountId || row.accountId === props.accountId))
const active = (row: MaterialDownloadProgress): boolean =>
  ['queued', 'preparing', 'downloading', 'verifying', 'retrying'].includes(row.status) || Boolean(row.retryAt)
const summary = computed(() => ({
  products: scopedRows.value.length,
  active: scopedRows.value.filter(active).length,
  completed: scopedRows.value.filter(row => row.status === 'completed').length,
  files: scopedRows.value.reduce((count, row) => count + row.completedCount, 0),
  attention: scopedRows.value.filter(row => ['partial', 'failed', 'exhausted'].includes(row.status)).length
}))
const visibleRows = computed(() => [...scopedRows.value].sort((a, b) =>
  Number(active(b)) - Number(active(a)) || b.updatedAt - a.updatedAt).slice(0, expanded.value ? undefined : 5))

function applyUpdate(update: MaterialDownloadUpdate): void {
  if (!mounted) return
  if (loading.value) { pending.push(update); return }
  if (update.revision <= revision) return
  const byId = new Map(downloads.value.map(row => [row.id, row]))
  for (const id of update.removedIds) byId.delete(id)
  for (const row of update.rows) byId.set(row.id, row)
  downloads.value = [...byId.values()]
  revision = update.revision
}

async function refresh(): Promise<void> {
  if (!mounted) return
  loading.value = true
  try {
    const snapshot = await window.api.assets.downloadSnapshot()
    if (!mounted) return
    if (snapshot.revision >= revision) {
      downloads.value = snapshot.rows
      revision = snapshot.revision
    }
    error.value = ''
  } catch {
    if (mounted) error.value = '暂时无法读取下载进度，请刷新；不会重新发起下载。'
  } finally {
    if (mounted) {
      loading.value = false
      for (const update of pending) applyUpdate(update)
      pending = []
    }
  }
}

function detail(row: MaterialDownloadProgress): string {
  const parts = [`已完成 ${row.completedCount}/${row.targetCount ?? '待确定'} 条`]
  if (row.fileIndex && row.fileTotal) parts.push(`当前第 ${row.fileIndex}/${row.fileTotal} 条`)
  if (typeof row.filePercent === 'number') parts.push(`${Math.round(row.filePercent)}%`)
  if (row.retryAt) parts.push(`下次重试 ${row.retryAt.replace('T', ' ')}`)
  if (row.reason) parts.push(row.reason)
  return parts.join(' · ')
}

onMounted(() => {
  mounted = true
  stop = window.api.assets.onDownloadProgress(applyUpdate)
  void refresh()
})
onBeforeUnmount(() => { mounted = false; stop?.(); pending = [] })
</script>

<template>
  <section class="material-progress" aria-label="素材下载进度">
    <div class="material-heading">
      <strong>素材下载进度</strong>
      <button type="button" :disabled="loading" @click="refresh">{{ loading ? '读取中…' : '刷新进度' }}</button>
    </div>
    <p role="status">{{ summary.products }} 个下载任务 · 进行中 {{ summary.active }} · 完成 {{ summary.completed }} · 已下载 {{ summary.files }} 条 · 需处理 {{ summary.attention }}</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="!loading && !summary.products">本次运行暂无下载进度。已保存的千川任务请在“进度与结果”查看。</p>
    <ul v-if="visibleRows.length">
      <li v-for="row in visibleRows" :key="row.id">
        <strong>{{ row.accountName || `账号 ${row.accountId}` }} · 商品 {{ row.productId }} · {{ labels[row.status] }}</strong>
        <span>{{ row.source === 'postPublish' ? '发布后素材' : '选品素材' }} · {{ detail(row) }}</span>
      </li>
    </ul>
    <button v-if="summary.products > 5" type="button" @click="expanded = !expanded">{{ expanded ? '收起' : `展开全部 ${summary.products} 个任务` }}</button>
  </section>
</template>

<style scoped>
.material-progress { padding: 16px; margin: 16px 0; border: 1px solid var(--border); border-radius: 12px; background: var(--bg-panel); }
.material-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.material-progress p, .material-progress li span { color: var(--text-muted); font-size: 13px; line-height: 1.6; }
.material-progress ul { list-style: none; padding: 0; margin: 8px 0; }
.material-progress li { padding: 8px 0; overflow-wrap: anywhere; }
.material-progress li strong, .material-progress li span { display: block; }
.material-progress li strong { font-size: 13px; }
.material-progress button { border: 1px solid var(--border); border-radius: 8px; background: transparent; padding: 5px 10px; color: inherit; cursor: pointer; }
</style>
