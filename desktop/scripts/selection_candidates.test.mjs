import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/renderer/src/utils/selection_candidates.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const moduleValue = { exports: {} }
new Function('exports', 'require', 'module', compiled)(moduleValue.exports, () => undefined, moduleValue)
const { candidateLeafCategoryId, filterCandidatesByRegistry, rankByRecommendedCategories } = moduleValue.exports

test('账号候选复用隔离榜单、热点、广场、关键词和优先类型设置', () => {
  const fingerprint = moduleValue.exports.selectionFilterFingerprint
  const base = fingerprint({})
  for (const [key, value] of Object.entries({
    rankBoard: '趋势榜', rankCarrier: '短视频', rankPeriod: '近7日', rankPriceRange: '10-50',
    rankCategoryPath: ['4'], hotSpotMinExposure: 100, hotSpotMinRelatedProducts: 20, selectionSquareEnabled: false
  })) assert.notEqual(fingerprint({ sources: { [key]: value } }), base, key)
  assert.notEqual(fingerprint({ searchKeyword: '鞋' }), base)
  assert.notEqual(fingerprint({ poolFallback: false }), base)
  assert.equal(fingerprint({ sources: { selectionSquareEnabled: true } }), base)
})

test('五分制推荐线不为百分制商家体验分额外加分', () => {
  const rows = [4.5, 4.6, 5, 77, 78, 100, null].map((experienceScore, index) => ({
    productId: String(index), dataMetrics: { experienceScore }
  }))
  const scored = moduleValue.exports.scoreUnifiedCandidatePools(new Map([[1, rows]])).get(1)
  assert.deepEqual(scored.map(row => row.businessPriorityBoost), [0, 3, 3, 0, 0, 0, 0])
})

const { scoreUnifiedCandidatePools, rankCandidatesForBatch } = moduleValue.exports
const trendRows = ['rising', 'flat', 'falling', 'unknown'].map((trendStatus, index) => ({
  productId: String(index), trendKnown: trendStatus !== 'unknown', trendStatus,
  dataMetrics: { salesAmount: 100, salesCount: 10, conversionRate: 5, views: 200, commissionRate: 12, experienceScore: 4.5 }
}))

test('同池不同账号分别采用六项和七项评分，默认沿用上升优先', () => {
  const pools = new Map([[1, trendRows], [2, trendRows], [3, trendRows]])
  const scored = scoreUnifiedCandidatePools(pools, id => ({ 1: '不限走势', 2: '上升优先' })[id])
  assert.deepEqual(scored.get(1).map(row => row.unifiedScore), [50, 50, 50, 50])
  assert.deepEqual(scored.get(2).map(row => row.unifiedScore), [57.5, 50, 42.5, 42.9])
  assert.deepEqual(scored.get(3), scored.get(2))
  assert.deepEqual(scoreUnifiedCandidatePools(pools).get(1), scored.get(2))
  for (const row of scored.get(1)) {
    assert.deepEqual([row.analysisCoverage, row.analysisMetricCount], [6, 6])
    assert.match(row.analysisReasons[0], /覆盖 6\/6 项/)
  }
  assert.match(scored.get(2)[3].analysisReasons[0], /覆盖 6\/7 项/)
})

test('复用候选时去掉旧走势依据，保留其他缺项、来源加分和实测数据', () => {
  const row = {
    ...trendRows[3], sources: ['hotSpot'], dataMetrics: { ...trendRows[3].dataMetrics, views: null },
    analysisCoverage: 5, analysisMetricCount: 7, analysisMissingMetrics: ['views', 'trend'],
    analysisReasons: ['未提供实测指标：浏览量、趋势走势', '销量 10（来源：平台列表）']
  }
  const score = candidate => scoreUnifiedCandidatePools(new Map([[1, [candidate]]]), () => '不限走势').get(1)[0]
  const result = score(row)
  assert.equal(result.unifiedScore, 46.7)
  assert.deepEqual([result.analysisCoverage, result.analysisMetricCount], [5, 6])
  assert.deepEqual(result.analysisMissingMetrics, ['views'])
  assert.ok(result.analysisReasons.includes('未提供实测指标：浏览量'))
  assert.ok(result.analysisReasons.includes('销量 10（来源：平台列表）'))
  assert.deepEqual(score(result), result)
  assert.deepEqual(row.analysisMissingMetrics, ['views', 'trend'])
  const rising = score({ ...trendRows[0], analysisReasons: ['走势上升'] })
  assert.ok(!rising.analysisReasons.some(reason => reason.includes('走势')))
  assert.equal(rising.trendStatus, 'rising')
})

