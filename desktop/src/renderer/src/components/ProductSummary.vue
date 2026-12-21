<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { notifyGlobal } from '../utils/notifications'

const props = withDefaults(defineProps<{
  productId: string
  title?: string | null
  coverUrl?: string | null
  accountName?: string
  source?: string
  metrics?: Array<{ label: string; value: unknown; format?: 'price' | 'percent' }>
  compact?: boolean
  details?: boolean
}>(), { metrics: () => [], compact: false, details: false })
const emit = defineEmits<{ (event: 'details', value: MouseEvent): void }>()
const imageFailed = ref(false)
const displayTitle = computed(() => props.title?.trim() || '商品名称未采集')
watch(() => props.coverUrl, () => { imageFailed.value = false })

function metricText(metric: typeof props.metrics[number]): string {
  const value = metric.value
  if ((typeof value !== 'number' && typeof value !== 'string') || String(value).trim() === '') return '未采集'
  const numeric = Number(value)
  if (!Number.isFinite(numeric)) return '未采集'
  if (metric.format === 'price') return `¥${numeric.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
  const text = numeric.toLocaleString('zh-CN', { maximumFractionDigits: 20 })
  return metric.format === 'percent' ? `${text}%` : text
}

async function copyProductId(): Promise<void> {
  try {
    await navigator.clipboard.writeText(props.productId)
    notifyGlobal('商品 ID 已复制', 'success')
  } catch {
    notifyGlobal('商品 ID 复制失败，请选中 ID 手动复制', 'error')
  }
}
</script>

<template>
  <div class="product-summary" :class="{ 'product-summary--compact': compact }">
    <div class="product-summary-cover">
      <img v-if="coverUrl && !imageFailed" :key="coverUrl" :src="coverUrl" :alt="displayTitle"
        loading="lazy" decoding="async" @error="imageFailed = true">
      <span v-else>{{ imageFailed ? '图片不可用' : '暂无图片' }}</span>
    </div>
    <div class="product-summary-info">
      <button v-if="details" class="product-summary-title" type="button" :title="displayTitle"
        :aria-label="`查看商品详情：${displayTitle}`" @click="emit('details', $event)">{{ displayTitle }}</button>
      <details v-else-if="title?.trim()" class="product-summary-name">
        <summary :title="displayTitle" :aria-label="`展开或收起完整商品名称：${displayTitle}`">
          <span class="product-summary-title">{{ displayTitle }}</span>
        </summary>
      </details>
      <strong v-else class="product-summary-title">{{ displayTitle }}</strong>
      <div v-if="accountName || source" class="product-summary-meta">
        <span v-if="accountName" :title="accountName">{{ accountName }}</span>
        <span v-if="source" :title="source">{{ source }}</span>
      </div>
      <div class="product-summary-id">
        <span>商品 ID {{ productId || '未记录' }}</span>
        <button type="button" :aria-label="`复制商品 ID ${productId}`" :disabled="!productId" @click.stop="copyProductId">复制 ID</button>
      </div>
      <dl v-if="metrics.length" class="product-summary-metrics">
        <div v-for="metric in metrics" :key="metric.label">
          <dt>{{ metric.label }}</dt><dd :class="{ missing: metricText(metric) === '未采集' }" :title="metricText(metric)">{{ metricText(metric) }}</dd>
        </div>
      </dl>
      <slot />
    </div>
  </div>
</template>

<style scoped>
.product-summary { display: flex; gap: 10px; min-width: 0; width: 100%; color: var(--text); }
.product-summary-cover { display: grid; place-items: center; flex: 0 0 52px; width: 52px; height: 52px; overflow: hidden; border: 1px solid var(--border); border-radius: var(--radius-control); background: var(--bg-app); color: var(--text-muted); font-size: 10px; }
.product-summary-cover img { width: 100%; height: 100%; object-fit: contain; }
.product-summary-info { display: flex; flex-direction: column; gap: 4px; flex: 1; min-width: 0; }
.product-summary-title { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; margin: 0; padding: 0; border: 0; background: transparent; color: var(--text); font: inherit; font-size: 13px; font-weight: 600; line-height: 17px; text-align: left; overflow-wrap: anywhere; }
button.product-summary-title, summary { cursor: pointer; }
button.product-summary-title:hover { color: var(--brand); }
summary { display: flex; align-items: baseline; gap: 6px; list-style: none; }
summary .product-summary-title { flex: 1; }
summary::after { content: '展开名称'; flex: 0 0 auto; color: var(--brand); font-size: 10px; font-weight: 400; }
.product-summary-name[open] summary::after { content: '收起名称'; }
summary::-webkit-details-marker { display: none; }
.product-summary-name[open] .product-summary-title { display: block; }
.product-summary-meta { display: flex; gap: 10px; min-width: 0; font-size: 11px; line-height: 15px; color: var(--text-muted); }
.product-summary-meta span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.product-summary-id { display: flex; align-items: center; gap: 6px; min-height: 20px; font-size: 11px; line-height: 16px; color: var(--text-muted); }
.product-summary-id span { min-width: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; user-select: text; }
.product-summary-id button { flex: 0 0 auto; padding: 1px 5px; border: 1px solid var(--border); border-radius: var(--radius-control); background: var(--bg-panel); color: var(--brand); font: inherit; font-size: 11px; line-height: 16px; cursor: pointer; }
.product-summary-id button:disabled { opacity: .5; cursor: default; }
.product-summary-metrics { display: flex; flex-wrap: wrap; gap: 4px 16px; margin: 0; font-size: 12px; line-height: 17px; }
.product-summary-metrics > div { display: flex; gap: 5px; min-width: 0; }
dt, .missing { color: var(--text-muted); }
dd { min-width: 0; margin: 0; font-weight: 500; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
button:focus-visible, summary:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
.product-summary--compact { box-sizing: border-box; padding: 6px 2px; }
.product-summary--compact .product-summary-info { gap: 3px; }
.product-summary--compact .product-summary-metrics { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); max-width: 380px; gap: 2px 12px; font-size: 11px; line-height: 16px; }
.product-summary--compact dd { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
@media (max-width: 680px) {
  .product-summary-cover { flex-basis: 40px; width: 40px; height: 40px; }
  .product-summary { gap: 7px; }
}
</style>
