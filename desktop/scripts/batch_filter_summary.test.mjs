import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'
import { parse, compileScript } from '@vue/compiler-sfc'
import { renderToString } from '@vue/server-renderer'

const componentSource = await readFile(new URL('../src/renderer/src/components/BatchFilterSummary.vue', import.meta.url), 'utf8')
const viewSource = await readFile(new URL('../src/renderer/src/components/SelectionSettingsView.vue', import.meta.url), 'utf8')
const { descriptor } = parse(componentSource)
const compiled = ts.transpileModule(compileScript(descriptor, { id: 'batch-filters', inlineTemplate: true }).content, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const module = { exports: {} }
new Function('require', 'module', 'exports', compiled)((name) => {
  assert.equal(name, 'vue', '只读展示不能访问引擎或其他运行入口')
  return vue
}, module, module.exports)

function freeze(value) {
  if (value && typeof value === 'object') { Object.values(value).forEach(freeze); Object.freeze(value) }
  return value
}
async function render(settingsSnapshot, extra = {}) {
  const batch = freeze({ batchId: 'old-batch', payload: { settingsSnapshot, ...extra },
    accounts: [{ accountId: 1, accountName: '隔离账号' }, { accountId: 2, accountName: '未开始账号' }] })
  const before = JSON.stringify(batch)
  const html = await renderToString(vue.createSSRApp(module.exports.default, { batch }))
  assert.equal(JSON.stringify(batch), before, '渲染前后快照、账号条件不变')
  return html
}

const original = {
  commissionRateRule: 'minimum',
  thresholds: { commissionRate: null, commissionRateMax: null, salesAmount: null, salesCount: null,
    conversionRate: null, views: null, experienceScore: null },
  filters: { delivery: {}, product: {}, features: [] },
  sources: { hotSpotEnabled: true, allianceRankEnabled: true, selectionSquareEnabled: true },
  excludedCategorySelection: { level1: [], level2: [], level3: [] }
}
const current = {
  ...original,
  thresholds: { ...original.thresholds, commissionRate: 10, commissionRateMax: 50 },
  filters: { delivery: { '月销': '≥500', '浏览量': '≥500' },
    product: { '商家体验分': '80分以上', '流量助推': ['自动投千川', '商家投千川'] }, features: ['品牌'] },
  sourceScopedFilters: true, trendPreference: '上升优先',
  selectionMode: 'category', categoryMode: 'manual',
  categorySelection: { level1: ['food'], level2: [], level3: [] },
  excludedCategorySelection: { level1: ['home'], level2: ['food__RC_CASCADER_SPLIT__frozen'], level3: ['unknown'] },
  categoryTree: [{ id: 'home', name: '智能家居', children: [] },
    { id: 'food', name: '食品饮料', children: [{ id: 'frozen', name: '冷冻食品', children: [] }] }],
  sources: { ...original.sources, rankBoard: '爆款榜', rankPeriod: '昨日', rankCarrier: '短视频',
    rankPriceRange: '10-50', rankCategoryPath: ['食品饮料'], hotSpotMinExposure: 2000, hotSpotMinRelatedProducts: 8 },
  bannedWords: ['隔离屏蔽词'], poolPriority: ['流量扶持'], poolFallback: false
}

test('旧批次未设条件与新默认条件明确分开，不用新默认值填充旧快照', async () => {
  const oldHtml = await render(original)
  assert.match(oldHtml, /最低佣金率<\/dt><dd>未设置/)
  assert.match(oldHtml, /商品信息筛选<\/dt><dd>未设置/)
  assert.doesNotMatch(oldHtml, /80分以上|10%|50%|≥500/)
  const newHtml = await render(current)
  for (const expected of ['10%', '50%', '≥500', '80分以上', '自动投千川', '商家投千川']) assert.ok(newHtml.includes(expected), expected)
})

test('各来源、类目排除、标题、走势和平台筛选逐项展示原值', async () => {
  const html = await render(current)
  for (const expected of ['爆款榜', '昨日', '短视频', '10-50', '2000', '热点关联商品数下限', '>8<',
    '按来源分别执行', '智能家居', '食品饮料 / 冷冻食品', 'ID unknown', '品牌', '上升优先',
    '隔离屏蔽词', '流量扶持', '选品池不足时补选</dt><dd>否']) assert.ok(html.includes(expected), expected)
})

test('缺失与明确未设置分开显示，不声称旧记录没有限制或已达标', async () => {
  for (const value of [undefined, null, 'bad', []]) {
    const html = await render(value)
    assert.match(html, /此旧批次未保存筛选条件，无法确认/)
    assert.doesNotMatch(html, /最低佣金率<\/dt>/)
  }
  assert.match(await render({}), /最低佣金率<\/dt><dd>未保存，无法确认/)
  assert.match(await render({ excludedCategorySelection: { level1: [] } }), /记录不完整，无法确认/)
})

test('账号实际条件来自本批账号上下文，缺失时不反推当前默认设置', async () => {
  const html = await render(original, { accountContexts: { 1: { settings: current } } })
  const [pool, account] = html.split('账号 隔离账号')
  assert.doesNotMatch(pool, /80分以上/)
  assert.match(account, /80分以上/)
  assert.match(account, /未保存该账号的生效条件，无法确认/)
})

test('旧版佣金上限不误标最低佣金率；零值保留', async () => {
  const legacy = await render({ thresholds: { commissionRate: 20 } })
  assert.match(legacy, /佣金率（旧口径上限）/)
  assert.match(legacy, /≤20%/)
  assert.doesNotMatch(legacy, /最低佣金率<\/dt>/)
  const zero = await render({ ...original, thresholds: { commissionRate: 0, views: 0 } })
  assert.match(zero, /最低佣金率<\/dt><dd>0%/)
  assert.match(zero, /浏览量下限<\/dt><dd>0/)
})

test('展示转义文本且不包含路径、凭证或操作控件', async () => {
  const html = await render({ ...current, bannedWords: ['<script>bad()</script>'],
    profilePath: 'private-path', token: 'private-token' })
  assert.match(html, /&lt;script&gt;/)
  assert.doesNotMatch(html, /<script>|private-path|private-token|<input|<button|<select/)
  assert.doesNotMatch(componentSource, /window\.api|runEngine|localStorage|emit\(/)
})

test('候选列表和设置窗口均读取原批次，编辑与保存提示说明新旧范围', () => {
  assert.equal((viewSource.match(/<BatchFilterSummary v-if="recoveryBatch" :batch="recoveryBatch" \/>/g) ?? []).length, 2)
  assert.match(viewSource, /这里是当前编辑内容，修改后须保存，用于新批次/)
  assert.match(viewSource, /已有批次续跑沿用本批保存的条件/)
  assert.match(viewSource, /保存用于新批次；已有批次沿用本批保存条件/)
  assert.match(viewSource, /已有批次继续使用本批保存的条件，候选商品不会重新核验/)
})
