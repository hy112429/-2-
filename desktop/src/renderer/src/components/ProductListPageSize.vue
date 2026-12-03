<script lang="ts">
import { computed, nextTick, ref, watch, type ObjectDirective, type Ref } from 'vue'

export function parseProductListPageSize(value: string): number | null {
  const text = value.trim()
  const size = Number(text)
  return /^\d+$/.test(text) && size >= 1 && size <= 10000 ? size : null
}

export function useProductListPage<T>(source: Ref<readonly T[]>, defaultSize = 20) {
  const page = ref(1)
  const size = ref(defaultSize)
  const list = ref<HTMLElement | null>(null)
  const total = computed(() => source.value.length)
  const pages = computed(() => Math.max(1, Math.ceil(total.value / size.value)))
  const start = computed(() => (page.value - 1) * size.value)
  const items = computed(() => source.value.slice(start.value, start.value + size.value))
  const bind = computed(() => ({ page: page.value, size: size.value, total: total.value }))
  function setPage(next: number): void {
    page.value = Math.max(1, Math.min(pages.value, next))
    void nextTick(() => { if (list.value) list.value.scrollTop = 0 })
  }
  function setSize(next: number): void {
    size.value = next
    setPage(1)
  }
  watch(pages, (count) => { if (page.value > count) setPage(count) })
  return { items, start, bind, list, setPage, setSize }
}

export function useProductTableChunks<T>(source: Ref<readonly T[]>, estimatedRowHeight: number) {
  const chunkSize = 40
  const visible = ref(new Set<number>([0]))
  const heights = ref(new Map<number, number>())
  const cleanups = new WeakMap<HTMLElement, () => void>()
  const chunks = computed(() => Array.from({ length: Math.ceil(source.value.length / chunkSize) }, (_, index) => {
    const start = index * chunkSize
    const rows = source.value.slice(start, start + chunkSize)
    return { index, start, rows, height: heights.value.get(index) ?? rows.length * estimatedRowHeight }
  }))
  watch(source, () => { heights.value = new Map() })

  const vProductChunk: ObjectDirective<HTMLElement, number> = {
    mounted(element, { value: index }) {
      const scroller = element.closest<HTMLElement>('.table-scroll')
      const observer = new IntersectionObserver(([entry]) => {
        if (!entry.isIntersecting && index !== 0) {
          visible.value.delete(index)
          return
        }
        const atEnd = scroller && entry.isIntersecting && index === chunks.value.length - 1 &&
          scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2
        visible.value.add(index)
        if (atEnd) void nextTick(() => { scroller.scrollTop = scroller.scrollHeight })
      }, { root: scroller, rootMargin: '240px 0px' })
      const resize = new ResizeObserver(([entry]) => {
        if (!element.firstElementChild?.hasAttribute('aria-hidden') && entry.contentRect.height > 0) {
          heights.value.set(index, entry.contentRect.height)
        }
      })
      observer.observe(element)
      resize.observe(element)
      cleanups.set(element, () => { observer.disconnect(); resize.disconnect() })
    },
    unmounted(element, { value: index }) {
      cleanups.get(element)?.()
      if (index !== 0) visible.value.delete(index)
    }
  }
  return { chunks, visible, vProductChunk }
}
</script>

<script setup lang="ts">
const props = defineProps<{ label: string; size: number; page?: number; total?: number; disabled?: boolean; showRange?: boolean }>()
const emit = defineEmits<{ 'update:size': [value: number]; 'update:page': [value: number] }>()
const input = ref(String(props.size))
const invalid = ref(false)
const pages = computed(() => Math.max(1, Math.ceil((props.total ?? 0) / props.size)))
watch(() => props.size, (size) => { input.value = String(size); invalid.value = false })

function apply(): void {
  const size = parseProductListPageSize(input.value)
  invalid.value = size === null
  if (size === null) return
  input.value = String(size)
  emit('update:size', size)
}
</script>

<template>
  <footer class="product-list-pager" :aria-label="label + '分页'">
    <span v-if="page !== undefined && total !== undefined" class="product-list-pager-summary" aria-live="polite">
      共 {{ total }} 条<template v-if="showRange && total"> · 显示 {{ (page - 1) * size + 1 }}–{{ Math.min(page * size, total) }} 条</template> · 第 {{ page }} / {{ pages }} 页
    </span>
    <form class="product-list-pager-controls" @submit.prevent="apply">
      <small v-if="invalid" role="alert">请输入 1–10000 的整数</small>
      <label>每页 <input v-model="input" type="text" inputmode="numeric" autocomplete="off" aria-label="每页条数（1 至 10000）" :aria-invalid="invalid" :disabled="disabled" @input="invalid = false" /> 条</label>
      <button type="submit" :disabled="disabled">应用</button>
      <template v-if="page !== undefined">
        <button type="button" :disabled="disabled || page <= 1" @click="emit('update:page', page - 1)">上一页</button>
        <button type="button" :disabled="disabled || page >= pages" @click="emit('update:page', page + 1)">下一页</button>
      </template>
    </form>
  </footer>
</template>

<style>
.product-list-pager { flex:0 0 auto; display:flex; align-items:center; justify-content:flex-end; flex-wrap:wrap; gap:5px 12px; padding:4px 0; font-size:12px; color:var(--text-muted); }
.product-list-pager-summary { margin-inline-end:auto; }
.product-list-pager-controls { display:flex; align-items:center; justify-content:flex-end; flex-wrap:wrap; gap:5px; margin-inline-start:auto; }
.product-list-pager-controls label { display:inline-flex; align-items:center; gap:4px; white-space:nowrap; }
.product-list-pager-controls input,.product-list-pager-controls button { box-sizing:border-box; min-height:28px; padding:3px 7px; border:1px solid var(--border); border-radius:6px; background:var(--surface,#fff); color:var(--text); font:inherit; }
.product-list-pager-controls input { width:61px; }
.product-list-pager-controls button:disabled { opacity:.48; }
.product-list-pager-controls small { color:#b42318; }
.product-list-lazy-row { content-visibility:auto; contain-intrinsic-block-size:auto 64px; }
.product-list-scroll { min-height:0; max-height:clamp(140px, 56vh, 660px); overflow:auto; }
</style>
