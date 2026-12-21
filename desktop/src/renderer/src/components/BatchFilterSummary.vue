<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{
  batch: {
    batchId: string
    payload: Record<string, unknown>
    accounts: Array<{ accountId: number; accountName: string }>
  }
}>()

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function describe(value: unknown): string {
  if (value === undefined) return '未保存，无法确认'
  if (value === null || value === '') return '未设置'
  if (Array.isArray(value)) return value.length ? value.map(describe).join('、') : '未设置'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'object') {
    const entries = Object.entries(record(value))
    return entries.length ? entries.map(([key, item]) => `${key}：${describe(item)}`).join('；') : '未设置'
  }
  return String(value)
}

function conditions(value: unknown): Array<{ label: string; value: string }> | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const settings = record(value)
  const thresholds = record(settings.thresholds)
  const filters = record(settings.filters)
  const sources = record(settings.sources)
  const rows: Array<{ label: string; value: string }> = []
  const add = (label: string, item: unknown): void => { rows.push({ label, value: describe(item) }) }

  const paths: Array<{ ids: string[]; names: string[] }> = []
  function visit(nodes: unknown, ids: string[] = [], names: string[] = []): void {
    if (!Array.isArray(nodes)) return
    for (const item of nodes) {
      const node = record(item)
      const path = { ids: [...ids, String(node.id)], names: [...names, String(node.name ?? node.id)] }
      paths.push(path)
      visit(node.children, path.ids, path.names)
    }
  }
  visit(settings.categoryTree)
  function categories(value: unknown): string {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return '未保存，无法确认'
    const selection = record(value)
    const labels: string[] = []
    for (const [index, key] of ['level1', 'level2', 'level3'].entries()) {
      if (!Array.isArray(selection[key])) return '记录不完整，无法确认'
      for (const id of selection[key] as unknown[]) {
        const parts = String(id).split('__RC_CASCADER_SPLIT__')
        const matches = paths.filter((path) => path.ids.length === index + 1 &&
          path.ids.slice(-parts.length).join('/') === parts.join('/'))
        labels.push(matches.length === 1 ? matches[0].names.join(' / ') : `ID ${String(id)}`)
      }
    }
    return labels.length ? labels.join('；') : '未设置'
  }

  const legacyCommission = thresholds.commissionRate != null && settings.commissionRateRule !== 'minimum'
  if (legacyCommission) {
    add('佣金率（旧口径上限）', `≤${thresholds.commissionRate}%；不能作为最低佣金率`)
  } else {
    add('最低佣金率', thresholds.commissionRate == null ? thresholds.commissionRate : `${thresholds.commissionRate}%`)
    add('最高佣金率', thresholds.commissionRateMax == null ? thresholds.commissionRateMax : `${thresholds.commissionRateMax}%`)
  }
  for (const [key, label] of Object.entries({ salesAmount: '销售额下限', salesCount: '销量下限',
    conversionRate: '转化率下限（%）', views: '浏览量下限', experienceScore: '商家体验分下限' })) {
    add(label, thresholds[key])
  }
  add('带货情况筛选', filters.delivery)
  add('商品信息筛选', filters.product)
  add('特色货品', filters.features)
  add('走势偏好', settings.trendPreference)
  for (const [key, label] of Object.entries({ hotSpot: '热点趋势', allianceRank: '联盟榜单', selectionSquare: '选品广场' })) {
    add(`来源 · ${label}`, sources[`${key}Enabled`])
  }
  add('来源筛选口径', settings.sourceScopedFilters === undefined ? undefined
    : settings.sourceScopedFilters ? '按来源分别执行' : '旧口径')
  for (const [key, label] of Object.entries({ rankBoard: '榜单类型', rankPeriod: '榜单周期',
    rankCarrier: '榜单载体', rankPriceRange: '榜单售价', rankCategoryPath: '榜单类目路径',
    hotSpotMinExposure: '热点曝光量下限', hotSpotMinRelatedProducts: '热点关联商品数下限' })) {
    add(label, sources[key])
  }
  add('选品模式', settings.selectionMode === 'general' ? '通用数据模式' : settings.selectionMode === 'category' ? '品类模式' : undefined)
  add('类目选择方式', settings.categoryMode === 'manual' ? '手动选择' : settings.categoryMode === 'auto' ? '自动推荐' : undefined)
  add('已选类目（手动品类模式使用）', categories(settings.categorySelection))
  add('排除类目', categories(settings.excludedCategorySelection))
  add('标题屏蔽词', settings.bannedWords)
  add('优先选品池', settings.poolPriority)
  add('选品池不足时补选', settings.poolFallback)
  return rows
}

const poolConditions = computed(() => conditions(props.batch.payload.settingsSnapshot))
const accountConditions = computed(() => {
  const contexts = record(props.batch.payload.accountContexts)
  return props.batch.accounts.map((account) => ({
    ...account,
    rows: conditions(record(contexts[String(account.accountId)]).settings)
  }))
})
</script>

<template>
  <details class="batch-filter-summary">
    <summary>本批实际筛选条件（只读）</summary>
    <div class="batch-filter-summary-body">
      <p class="hint">批次 {{ batch.batchId }}。以下来自本批保存的条件，不随默认设置修改；条件已保存不代表商品已核验通过。来源参数仅在该来源启用时使用。</p>
      <strong>共享候选池条件</strong>
      <p v-if="!poolConditions" class="warning">此旧批次未保存筛选条件，无法确认；不会用当前默认设置补齐。</p>
      <dl v-else>
        <template v-for="row in poolConditions" :key="row.label"><dt>{{ row.label }}</dt><dd>{{ row.value }}</dd></template>
      </dl>
      <details v-for="account in accountConditions" :key="account.accountId">
        <summary>账号 {{ account.accountName }}（ID {{ account.accountId }}）的本批生效条件</summary>
        <p v-if="!account.rows" class="hint">未保存该账号的生效条件，无法确认；不能用当前账号设置反推。</p>
        <dl v-else>
          <template v-for="row in account.rows" :key="row.label"><dt>{{ row.label }}</dt><dd>{{ row.value }}</dd></template>
        </dl>
      </details>
    </div>
  </details>
</template>

<style scoped>
.batch-filter-summary { min-width: 0; color: var(--text); }
summary { cursor: pointer; font-weight: 600; }
.batch-filter-summary-body { max-height: 240px; overflow: auto; padding: 6px 0; }
.batch-filter-summary-body > details { margin-top: 10px; }
dl { display: grid; grid-template-columns: minmax(100px, 190px) minmax(0, 1fr); gap: 5px 12px; font-size: 13px; }
dt { color: var(--text-muted); }
dd { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