test('不限走势时仅改变走势不会改变同批次的加权随机顺序及权重', () => {
  const rank = rows => rankCandidatesForBatch(
    scoreUnifiedCandidatePools(new Map([[1, rows]]), () => '不限走势').get(1), 'batch-test'
  ).map(row => [row.productId, row.batchRandomKey])
  assert.deepEqual(rank(trendRows), rank(trendRows.map(row => ({ ...row, trendKnown: false, trendStatus: 'unknown' }))))
})

const candidate = (productId, categoryId, analysisScore, poolRank = 1) => ({
  productId, leafCategoryId: categoryId, categoryIds: categoryId ? ['1', '201', categoryId] : [],
  analysisScore, poolRank, selected: false
})

test('类目推荐先比较高分商品数量，再比较平均分，并在候选序列中轮转类目', () => {
  const rows = [
    candidate('x-1', '301', 88, 1),
    candidate('x-2', '301', 72, 2),
    candidate('y-1', '302', 95, 3),
    candidate('z-1', '303', 59, 4)
  ]
  const result = rankByRecommendedCategories(rows, {}, 2)

  assert.deepEqual(result.recommendations, [
    { categoryId: '301', highScoreCount: 2, averageScore: 80 },
    { categoryId: '302', highScoreCount: 1, averageScore: 95 }
  ])
  assert.deepEqual(result.candidates.map((row) => row.productId), ['x-1', 'y-1', 'z-1', 'x-2'])
  assert.ok(result.candidates.every((row) => row.selected === true))
})

test('无 60 分候选时按 A-67 分数取前 N 个，并用已用较少的类目打破同分', () => {
  const rows = [
    candidate('g-1', '304', 55, 1),
    candidate('h-1', '305', 55, 2),
    candidate('outside-n', '304', 40, 3)
  ]
  const result = rankByRecommendedCategories(rows, { '304': 8, '305': 1 }, 2)

  assert.deepEqual(result.recommendations, [
    { categoryId: '305', highScoreCount: 1, averageScore: 55 },
    { categoryId: '304', highScoreCount: 1, averageScore: 55 }
  ])
})

// 运行界面实际的查重、重算和分配流程，仅替换外部数据入口。
async function categoryPlans(usageByAccount, { shared = true, ranks = [0, 0] } = {}) {
  const view = await readFile(new URL('../src/renderer/src/components/SelectionSettingsView.vue', import.meta.url), 'utf8')
  const filter = view.slice(view.indexOf('function filterRowsByLocalRegistry('), view.indexOf('function categoryName('))
  const batch = view.slice(view.indexOf('async function prepareBatchCandidatePlans('), view.indexOf('function reusablePreviewCandidatePlans('))
  const js = ts.transpileModule([source, filter, batch, 'export { prepareBatchCandidatePlans }'].join('\n'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
  }).outputText
  const rows = ['304', '305', '306'].map((id, index) => ({
    ...candidate('p' + id, id, 50, ranks[index]), cardIndex: index,
    dataMetrics: { ...trendRows[0].dataMetrics, commissionRate: 20, experienceScore: 4.6 }
  }))
  const targets = usageByAccount.map((_, i) => ({ id: i + 1, name: '账号' + (i + 1) }))
  const contexts = new Map(targets.map(({ id }) => [id, {
    profilePath: 'profile-' + id, settings: { selectionMode: 'category', candidateLimit: 2, trendPreference: '不限走势' }
  }]))
  let reads = 0
  const browser = {
    runBaiyingSelection: async () => ({ ok: true, candidates: rows }),
    getSelectionRegistryBatchSnapshot: async entries => {
      reads++
      return Object.fromEntries(entries.map(({ accountKey }, i) => [accountKey, {
        usedProductIds: [], accountUsedCategoryIds: ['306'], categoryUsage: usageByAccount[i], mode: 'local'
      }]))
    }
  }
  const api = {}
  const mocks = {
    window: { api: { browser } }, registryAccountKey: id => 'local:' + id, reportSelectionProgress: () => {},
    toPlainSelectionPayload: value => value, recoveryBatch: { value: null }, loadProductPublishLocks: async () => new Map(),
    matchedSelectionTitleBannedWord: () => '', runRecovery: async () => ({ rejected: {} }),
    remainingBatchPublishSlots: (_, limit) => limit, BATCH_FALLBACK_CANDIDATE_LIMIT: 50
  }
  new Function('exports', ...Object.keys(mocks), js)(api, ...Object.values(mocks))
  const plans = await api.prepareBatchCandidatePlans(targets, contexts, null, undefined, undefined, undefined,
    'category-test', false, shared ? { rows, collectorAccountIds: [1] } : undefined)
  assert.equal(reads, 1)
  return plans
}

test('共享池统一评分同分时优先少用类目，最终候选顺序一致，保留历史类目排除和商品互斥', async () => {
  const plans = await categoryPlans([{ '304': 8, '305': 1 }, { '304': 1, '305': 8 }])
  assert.deepEqual(plans.get(1).recommendedCategories.map(row => row.categoryId), ['305', '304'])
  assert.deepEqual(plans.get(1).candidates.map(row => row.productId), ['p305', 'p304'])
  assert.deepEqual(plans.get(2).recommendedCategories.map(row => row.categoryId), ['304', '305'])
  assert.equal(plans.get(2).candidates.length, 0)
})

test('非共享池预览重算同分推荐时保留登记使用次数', async () => {
  const plans = await categoryPlans([{ '304': 8, '305': 1 }], { shared: false })
  assert.deepEqual(plans.get(1).recommendedCategories.map(row => row.categoryId), ['305', '304'])
})

test('没有历史时沿用类目 ID 顺序，使用次数不覆盖更高的平均分', async () => {
  const noHistory = await categoryPlans([{}])
  assert.deepEqual(noHistory.get(1).candidates.map(row => row.productId), ['p304', 'p305'])
  const higher = await categoryPlans([{ '304': 8, '305': 1 }], { ranks: [0, 1] })
  assert.deepEqual(higher.get(1).recommendedCategories.map(row => row.averageScore), [65, 63])
  assert.deepEqual(higher.get(1).candidates.map(row => row.productId), ['p304', 'p305'])
})

test('全部低于 60 分时，批次按目标数取样后仍用历史次数打破同分', async () => {
  const plans = await categoryPlans([{ '304': 8, '305': 1 }], { ranks: [4, 4] })
  assert.deepEqual(plans.get(1).recommendedCategories.map(row => [row.categoryId, row.averageScore]),
    [['305', 57], ['304', 57]])
  assert.deepEqual(plans.get(1).candidates.map(row => row.productId), ['p305', 'p304'])
})

test('登记过滤强制排除全局重复商品、账号历史类目和缺少类目 ID 的候选', () => {
  const rows = [
    candidate('global-used', '306', 90),
    candidate('account-category-used', '307', 85),
    { ...candidate('missing-category', '', 80), leafCategoryId: '' },
    candidate('available', '308', 70)
  ]
  const result = filterCandidatesByRegistry(rows, {
    usedProductIds: ['global-used'],
    accountUsedCategoryIds: ['307'],
    categoryUsage: {}
  })

  assert.deepEqual(result.eligible.map((row) => row.productId), ['available'])
  assert.deepEqual(result.excluded.map(({ candidate: row, reason }) => [row.productId, reason]), [
    ['global-used', '商品 ID 已在全账号池登记'],
    ['account-category-used', '该账号历史或本轮已使用此末级类目'],
    ['missing-category', '品类模式下来源数据缺少三级类目 ID']
  ])
})

const sourceRow = { productId: 'a', categoryStatus: 'source_level', sourceCategoryIds: ['1'], categoryIds: [] }
const emptyRegistry = { usedProductIds: [], accountUsedCategoryIds: [] }

test('通用模式接受已核实的一至三级来源路径，不伪造商品末级类目', () => {
  const rows = [['1'], ['1', '201'], ['1', '201', '301']].map((sourceCategoryIds, index) => ({
    ...sourceRow, productId: String(index), sourceCategoryIds
  }))
  const result = filterCandidatesByRegistry(rows, emptyRegistry, 'general')
  assert.deepEqual(result.eligible, rows)
  assert.deepEqual(result.eligible.map(candidateLeafCategoryId), ['', '', ''])
  assert.equal(filterCandidatesByRegistry(rows, emptyRegistry, 'category').eligible.length, 0)
  assert.deepEqual(filterCandidatesByRegistry(rows, emptyRegistry, 'category', true).eligible, rows)
})

test('通用模式保留商品登记互斥，拒绝未确认、无效和冲突的来源类目', () => {
  const excluded = [
    { categoryStatus: 'unknown' }, { categoryStatus: 'ambiguous' }, { categoryStatus: undefined },
    { sourceCategoryIds: undefined }, { sourceCategoryIds: [] }, { sourceCategoryIds: ['0'] },
    { sourceCategoryIds: [1] }, { categoryStatus: 'known' }, { categoryIds: '1' },
    { sourceCategoryIds: ['1', '1__RC_CASCADER_SPLIT__0'] }, { sourceCategoryIds: ['1', '2', '3', '4'] },
    { categoryIds: ['2', '201', '301'] }, { categoryIds: ['1', '201', '301'], leafCategoryId: '302' },
    { categoryIds: ['1', '0'] }, { sourceCategoryIds: ['1', '201'], categoryIds: ['1', '202'] }
  ].map((fields, i) => ({ ...sourceRow, ...fields, productId: String(i) }))
  const allowed = { ...sourceRow, productId: 'ok', sourceCategoryIds: ['1', '1__RC_CASCADER_SPLIT__201'],
    categoryIds: ['1', '201', '301'], leafCategoryId: '301' }
  const result = filterCandidatesByRegistry([sourceRow, ...excluded, allowed],
    { usedProductIds: ['a'], accountUsedCategoryIds: ['301'] }, 'general')
  assert.deepEqual(result.eligible, [allowed])
  const known = { ...allowed, categoryStatus: 'known' }
  assert.deepEqual(filterCandidatesByRegistry([known], emptyRegistry, 'general').eligible, [known])
  assert.equal(result.excluded[0].reason, '商品 ID 已在全账号池登记')
  assert.ok(result.excluded.slice(1).every(item => !item.reason.includes('品类模式')))
})

test('单账号首轮和补选共用统一评分，按实际走势设置排序并排除已登记商品', async () => {
  const view = await readFile(new URL('../src/renderer/src/components/SelectionSettingsView.vue', import.meta.url), 'utf8')
  const registry = view.slice(view.indexOf('async function filterByLocalRegistry('), view.indexOf('function categoryName('))
  const calls = view.slice(view.indexOf('const refillCandidatePool = async'), view.indexOf('categoryRecommendations.value = registryFiltered.recommendations'))
  assert.match(calls, /registryRefill = await filterByLocalRegistry\(\s*targetAccountId,/)
  assert.match(calls, /registryFiltered = candidatePlan[\s\S]+?: await filterByLocalRegistry\(\s*targetAccountId,/)
  const js = ts.transpileModule(source + '\n' + registry + '\nexport { filterByLocalRegistry }', {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
  }).outputText
  const api = {}
  const browser = { getSelectionRegistrySnapshot: async key => {
    assert.equal(key, 'local:5')
    return { ...emptyRegistry, usedProductIds: ['registered'] }
  } }
  new Function('exports', 'window', 'registryAccountKey', js)(api, { api: { browser } }, id => 'local:' + id)
  const row = { ...sourceRow, ...trendRows[0], unifiedScore: 50,
    dataMetrics: { ...trendRows[0].dataMetrics, commissionRate: 20, experienceScore: 4.6 } }
  const rows = [{ ...row, productId: 'a', poolRank: 4 }, { ...row, productId: 'b', poolRank: 0 },
    { ...row, productId: 'registered' }]
  for (const [trendPreference, score] of [['不限走势', 65], ['上升优先', 72.5]]) {
    const { candidates } = await api.filterByLocalRegistry(5, rows, 3, { selectionMode: 'general', trendPreference })
    assert.deepEqual(candidates.map(item => item.productId), ['b', 'a'])
    assert.equal(candidates[0].unifiedScore, score)
    assert.equal(candidates[0].businessPriorityBoost, 15)
    assert.equal(candidates[1].businessPriorityBoost, 7)
  }
})

test('多轮补选仅追加新商品，保留稀疏索引和已选商品对应关系', () => {
  const { newRefillCandidates } = moduleValue.exports
  const row = (productId, cardIndex) => ({ productId, cardIndex })
  const saved = [row('101', 5), row('102', 1)]
  const incoming = [row(' 101 ', 0), row('103', 1), row('103', 2), row('104', 0), row(' ', 4)]
  const first = newRefillCandidates(saved, incoming)
  assert.deepEqual(first, [row('103', 6), row('104', 7)])
  const merged = [...saved, ...first]
  assert.equal(merged.find(item => item.cardIndex === 1).productId, '102')
  assert.deepEqual(newRefillCandidates(merged, incoming), [])
  assert.deepEqual(newRefillCandidates(merged, [row('105', 1)]), [row('105', 8)])
  assert.deepEqual(newRefillCandidates([], [row('106', 8)]), [row('106', 0)])
  assert.deepEqual(saved, [row('101', 5), row('102', 1)])
  assert.equal(incoming[1].cardIndex, 1)
})

test('部分、零值和冲突类目路径不能冒充三级末级类目', () => {
  assert.equal(candidateLeafCategoryId({ productId: 'a', categoryIds: ['1', '201'] }), '')
  assert.equal(candidateLeafCategoryId({ productId: 'b', categoryIds: ['1', '201', '0'] }), '')
  assert.equal(candidateLeafCategoryId({ productId: 'c', categoryIds: ['1', '201', '301'], leafCategoryId: '302' }), '')
  assert.equal(candidateLeafCategoryId({ productId: 'd', categoryIds: ['1', '201', '301'], categoryStatus: 'ambiguous' }), '')
  assert.equal(candidateLeafCategoryId({ productId: 'e', categoryIds: ['1', '201', '301'] }), '301')
})
