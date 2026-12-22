import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/renderer/src/utils/selection_batch.ts', import.meta.url), 'utf8')
const settingsViewSource = await readFile(new URL('../src/renderer/src/components/SelectionSettingsView.vue', import.meta.url), 'utf8')

test('资源恢复成功后只接回原批次账号，忙碌暂停登录及检查点变化不误续', async () => {
  const start = settingsViewSource.indexOf('async function resumeResourceWaitingSelection()')
  const end = settingsViewSource.indexOf('\nfunction scheduleSelectionRefill(', start)
  assert.ok(start >= 0 && end > start)
  const compiled = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  for (const mode of ['ready','busy','paused','login','changed','ended','unknown','deleted','async_pause']) {
    let starts = 0
    const waiting = {batchId:'batch',accountId:1,ready:true}
    const map = new Map([[7,waiting]])
    const batch = {batchId:'batch',state:mode==='ended'?'completed':'needs_retry',accounts:[{
      accountId:1,state:'needs_retry',error:mode==='unknown'?'CREATOR_FRESH_SUBMISSION_UNCERTAIN：':'BROWSER_PAGE_LIMIT：等待',
      completed:mode==='deleted'?[]:[{publishQueueTaskId:7}]}]}
    const busy={value:mode==='busy'},pause={value:mode==='paused'}
    const fixture={busy,selectionViewUnmounted:false,props:{dialogOnly:false},manualPausePending:()=>pause.value,
      loginPreflight:{value:mode==='login'},resourceRecoveryQueues:map,
      runRecovery:async()=>{if(mode==='async_pause')pause.value=true;return {batch}},
      sessionSelectionBatchId:'batch',recoveryBatch:{value:{batchId:mode==='changed'?'other':'batch'}},
      batchIsManuallyPaused:()=>false,freshPublishRecoveryBlock:()=>'',
      recoverySelectionBatchId:{value:null},recoverySelectedAccountIds:{value:[]},notice:{value:''},
      startSelection:async()=>{starts++}}
    const keys=Object.keys(fixture)
    const run = new Function(...keys,`let automaticRefillBatchId=null,automaticRefillAccountId=null;${compiled};return resumeResourceWaitingSelection`)(...keys.map(k=>fixture[k]))
    await run();await run()
    assert.equal(starts,mode==='ready'?1:0,mode)
    if(mode==='ready')assert.deepEqual(fixture.recoverySelectedAccountIds.value,[1])
  }
})
test('候选池完整目标达成后只通过原入口自动启动一次', async () => {
  const start = settingsViewSource.indexOf('  if (preparingPool && started &&')
  const end = settingsViewSource.indexOf('\n  return started', start)
  assert.ok(start >= 0 && end > start)
  const transition = ts.transpileModule(`async function transition() { ${settingsViewSource.slice(start, end)} }`, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const keys = ['preparingPool', 'started', 'manualPausePending', 'selectionViewUnmounted', 'busy',
    'loginPreflight', 'error', 'selectionWorkflowMode', 'recoveryBatch', 'sessionSelectionBatchId',
    'batchIsManuallyPaused', 'candidatePoolRateLimitDeadline', 'eligibleBatchPoolRows',
    'requiresManualAccountRecovery', 'recoverySelectionBatchId', 'recoverySelectedAccountIds',
    'clearCandidatePoolResumeTimer', 'startSelection']
  for (const scenario of ['full', 'partial', 'paused', 'login', 'changed', 'cooldown', 'blocked', 'completed']) {
    let starts = 0
    let harness
    const pool = { target: 10, sourceState: { autoResumeAllowed: scenario !== 'blocked' } }
    const workflow = { value: 'pool' }
    const accountIds = { value: [] }
    const fixture = {
      preparingPool: true, started: true, manualPausePending: () => scenario === 'paused',
      selectionViewUnmounted: false, busy: { value: false },
      loginPreflight: { value: scenario === 'login' }, error: { value: '' }, selectionWorkflowMode: workflow,
      recoveryBatch: { value: { batchId: scenario === 'changed' ? 'other' : 'batch', state: 'needs_retry',
        payload: { candidatePool: pool }, accounts: [{ accountId: 1,
          state: scenario === 'completed' ? 'completed' : 'queued' }] } },
      sessionSelectionBatchId: 'batch', batchIsManuallyPaused: () => false,
      candidatePoolRateLimitDeadline: () => scenario === 'cooldown' ? Date.now() + 60_000 : 0,
      eligibleBatchPoolRows: () => Array(scenario === 'partial' ? 8 : 10).fill({}),
      requiresManualAccountRecovery: () => false, recoverySelectionBatchId: { value: null },
      recoverySelectedAccountIds: accountIds, clearCandidatePoolResumeTimer: () => {},
      startSelection: async () => {
        starts += 1
        assert.equal(workflow.value, 'selection')
        assert.equal(harness.marker(), 'batch')
      }
    }
    harness = new Function(...keys,
      `let automaticPoolResumeBatchId = null; ${transition}\nreturn { run: transition, marker: () => automaticPoolResumeBatchId }`
    )(...keys.map((key) => fixture[key]))
    await harness.run()
    assert.equal(harness.marker(), null)
    assert.equal(starts, scenario === 'full' ? 1 : 0, scenario)
    if (scenario === 'full') assert.deepEqual(accountIds.value, [1])
  }
})

test('满池自动交接接受原检查点并跳过当前页面设置刷新', async () => {
  const guardStart = settingsViewSource.indexOf('    if (requestedPoolResumeBatchId) {')
  const guardEnd = settingsViewSource.indexOf('    const resumingExistingBatch', guardStart)
  const refreshStart = settingsViewSource.indexOf('      const refreshableStage =', guardEnd)
  const refreshEnd = settingsViewSource.indexOf('      let refreshableUpdate:', refreshStart)
  assert.ok(guardStart >= 0 && guardEnd > guardStart && refreshStart > guardEnd && refreshEnd > refreshStart)
  const emitted = ts.transpileModule(`async function resume() {
    ${settingsViewSource.slice(guardStart, guardEnd)}
    ${settingsViewSource.slice(refreshStart, refreshEnd)}
    if (refreshableStage) throw new Error('不应刷新已有候选池的设置');
    return batch.payload.settingsSnapshot;
  }`, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const keys = ['requestedPoolResumeBatchId', 'requestedRefillBatchId', 'batch', 'selectionWorkflowMode',
    'candidatePoolRateLimitDeadline', 'eligibleBatchPoolRows', 'batchIsManuallyPaused',
    'hasStaleReadyPoolAccount', 'recoveryBatch', 'notice', 'pendingAccounts', 'hasStartedSelectionConsumer']
  for (const scenario of ['full', 'partial', 'cooldown', 'blocked', 'paused', 'changed', 'ended']) {
    const snapshot = { candidatePoolTarget: 300, filters: { commission: 10 } }
    const batch = { batchId: scenario === 'changed' ? 'other' : 'batch',
      state: scenario === 'ended' ? 'abandoned' : 'needs_retry',
      payload: { settingsSnapshot: snapshot, candidatePool: { status: 'ready', target: 300,
        sourceState: { autoResumeAllowed: scenario !== 'blocked' } } },
      accounts: [{ stage: 'queued', state: 'queued' }] }
    const recovery = { value: null }
    const args = ['batch', null, batch, { value: 'selection' },
      () => scenario === 'cooldown' ? Date.now() + 60_000 : 0,
      () => Array(scenario === 'partial' ? 299 : 300), () => scenario === 'paused',
      () => false, recovery, { value: '' }, batch.accounts, () => false]
    const resume = new Function(...keys, `${emitted}\nreturn resume`)(...args)
    const result = await resume()
    if (scenario === 'full') {
      assert.equal(result, snapshot)
      assert.equal(recovery.value, batch)
    } else assert.equal(result, undefined, scenario)
  }
})
test('取消口播模型后选品不再探测模型或维持模型轮询', () => {
  assert.ok(!settingsViewSource.includes('localSpeechModelStillRequired'))
  assert.ok(!settingsViewSource.includes('originalSpeechTasksStillWaiting'))
  assert.ok(!settingsViewSource.includes('--check-publish-model'))
  assert.ok(!settingsViewSource.includes('publishSpeechModelWaiting = true'))
  assert.ok(settingsViewSource.includes('publishSpeechModelWaiting: false'))
  assert.ok(settingsViewSource.includes('refillWaitingForSpeechModel: false'))
})
const errorUxSource = await readFile(new URL('../src/renderer/src/utils/selection_error_ux.ts', import.meta.url), 'utf8')
const errorUxCompiled = ts.transpileModule(errorUxSource, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const errorUxModule = { exports: {} }
new Function('exports', 'require', 'module', errorUxCompiled)(errorUxModule.exports, () => undefined, errorUxModule)
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const moduleValue = { exports: {} }
new Function('exports', 'require', 'module', compiled)(
  moduleValue.exports,
  (specifier) => specifier === './selection_error_ux' ? errorUxModule.exports : undefined,
  moduleValue
)
const {
  runSequentialSelectionBatch,
  createSingleFlight,
  selectCandidateIdsForAccount,
  findAccountResourcePathConflicts,
  getSelectionErrorRecoveryState,
  getSelectionBatchFinalState,
  isUnconfirmedLoginFalseNegative,
  retryUnconfirmedLoginCheck,
  canAutoResumeSelection,
  scheduleAutoResumeSelection,
  evaluateSelectionCooldownResume,
  compareRecoverySettings,
  getSelectionRecoveryMode,
  filterPendingRecoveryAccounts,
  applyVisibleCategorySelection,
  buildSelectionCategoryPlan,
  resolveRecoveryCategorySelection
} = moduleValue.exports

test('有效候选缓存直接返回，修改筛选、游标或账号待复核时读取来源', async () => {
  const start = settingsViewSource.indexOf('async function readBatchCandidateList(')
  const end = settingsViewSource.indexOf('async function collectBatchCandidatePoolByQuota(', start)
  assert.ok(start >= 0 && end > start)
  const emitted = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const entries = new Map()
  let browserCalls = 0
  let liveReads = 0
  const read = new Function('stableJson', 'runRecovery', 'window', 'reportSelectionProgress',
    'candidatePoolNextReadAt', 'candidatePoolLastReadFinishedAt', 'CANDIDATE_POOL_READ_INTERVAL_MS',
    'manualPausePending', 'selectionViewUnmounted',
    emitted + '\nreturn readBatchCandidateList')(
    JSON.stringify,
    async (_args, query) => {
      if (query.preview) entries.set(query.key, { ...query.preview, listCacheHit: true })
      return { preview: entries.get(query.key) }
    },
    { api: { browser: { runBaiyingSelection: async () => {
      browserCalls++
      return { ok: true, listCacheEligible: true, warnings: ['正常的采集统计'] }
    } } } },
    () => {}, { value: null }, 0, 0, () => false, false
  )
  const params = { accountId: 11, profileKey: 'a', profilePath: 'profile-a', settings: { offset: 1, keyword: '家居' } }
  const run = (value, mayUseCache = true) => read('batch', 'selectionSquare', 0, value, mayUseCache, () => { liveReads++ })
  assert.equal((await run(params)).listCacheHit, undefined)
  assert.equal((await run(params)).listCacheHit, true)
  assert.equal(browserCalls, 1)
  await run({ ...params, settings: { ...params.settings, offset: 2 } })
  await run({ ...params, settings: { ...params.settings, keyword: '运动' } })
  await run(params, false)
  assert.equal(browserCalls, 4)
  assert.equal(liveReads, 4)
})

test('配额与总量续采保留各类目滚动位置，核验未读完时不提前推进', () => {
  const helperStart = settingsViewSource.indexOf('function updateCandidateSourceScrollPositions(')
  const helperEnd = settingsViewSource.indexOf('async function readBatchCandidateList(', helperStart)
  const helper = settingsViewSource.slice(helperStart, helperEnd)
  const quotaStart = settingsViewSource.indexOf('            if (!verification?.hasMore && sourceResult)')
  const quotaEnd = settingsViewSource.indexOf('            if (!verification?.hasMore && sourceResult?.scrollPosition', quotaStart)
  const totalStart = settingsViewSource.indexOf('          if (!verification?.hasMore) updateCandidateSourceScrollPositions(')
  const totalEnd = settingsViewSource.indexOf('          const sourceSummary', totalStart)
  assert.ok(helperStart >= 0 && quotaStart > helperEnd && quotaEnd > quotaStart && totalStart > quotaEnd)
  for (const [kind, body] of [['quota', settingsViewSource.slice(quotaStart, quotaEnd)],
    ['total', settingsViewSource.slice(totalStart, totalEnd)]]) {
    const emitted = ts.transpileModule(helper + '\nfunction apply() {' + body + '}', {
      compilerOptions: { target: ts.ScriptTarget.ES2022 }
    }).outputText
    const collector = { tabOffsets: {}, scrollPositions: { 'selectionSquare:1/101': 400, sourceCursor: 2 } }
    const verification = { hasMore: true }
    const result = { sourceKey: 'selectionSquare', scrollPosition: 900,
      scrollPositions: { 'selectionSquare:1/102': 900 } }
    const apply = new Function('collectorState', 'verification', 'sourceResult', 'results',
      emitted + '\nreturn apply')(collector, verification, result, [result])
    apply()
    assert.equal(collector.scrollPositions['selectionSquare:1/102'], undefined, kind)
    verification.hasMore = false
    apply()
    assert.equal(collector.scrollPositions['selectionSquare:1/101'], 400, kind)
    assert.equal(collector.scrollPositions['selectionSquare:1/102'], 900, kind)
    assert.equal(collector.scrollPositions.sourceCursor, 2, kind)
    result.scrollPosition = 1300
    result.scrollPositions['selectionSquare:1/102'] = 1300
    apply()
    assert.equal(collector.scrollPositions.selectionSquare, 1300, kind)
    assert.equal(collector.scrollPositions['selectionSquare:1/102'], 1300, kind)
    result.scrollPositions['selectionSquare:1/101'] = NaN
    result.scrollPosition = -1
    apply()
    assert.equal(collector.scrollPositions['selectionSquare:1/101'], 400, kind)
    assert.equal(collector.scrollPositions.selectionSquare, 1300, kind)
  }
})

test('配额采集传递已保存类目滚动位置，并兼容只有旧数值游标的检查点', () => {
  const start = settingsViewSource.indexOf('                _candidatePoolScrollPosition: state.scrollPosition ?? 0,')
  const end = settingsViewSource.indexOf('                _candidatePoolPreferredProductIds:', start)
  assert.ok(start >= 0 && end > start)
  const build = new Function('state', 'collectorState', 'rule',
    'return ({' + settingsViewSource.slice(start, end) + '})')
  const state = { scrollPosition: 800 }
  const collector = { scrollPositions: { 'selectionSquare:1/101': 400, 'selectionSquare:1/102': 900 } }
  const payload = build(state, collector, { sourceKey: 'selectionSquare' })
  assert.deepEqual(payload._candidatePoolScrollPositions, {
    'selectionSquare:1/101': 400, 'selectionSquare:1/102': 900, selectionSquare: 800
  })
  assert.deepEqual(build(state, {}, { sourceKey: 'selectionSquare' })._candidatePoolScrollPositions,
    { selectionSquare: 800 })
  assert.equal(state.scrollPosition, 800)
})

test('慢速采集失败后仍间隔10秒，暂停等待不会发出下一次列表请求', async () => {
  const start = settingsViewSource.indexOf('async function readBatchCandidateList(')
  const end = settingsViewSource.indexOf('async function collectBatchCandidatePoolByQuota(', start)
  const emitted = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  let now = 100_000
  let paused = false
  const calls = []
  const deadlines = { value: null }
  const window = { setTimeout: (callback, ms) => { now += ms; callback() }, api: { browser: {
    runBaiyingSelection: async (params) => {
      calls.push({ at: now, params })
      if (calls.length === 1) throw new Error('普通列表超时')
      return { ok: true }
    }
  } } }
  const read = new Function('stableJson', 'runRecovery', 'window', 'reportSelectionProgress',
    'candidatePoolNextReadAt', 'candidatePoolLastReadFinishedAt', 'CANDIDATE_POOL_READ_INTERVAL_MS',
    'manualPausePending', 'selectionViewUnmounted', 'Date', emitted + '\nreturn readBatchCandidateList')(
    JSON.stringify, async () => null, window, () => {}, deadlines, 0, Number(settingsViewSource.match(/const CANDIDATE_POOL_READ_INTERVAL_MS = ([\d_]+)/)[1].replaceAll("_", "")),
    () => paused, false, { now: () => now }
  )
  const params = { accountId: 11, settings: { _candidateListVerificationLimit: 90 } }
  const run = () => read('batch', 'hotSpot', 0, params, false, () => {})
  await assert.rejects(run, /普通列表超时/)
  await run()
  assert.equal(calls[1].at - calls[0].at, 10_000)
  assert.equal(calls[1].params.settings._candidateListVerificationLimit, 30)
  assert.equal(calls[1].params.settings._candidatePoolScrollSteps, 1)
  assert.equal(calls[1].params.settings._candidatePoolSlowCollection, true)
  paused = true
  await assert.rejects(run, /已暂停候选池采集/)
  assert.equal(calls.length, 2)
  assert.equal(deadlines.value, null)
})

test('选品入口候选不足只保存等待，不发起采集；已有池达标才放行消费', async () => {
  const start = settingsViewSource.indexOf('    const ensureConsumerPoolReady = async')
  const end = settingsViewSource.indexOf('    const firstSelectionPassFinished', start)
  const emitted = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  let available = 1
  let admitted = 0
  const batch = { batchId: 'batch', payload: { candidatePool: { target: 10, rows: [] } } }
  const recoveryBatch = { value: batch }
  const notice = { value: '' }
  const names = ['recoveryBatch', 'candidatePoolRateLimitDeadline', 'runRecovery', 'requireRecoveryBatchResult',
    'batchId', 'notice', 'persistedAccounts', 'activeTaskAccounts', 'poolMode', 'hasStartedSelectionConsumer',
    'batch', 'readValidBatchPool', 'hasBatchCandidatePoolReachedThreshold', 'CANDIDATE_POOL_START_PERCENT',
    'pauseBatchAtSafeBoundary', 'showSavedPoolCheckpoint', 'selectionProgress', 'persistAccount', 'appendBatchLog']
  const check = new Function(...names, emitted + '\nreturn ensureConsumerPoolReady')(
    recoveryBatch, () => 0, async () => ({ batch }), (result) => result.batch, 'batch', notice,
    [{ accountId: 11, state: 'queued' }], [{ id: 11 }], true, () => false, batch,
    async () => ({ pool: { target: 10 }, rows: Array(available).fill({}) }), (count, target) => count >= target * .8,
    80, async () => false, () => {}, { value: {} }, async () => { admitted++ }, async () => {}
  )
  assert.equal(await check(), false)
  assert.match(notice.value, /选品不会触发采集/)
  assert.equal(admitted, 0)
  available = 8
  assert.equal(await check(), true)
  assert.equal(admitted, 1)
})

test('独立候选池达到80%仍补到完整目标，采集收尾后再交接消费', async () => {
  const start = settingsViewSource.indexOf('    if (preparePoolOnly) {')
  const end = settingsViewSource.indexOf('    const ensureConsumerPoolReady', start)
  const emitted = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  for (const available of [2, 8, 10]) {
    let collections = 0
    let consumerStarts = 0
    let scheduled = 0
    const batch = { batchId: 'batch', payload: { candidatePool: { rows: [], target: 10 } } }
    const notice = { value: '' }
    const names = ['preparePoolOnly', 'poolMode', 'readValidBatchPool', 'hasBatchCandidatePoolReachedThreshold',
      'collectPool', 'batch', 'pauseBatchAtSafeBoundary', 'batchId', 'requireRecoveryBatchResult', 'runRecovery',
      'recoveryBatch', 'showSavedPoolCheckpoint', 'notice', 'CANDIDATE_POOL_START_PERCENT', 'selectionProgress',
      'canResumePendingCandidatePool', 'scheduleCandidatePoolResume', 'consumerStart']
    const run = new Function(...names, `return (async () => { ${emitted}\nconsumerStart() })()`)
    await run(true, true, async () => ({ pool: { target: 10 }, rows: Array(available).fill({}) }),
      (count, target) => count >= target * .8, async () => { collections++; return {} }, batch,
      async () => false, 'batch', (result) => result.batch, async () => ({ batch }), { value: batch },
      () => {}, notice, 80, { value: {} }, async () => true, () => { scheduled++ }, () => { consumerStarts++ })
    assert.equal(consumerStarts, 0)
    assert.equal(collections, available < 10 ? 1 : 0)
    assert.equal(scheduled, available < 10 ? 1 : 0)
    if (available >= 10) assert.match(notice.value, /收尾后自动开始/)
  }
})

test('普通来源失败只在其余来源结束后补查一次，同来源的原重复轮次被跳过', () => {
  const start = settingsViewSource.indexOf('function candidateSourceReadSchedule<')
  const end = settingsViewSource.indexOf('async function collectBatchCandidatePoolByQuota(', start)
  assert.ok(start >= 0 && end > start)
  const emitted = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const createSchedule = new Function(emitted + '\nreturn candidateSourceReadSchedule')()
  const schedule = createSchedule(['广场', '广场', '热点', '榜单'], (key) => key)
  const reads = []
  for (const entry of schedule.queue) {
    if (!schedule.shouldRead(entry)) continue
    reads.push([entry.item, entry.retry])
    if (entry.item === '广场') assert.equal(schedule.defer(entry.item), !entry.retry)
  }
  assert.deepEqual(reads, [['广场', false], ['热点', false], ['榜单', false], ['广场', true]])
})

test('新旧来源筛选口径生成不同的检查点指纹，旧批次前缀和设置保留', () => {
  const start = settingsViewSource.indexOf('const POOL_FILTER_VERSION')
  const end = settingsViewSource.indexOf('function staleSavedPoolIds', start)
  assert.ok(start >= 0 && end > start)
  const emitted = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText
  const fingerprint = new Function('stableJson', emitted + '\nreturn batchCandidatePoolFingerprint')(JSON.stringify)
  for (const candidatePoolMode of ['quota', 'total']) {
    const base = { candidatePoolMode, filters: { delivery: { 浏览量: '≥500' } } }
    const legacy = fingerprint(base)
    assert.equal(legacy, fingerprint({ ...base, sourceScopedFilters: false }))
    assert.notEqual(legacy, fingerprint({ ...base, sourceScopedFilters: true }))
    assert.match(legacy, /^v2:/)
  }
})

test('配额归属变化采用同一次采集的候选、证据及账号，原归属重复命中沿用已有候选', () => {
  const start = settingsViewSource.indexOf('const assignedCandidate = reassignToEarlierDeficit')
  const end = settingsViewSource.indexOf('rowsById.set(row.productId, merged)', start)
  assert.ok(start >= 0 && end > start)
  const merge = new Function('existing', 'row', 'rule', 'collectorId', 'reassignToEarlierDeficit', 'sources',
    'sourceRecords', settingsViewSource.slice(start, end) + '\nreturn merged')
  const existing = {
    sourceKey: 'hotSpot', dataMetrics: { commissionRate: 18 }, collectedByAccountId: 4,
    reusedFromBatchId: 'previous', verifiedPlatformFilters: { 浏览量: ['≥500'] }
  }
  const row = { sourceKey: 'allianceRank', dataMetrics: { commissionRate: 20, experienceScore: 85 } }
  const rule = { id: 'rank', sourceKey: 'allianceRank' }
  const sources = ['hotSpot', 'allianceRank']
  const records = sources.map((sourceKey) => ({ sourceKey, categoryPath: [] }))
  assert.deepEqual(merge(existing, row, rule, 5, true, sources, records), {
    ...row, quotaRuleId: 'rank', collectedByAccountId: 5, sources, sourceRecords: records
  })
  assert.deepEqual(merge(existing, row, rule, 5, false, sources, records), {
    ...existing, sources, sourceRecords: records
  })
})

test('三处候选池保存入口保留引擎原始拒绝原因', async () => {
  const start = settingsViewSource.indexOf('async function runRecovery(')
  const end = settingsViewSource.indexOf('function requireRecoveryBatchResult', start)
  assert.ok(start >= 0 && end > start)
  const code = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const payload = { error: '候选缺少商家体验分' }
  const runRecovery = new Function('runEngine', 'DB_PATH', code + '\nreturn runRecovery')(
    async () => payload, 'isolated.db'
  )
  assert.equal([...settingsViewSource.matchAll(/runRecovery\(\['batch', 'pool-save'/g)].length, 3)
  await assert.rejects(runRecovery(['batch', 'pool-save', '--batch-id', 'test']), { message: payload.error })
  assert.deepEqual(await runRecovery(['batch', 'latest']), payload)
  payload.pool = { count: 1 }
  delete payload.error
  assert.deepEqual(await runRecovery(['batch', 'pool-save']), payload)
})

test('配额池和总量池同步剔除采集中才被标为已占用的商品', async () => {
  const helperStart = settingsViewSource.indexOf('function excludeOccupiedPoolProducts(')
  const helperEnd = settingsViewSource.indexOf('function resetHotSpotRootOnlyCursors', helperStart)
  assert.ok(helperStart >= 0 && helperEnd > helperStart)
  const helper = settingsViewSource.slice(helperStart, helperEnd)
  const cases = [
    ['async function collectBatchCandidatePoolByQuota(', 'const sourceRecord = {', ['1002', '1004']],
    ['async function collectBatchCandidatePool(', 'if ((boundedCollection || cappedCollectorShares)', ['1004']]
  ]
  for (const [entry, marker, eligibleIds] of cases) {
    const entryStart = settingsViewSource.indexOf(entry)
    const start = settingsViewSource.indexOf('const occupiedNewIds = await occupiedPoolProductIds', entryStart)
    const end = settingsViewSource.indexOf(marker, start)
    assert.ok(entryStart >= 0 && start > entryStart && end > start)
    const code = ts.transpileModule(helper + settingsViewSource.slice(start, end) +
      'eligible.push(row.productId); }', { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
    const check = new Function('rowsById', 'excludedProductIds', 'capturedRows', 'occupiedPoolProductIds', 'collectorId',
      'batch', 'eligible', 'return (async () => {' + code + '\n})()')
    const captured = ['1001', '1002', '1003', '1004'].map((productId) => ({ productId, title: '测试商品' }))
    const rows = new Map(captured.slice(0, 2).map((row) => [row.productId, row]))
    const excluded = new Set(['1000'])
    const eligible = []
    await check(rows, excluded, captured, async () => new Set(['1001', '1003']), 4, { batchId: 'isolated' }, eligible)
    assert.deepEqual([...rows.keys()], ['1002'])
    assert.deepEqual([...excluded], ['1000', '1001', '1003'])
    assert.deepEqual(eligible, eligibleIds)
  }
})

test('候选池总量：旧批次均分保留，新批次按账号配额顺序准备；核验上限按尚缺份额的 150% 计算', () => {
  const start = settingsViewSource.indexOf('const CANDIDATE_LIST_VERIFICATION_PERCENT')
  const end = settingsViewSource.indexOf('const COLLECTOR_MANUAL_REVIEW_PATTERN', start)
  assert.ok(start >= 0 && end > start)
  const code = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const { collectorPoolShare, collectorPoolRemaining, collectorSequentialRoundRemaining, validateCollectorPoolCapacity, collectorSourceShare,
    candidateListVerificationLimit, requireListVerification, candidateCollectorDonors } =
    new Function('CANDIDATE_POOL_SOURCE_ORDER', code + '\nreturn { collectorPoolShare, collectorPoolRemaining, collectorSequentialRoundRemaining, validateCollectorPoolCapacity, collectorSourceShare, candidateListVerificationLimit, requireListVerification, candidateCollectorDonors }')(
      ['selectionSquare', 'hotSpot', 'allianceRank']
    )
  const accountIds = [4, 5]
  assert.deepEqual(accountIds.map((id) => collectorPoolShare(171, accountIds, id)), [86, 85])
  assert.deepEqual(accountIds.map((id) => collectorPoolShare(300, accountIds, id)), [150, 150])
  assert.deepEqual(accountIds.map((id) => collectorPoolShare(300, accountIds, id, 100)), [100, 100])
  // 旧批次均分容量校验保留
  assert.doesNotThrow(() => validateCollectorPoolCapacity(120, accountIds))
  assert.throws(() => validateCollectorPoolCapacity(121, accountIds), /合计上限 120 件/)
  assert.doesNotThrow(() => validateCollectorPoolCapacity(180, [4, 5, 6]))
  // 新批次：按账号配额顺序准备；总目标更大时按顺序继续采
  assert.deepEqual(accountIds.map((id) => collectorPoolShare(100, accountIds, id, 60, true)), [60, 40])
  assert.deepEqual(accountIds.map((id) => collectorPoolShare(120, accountIds, id, 60, true)), [60, 60])
  assert.deepEqual(accountIds.map((id) => collectorPoolShare(200, accountIds, id, 60, true)), [120, 80])
  assert.deepEqual(accountIds.map((id) => collectorPoolShare(171, accountIds, id, 60, true)), [111, 60])
  assert.doesNotThrow(() => validateCollectorPoolCapacity(200, accountIds, 60, true))
  assert.equal(collectorPoolRemaining(100, accountIds, 4, new Map(), 60, true), 60)
  assert.equal(collectorPoolRemaining(100, accountIds, 5, new Map(), 60, true), 40)
  // 继续采也按账号顺序：第一个账号本轮只采满一个配额，不能先把后续轮次一次采完
  assert.equal(collectorSequentialRoundRemaining(200, accountIds, 4, new Map(), 60), 60)
  assert.equal(collectorSequentialRoundRemaining(200, accountIds, 5, new Map(), 60), 60)
  const firstRoundFirst = new Map(Array.from({ length: 60 }, (_, id) => [String(id), { collectedByAccountId: 4 }]))
  assert.equal(collectorSequentialRoundRemaining(200, accountIds, 4, firstRoundFirst, 60), 0)
  assert.equal(collectorSequentialRoundRemaining(200, accountIds, 5, firstRoundFirst, 60), 60)
  const firstRoundBoth = new Map([
    ...Array.from({ length: 60 }, (_, id) => [String(id), { collectedByAccountId: 4 }]),
    ...Array.from({ length: 60 }, (_, id) => [String(60 + id), { collectedByAccountId: 5 }])
  ])
  assert.equal(collectorSequentialRoundRemaining(200, accountIds, 4, firstRoundBoth, 60), 60)
  assert.equal(collectorSequentialRoundRemaining(200, accountIds, 5, firstRoundBoth, 60), 20)
  const rules = [
    { sourceKey: 'hotSpot', target: 20 },
    { sourceKey: 'allianceRank', target: 50 },
    { sourceKey: 'selectionSquare', target: 50 }
  ]
  assert.deepEqual(accountIds.map((id) => rules.map((rule) =>
    collectorSourceShare(rules, accountIds, id, rule.sourceKey))), [[10, 25, 25], [10, 25, 25]])
  const uneven = rules.map((rule) => ({ ...rule, target: rule.target - 1 }))
  const shares = accountIds.map((id) => rules.map((rule) =>
    collectorSourceShare(uneven, accountIds, id, rule.sourceKey)))
  assert.deepEqual(shares.map((row) => row.reduce((sum, count) => sum + count, 0)), [59, 58])
  assert.deepEqual(rules.map((_, index) => shares[0][index] + shares[1][index]), [19, 49, 49])
  const fullShare = new Map(Array.from({ length: 100 }, (_, id) => [String(id), { collectedByAccountId: 4 }]))
  assert.equal(collectorPoolRemaining(200, accountIds, 4, fullShare, 100), 0)
  assert.equal(collectorPoolRemaining(200, accountIds, 5, fullShare, 100), 100)
  fullShare.set('supplement', { collectedByAccountId: 4, fillsCollectorAccountId: 5 })
  assert.equal(collectorPoolRemaining(200, accountIds, 4, fullShare, 100), 0)
  assert.equal(collectorPoolRemaining(200, accountIds, 5, fullShare, 100), 99)
  const blocked = new Set([5, 6])
  const access = { isBlocked: (id) => blocked.has(id), skip: (id) => id === 5 }
  assert.deepEqual(candidateCollectorDonors([4, 5, 6], 4, true, access), [5])
  assert.deepEqual(candidateCollectorDonors([4, 5, 6], 6, true, access), [])
  assert.deepEqual(accountIds.map((id) => candidateListVerificationLimit(collectorPoolShare(80, accountIds, id))), [60, 60])
  const stored = new Map(Array.from({ length: 35 }, (_, id) => [String(id), { collectedByAccountId: 4 }]))
  assert.equal(candidateListVerificationLimit(collectorPoolRemaining(80, accountIds, 4, stored)), 8)
  const many = Array.from({ length: 30 }, (_, index) => index + 1)
  assert.deepEqual(many.map((id) => collectorPoolShare(170, many, id)), [
    ...Array(20).fill(6), ...Array(10).fill(5)
  ])
  assert.deepEqual(requireListVerification({ listVerification: { checkedIds: ['101'], hasMore: true } }, 2),
    { checkedIds: ['101'], hasMore: true })
  assert.throws(() => requireListVerification({ listVerification: { checkedIds: ['101', '102', '103'], hasMore: false } }, 2),
    /核验未返回有效的数量回执/)
  assert.equal([...settingsViewSource.matchAll(/_candidateListVerificationLimit: verificationLimit/g)].length, 2)
})

function candidateLoginFixture() {
  function section(from, to) {
    const start = settingsViewSource.indexOf(from)
    const end = settingsViewSource.indexOf(to, start)
    assert.ok(start >= 0 && end > start)
    return settingsViewSource.slice(start, end)
  }
  const code = ts.transpileModule([
    section('function scheduleCandidatePoolResume(', 'function cooldownAutoResumeDecision('),
    section('function collectorPoolShare(', 'function candidateCollectorDonors('),
    section('async function loadCandidatePoolCollectorAccess(', 'async function readBatchCandidateList(')
  ].join('\n'), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  return new Function('toUserSelectionError', `
    const ref = (value) => ({ value });
    const pool = { status: 'collecting', target: 4, collectorAccountIds: [4, 5], rows: [],
      sourceState: { autoResumeAllowed: true, collectors: {} } };
    const batch = { batchId: 'batch', state: 'needs_retry', accounts: [4, 5].map(accountId => ({
      accountId, accountName: String(accountId), state: 'queued'
    })), payload: { candidatePool: pool, settingsSnapshot: {
      candidateCollectorSequentialQuota: true, candidateCollectorShareLimit: 2
    }, accountContexts: Object.fromEntries([4, 5].map(id => [id, {
      profileKey: 'account-' + id, resolvedProfilePath: 'profile-' + id
    }])) }};
    const recoveryBatch = ref(batch), selectionWorkflowMode = ref('pool'), manualPauseRequested = ref(false);
    const selectionCooldownRemaining = ref(0), loginPreflight = ref(null), busy = ref(false), error = ref('');
    const recoverySelectionBatchId = ref(null), recoverySelectedAccountIds = ref([]), candidatePoolResumeStatus = ref('');
    const loginLostCollectorBatchId = ref(null), loginLostCollectorIds = new Set();
    const props = { dialogOnly: false }, sessionSelectionBatchId = batch.batchId, selectionViewUnmounted = false;
    const CANDIDATE_POOL_READ_INTERVAL_MS = 10_000, CANDIDATE_LIST_VERIFICATION_PERCENT = 100;
    const CANDIDATE_COLLECTOR_SHARE_LIMIT = 60, DB_PATH = 'fixture';
    const COLLECTOR_PAGE_BLOCKED_LOG = 'WARNING_CANDIDATE_COLLECTOR_PAGE_BLOCKED';
    const COLLECTOR_PAGE_RECOVERED_LOG = 'INFO_CANDIDATE_COLLECTOR_PAGE_RECOVERED';
    const COLLECTOR_WAIT_NOTICE = '等待采集账号恢复';
    const hasStaleReadyPoolAccount = () => false, requiresManualAccountRecovery = () => false;
    const hasStartedSelectionConsumer = item => item.consumerStarted === true;
    const freshPublishRecoveryBlock = () => false, canResumePendingCandidatePool = async () => true;
    const batchIsManuallyPaused = (item) => item?.payload.manualPause?.active === true;
    const candidatePoolRateLimitDeadline = () => pool.sourceState.rateLimitDeadline ?? 0;
    const safeCandidateCollectorErrorDetail = String, normalizedResourcePath = (path) => path.toLowerCase();
    const showSavedPoolCheckpoint = () => {};
    let candidatePoolResumeTimer = null, candidatePoolLoginWaitBatchId = null, nextCollectorLoginProbe = 0;
    let automaticPoolResumeBatchId = null, timer = null;
    const logs = [], starts = [], probes = [], profiles = { 4: 'profile-4', 5: 'profile-5' };
    const checks = { 4: async () => ({ state: 'unknown' }), 5: async () => ({ state: 'unknown' }) };
    const window = {
      setTimeout(callback, delay) { timer = { callback, delay }; return 1; },
      api: { browser: { validateProfilePath: async ({profilePath}) => ({ ok: true, path: profilePath }) },
        account: { checkWebLogin: async (platform, id) => { probes.push([platform, id]); return checks[id](); } } }
    };
    const clearCandidatePoolResumeTimer = () => { candidatePoolResumeTimer = null; timer = null; };
    const runEngine = async (_, args) => ({ settings: { account: { browserProfilePath: profiles[args.at(-1)] } } });
    const runRecovery = async (args, entry) => {
      if (args[1] === 'logs') return { runLogs: [...logs] };
      if (args[1] === 'latest') return { batch: recoveryBatch.value };
      if (args[1] === 'append') { logs.push(entry); return {}; }
      throw new Error(args.join(' '));
    };
    const startSelection = async () => { starts.push({ id: automaticPoolResumeBatchId, ids: recoverySelectedAccountIds.value }); return true; };
    ${code}
    return { batch, pool, recoveryBatch, manualPauseRequested, selectionCooldownRemaining,
      error, logs, probes, starts, profiles, checks, isCollectorLoginLost, isConfirmedLoginLostReason,
      loadCandidatePoolCollectorAccess, candidateCollectorsAwaitingLogin, recheckCandidateCollectorLogin,
      schedule(waitOnly = true) { candidatePoolLoginWaitBatchId = waitOnly ? batch.batchId : null; scheduleCandidatePoolResume(batch, pool); },
      get timer() { return timer; },
      async tick() { const current = timer; timer = null; current.callback(); await new Promise(setImmediate); }
    };
  `)(errorUxModule.exports.toUserSelectionError)
}

test('采集登录恢复：只有明确掉线在两处标灰并跳过，断连和未知沿用原处理', async () => {
  const f = candidateLoginFixture()
  for (const reason of ['ACCOUNT_SWITCH_LOGIN：需要登录', '百应当前显示登录页面', 'login_required']) {
    assert.equal(f.isConfirmedLoginLostReason(reason), true)
  }
  for (const reason of ['ACCOUNT_SWITCH_DISCONNECT：连接中断', 'ACCOUNT_SWITCH_LOGIN：登录态无法确认',
    'LOGIN_OR_PAGE_STATE_UNCONFIRMED', '登录状态未确认', 'ACCOUNT_SWITCH_CAPTCHA：请完成安全验证']) {
    assert.equal(f.isConfirmedLoginLostReason(reason), false)
  }
  let access = await f.loadCandidatePoolCollectorAccess(f.batch, [4, 5], false)
  await access.markBlocked(4, '百应当前显示登录页面')
  assert.equal(access.skip(4), true)
  assert.equal(access.skip(5), false)
  await access.markBlocked(5, 'ACCOUNT_SWITCH_DISCONNECT：连接中断')
  access = await f.loadCandidatePoolCollectorAccess(f.batch, [4, 5], true)
  assert.equal(access.skip(4), true)
  assert.equal(access.skip(5), false)
  await access.markReady(4)
  assert.equal(f.isCollectorLoginLost(4), true)
  assert.equal(f.isCollectorLoginLost(5), false)
  assert.match(settingsViewSource, /v-for="task in batchStageProgress\.tasks"[^>]+isCollectorLoginLost\(task\.id\)/)
  assert.match(settingsViewSource, /v-for="account in selectionScopeAccounts"[^>]+isCollectorLoginLost\(account\.id\)/)
})

test('采集登录恢复：全停时只复查，确认恢复后从原批次自动续采', async () => {
  const f = candidateLoginFixture()
  const access = await f.loadCandidatePoolCollectorAccess(f.batch, [4, 5], false)
  await access.markBlocked(4, 'ACCOUNT_SWITCH_LOGIN')
  await access.markBlocked(5, 'ACCOUNT_SWITCH_LOGIN')
  const saved = [{ productId: '100000001', collectedByAccountId: 5, fillsCollectorAccountId: 4 }]
  f.pool.rows = structuredClone(saved)
  f.checks[4] = async () => { throw new Error('登录复查超时') }
  f.checks[5] = async () => ({ state: 'logged_in' })
  f.schedule()
  assert.equal(f.timer.delay, 30_000)
  await f.tick()
  assert.deepEqual(f.probes, [['baiying', 4]])
  assert.equal(f.starts.length, 0)
  assert.equal(f.isCollectorLoginLost(4), true)
  await f.tick()
  assert.deepEqual(f.probes, [['baiying', 4], ['baiying', 5]])
  assert.deepEqual(f.starts, [{ id: 'batch', ids: [4, 5] }])
  assert.equal(f.isCollectorLoginLost(5), false)
  assert.equal(f.isCollectorLoginLost(4), true)
  const next = await f.loadCandidatePoolCollectorAccess(f.batch, [4, 5], false)
  assert.deepEqual([4, 5].filter(id => !next.skip(id)), [5])
  assert.deepEqual(f.pool.rows, saved)
  f.pool.rows.push({ productId: '100000002', collectedByAccountId: 4 })
  assert.deepEqual(f.candidateCollectorsAwaitingLogin(f.batch, f.pool, next.loginLostIds()), [])
})

test('采集登录恢复：仍有可用账号时照常续采，复查未确认的掉线账号继续跳过', async () => {
  const f = candidateLoginFixture()
  const access = await f.loadCandidatePoolCollectorAccess(f.batch, [4, 5], false)
  await access.markBlocked(4, 'ACCOUNT_SWITCH_LOGIN')
  f.checks[4] = async () => ({ state: 'verification_required' })
  f.schedule(false)
  await f.tick()
  assert.deepEqual(f.probes, [['baiying', 4]])
  assert.equal(f.starts.length, 1)
  const next = await f.loadCandidatePoolCollectorAccess(f.batch, [4, 5], false)
  assert.deepEqual([4, 5].filter(id => !next.skip(id)), [5])
  assert.equal(f.isCollectorLoginLost(4), true)
})

test('采集登录恢复：资料变化、暂停、限流和切换批次不会误续采', async () => {
  for (const reason of ['资料不符', '手动暂停', '限流', '探测期间切换批次', '探测期间改变资料']) {
    const f = candidateLoginFixture()
    const access = await f.loadCandidatePoolCollectorAccess(f.batch, [4, 5], false)
    await access.markBlocked(4, 'ACCOUNT_SWITCH_LOGIN')
    f.checks[4] = async () => {
      if (reason === '探测期间切换批次') f.recoveryBatch.value = { ...f.batch, batchId: 'other' }
      if (reason === '探测期间改变资料') f.profiles[4] = 'changed-profile'
      return { state: 'logged_in' }
    }
    if (reason === '资料不符') f.profiles[4] = 'other-profile'
    if (reason === '手动暂停') f.manualPauseRequested.value = true
    if (reason === '限流') f.pool.sourceState.rateLimitDeadline = Date.now() + 90_000
    f.schedule()
    if (f.timer) await f.tick()
    assert.deepEqual(f.probes, reason.startsWith('探测期间') ? [['baiying', 4]] : [], reason)
    assert.equal(f.starts.length, 0, reason)
    assert.equal(f.logs.length, 1, reason)
    if (reason !== '探测期间切换批次') assert.equal(f.isCollectorLoginLost(4), true, reason)
    assert.equal(f.error.value, '', reason)
  }
})

test('热点直到类目扫描完成且没有未确认项才允许转移缺额', () => {
  const phaseStart = settingsViewSource.indexOf('const deferredCategories = sourceResult?.deferredCategories')
  const phaseEnd = settingsViewSource.indexOf('if (!verification?.hasMore && Number.isInteger(sourceResult?.categoryTabNextOffset))', phaseStart)
  const transferStart = settingsViewSource.indexOf("ordinaryShortfall = (sourceResult?.status === 'read'", phaseEnd)
  const transferEnd = settingsViewSource.indexOf('if (emptyHotSpotCategoryIds.length)', transferStart)
  assert.ok(phaseStart >= 0 && phaseEnd > phaseStart && transferStart > phaseEnd && transferEnd > transferStart)
  const canTransfer = new Function('rule', 'state', 'sourceResult', 'sourceReadLimitReached', 'pass', 'boundedCollection',
    'let ordinaryShortfall = false;\n' +
    settingsViewSource.slice(phaseStart, phaseEnd) +
    settingsViewSource.slice(transferStart, transferEnd) +
    'return { ordinaryShortfall, emptyHotSpotCategoryIds }')
  const rule = { sourceKey: 'hotSpot' }
  let state = {}
  const partial = { status: 'read', productCount: 3, parsedCandidateCount: 3, categoryTabNextOffset: 8, categoryTabTotal: 12 }
  assert.equal(canTransfer(rule, state, partial, true, 2).ordinaryShortfall, false)

  assert.equal(canTransfer(rule, state, {
    ...partial, deferredCategories: [{ categoryIds: ['18'], reason: '请求仍在传输' }]
  }, true, 1).ordinaryShortfall, false)
  state = JSON.parse(JSON.stringify(state))
  assert.deepEqual(state.unconfirmedHotSpotCategoryIds, ['18'])
  const last = { ...partial, categoryTabNextOffset: 12, categoryTabReads: [{ categoryIds: ['20'] }] }
  assert.equal(canTransfer(rule, state, last, false, 2).ordinaryShortfall, false)
  assert.deepEqual(canTransfer(rule, state, {
    ...last, categoryTabReads: [{ categoryIds: ['18'], categoryVerification: { emptyReason: 'stable_blank_list' } }]
  }, false, 2), { ordinaryShortfall: true, emptyHotSpotCategoryIds: ['18'] })
  assert.deepEqual(state.unconfirmedHotSpotCategoryIds, [])
  assert.equal(canTransfer({ sourceKey: 'allianceRank' }, {}, partial, true, 2).ordinaryShortfall, true)
  assert.equal(canTransfer({ sourceKey: 'allianceRank' }, {}, partial, true, 2, true).ordinaryShortfall, false)
})

test('恢复批次只执行选中的未完成账号且不改写其他检查点', async () => {
  const batchAccounts = [
    { accountId: 1, accountName: '主号A', state: 'completed', stage: 'completed' },
    { accountId: 2, accountName: '矩阵号B', state: 'failed', stage: 'cart_pending' },
    { accountId: 3, accountName: '矩阵号C', state: 'queued', stage: 'queued' }
  ]

  const selected = filterPendingRecoveryAccounts(batchAccounts, new Set([2]))
  const started = []
  const outcomes = await runSequentialSelectionBatch(
    selected.map((account) => ({ id: account.accountId, name: account.accountName, status: 'active' })),
    async (account) => {
      started.push(account.id)
      return { status: '完成' }
    },
    () => undefined
  )

  assert.deepEqual(selected.map((account) => account.accountId), [2])
  assert.deepEqual(started, [2])
  assert.deepEqual(outcomes.map((outcome) => outcome.accountId), [2])
  assert.equal(batchAccounts[1].stage, 'cart_pending')
  assert.equal(batchAccounts[2].state, 'queued')
})

test('恢复账号筛选忽略已完成账号和批次外账号', () => {
  const batchAccounts = [
    { accountId: 1, state: 'completed' },
    { accountId: 2, state: 'needs_retry' }
  ]

  assert.deepEqual(
    filterPendingRecoveryAccounts(batchAccounts, new Set([1, 99])).map((account) => account.accountId),
    []
  )
})

test('验证码、登录和浏览器断连错误停在 failed，不进入限流自动续跑', () => {
  const switchReasons = [
    '阶段失败：百应要求手动完成滑块验证。',
    'ACCOUNT_SWITCH_LOGIN：当前账号创作者中心尚未登录',
    'ACCOUNT_SWITCH_DISCONNECT：托管 Chrome 已关闭，CDP 连接失效'
  ]
  for (const reason of switchReasons) {
    const state = getSelectionErrorRecoveryState(reason)
    assert.equal(state, 'failed')
    assert.equal(canAutoResumeSelection({
      cooldownArmed: true,
      cooldownRemaining: 0,
      busy: false,
      batchState: state,
      rateLimitedAccountId: 1,
      pendingAccountIds: [1, 2]
    }), false, reason)
  }
  assert.equal(getSelectionErrorRecoveryState('数据库暂时不可用'), 'failed')
})

test('百应 11001 限流错误会保存为可恢复检查点', () => {
  assert.equal(getSelectionErrorRecoveryState('material_list 返回业务错误 11001；已进入 60 秒查询冷却'), 'needs_retry')
  assert.equal(getSelectionErrorRecoveryState('BAIYING_RATE_LIMIT：百应暂时限流'), 'needs_retry')
  assert.equal(getSelectionErrorRecoveryState('百应提示：选品太多，请稍后再试'), 'needs_retry')
  assert.equal(getSelectionErrorRecoveryState('接口请求过多，请等待冷却后继续'), 'needs_retry')
  assert.equal(getSelectionErrorRecoveryState('Too many requests, please wait'), 'needs_retry')
  assert.equal(canAutoResumeSelection({
    cooldownArmed: true,
    cooldownRemaining: 0,
    busy: false,
    batchState: 'needs_retry',
    rateLimitedAccountId: 1,
    pendingAccountIds: [1]
  }), true)
})

test('页面已打开但工作台短暂未识别时只复查一次并可继续', async () => {
  const states = [
    {
      baiying: { state: 'logged_in', message: '百应已登录' },
      creatorCenter: { state: 'unknown', message: '页面已开但未确认登录工作台' }
    },
    {
      baiying: { state: 'logged_in', message: '百应已登录' },
      creatorCenter: { state: 'logged_in', message: '创作者中心工作台已确认登录' }
    }
  ]
  let calls = 0
  const delays = []
  let retryNotified = 0
  const result = await retryUnconfirmedLoginCheck(
    async () => states[calls++],
    isUnconfirmedLoginFalseNegative,
    { wait: async (milliseconds) => delays.push(milliseconds), onRetry: () => { retryNotified += 1 } }
  )

  assert.equal(result.attempts, 2)
  assert.equal(calls, 2)
  assert.deepEqual(delays, [500])
  assert.equal(retryNotified, 1)
  assert.equal(result.value.creatorCenter.state, 'logged_in')
})

test('真实登录/验证码/断连和普通 unknown 不触发登录假阴性重试', async () => {
  const cases = [
    { state: 'login_required', message: '需要登录' },
    { state: 'verification_required', message: '需要人工验证码' },
    { state: 'unknown', message: '页面已开但未确认登录工作台；需要验证码' },
    { state: 'unknown', message: '托管 Chrome 已断开' },
    { state: 'unknown', message: '登录接口暂时不可用' }
  ]
  for (const creatorCenter of cases) {
    assert.equal(isUnconfirmedLoginFalseNegative({
      baiying: { state: 'logged_in', message: '百应已登录' },
      creatorCenter
    }), false, creatorCenter.message)
    let calls = 0
    const checked = await retryUnconfirmedLoginCheck(
      async () => {
        calls += 1
        return {
          baiying: { state: 'logged_in', message: '百应已登录' },
          creatorCenter
        }
      },
      isUnconfirmedLoginFalseNegative,
      { wait: async () => undefined }
    )
    assert.equal(checked.attempts, 1, creatorCenter.message)
    assert.equal(calls, 1, creatorCenter.message)
  }
  assert.equal(isUnconfirmedLoginFalseNegative({
    baiying: { state: 'logged_in', message: '百应已登录' },
    creatorCenter: { state: 'unknown', message: '页面已打开，但未识别到足以确认登录工作台的界面' }
  }), true)
})

test('两类中途错误最终失败结束；限流和验证码断连保留原待恢复语义', () => {
  assert.equal(getSelectionBatchFinalState([
    { state: 'failed', error: 'ACCOUNT_SWITCH_LOGIN：页面已开但未确认登录工作台' }
  ]), 'failed')
  assert.equal(getSelectionBatchFinalState([
    { state: 'failed', error: 'FILTER_APPLY_RETRIES_EXHAUSTED：CATEGORY_FILTER_APPLY_FAILED' }
  ]), 'failed')
  assert.equal(getSelectionBatchFinalState([
    { state: 'needs_retry', error: 'BAIYING_RATE_LIMIT：11001' }
  ]), 'needs_retry')
  assert.equal(getSelectionBatchFinalState([
    { state: 'failed', error: 'ACCOUNT_SWITCH_CAPTCHA：需要人工完成验证' }
  ]), 'needs_retry')
  assert.equal(getSelectionBatchFinalState([
    { state: 'completed' }, { state: 'completed' }
  ]), 'completed')
})

test('冷却归零后只为仍待恢复的限流批次排入自动续跑', () => {
  const queued = []
  let resumed = 0
  const eligible = {
    cooldownArmed: true,
    cooldownRemaining: 0,
    busy: false,
    batchState: 'needs_retry',
    rateLimitedAccountId: 1,
    pendingAccountIds: [1, 2]
  }

  assert.equal(scheduleAutoResumeSelection(eligible, () => { resumed += 1 }, (callback) => queued.push(callback)), true)
  assert.equal(resumed, 0, '恢复通过队列触发，避免与当前页面状态更新竞争')
  assert.equal(queued.length, 1)
  queued.shift()()
  assert.equal(resumed, 1)
  assert.equal(canAutoResumeSelection({ ...eligible, cooldownRemaining: 1 }), false)
  assert.equal(canAutoResumeSelection({ ...eligible, busy: true }), false)
  assert.equal(canAutoResumeSelection({ ...eligible, batchState: 'completed' }), false)
  assert.equal(canAutoResumeSelection({ ...eligible, rateLimitedAccountId: 3 }), false)
})

test('冷却意图在 busy 期间保留，busy 解除后自动续选且忽略过渡态标志', () => {
  const intent = {
    batchId: 'batch-cooldown', accountId: 1, deadline: 60_000,
    attempts: 0, phase: 'pending'
  }
  const busyDecision = evaluateSelectionCooldownResume({
    intent, batchId: 'batch-cooldown', pendingAccountIds: [1], busy: true, now: 60_000
  })
  assert.equal(busyDecision, 'waiting_for_busy_task')

  // startSelection 清掉 UI 冷却标志、批次/账号状态进入过渡态时，仍由同一有效意图续跑。
  const unblockedDecision = evaluateSelectionCooldownResume({
    intent, batchId: 'batch-cooldown', pendingAccountIds: [1], busy: false, now: 60_000,
    cooldownArmed: false, batchState: 'in_progress', rateLimitedAccountId: null
  })
  assert.equal(unblockedDecision, 'start')
  assert.match(settingsViewSource, /renderer_expiry_waiting_for_busy_task/)
  assert.match(settingsViewSource, /if \(decision === 'start'\) \{[\s\S]{0,160}scheduleCooldownAutoResume\(\)/)
  assert.match(settingsViewSource, /if \(queued\) acknowledgeSelectionCooldownEvent\(event, true\)/)
  assert.match(settingsViewSource, /selectionCooldownArmed,[\s\S]{0,80}busy,[\s\S]{0,80}cooldownAutoResumeIntent/)
  assert.match(settingsViewSource, /inFlightCheckpointStillResumable = Boolean\(matchingIntent && pendingTarget\)/)
  const resumeMarkerIndex = settingsViewSource.indexOf("code: resumingExistingBatch ? 'INFO_BATCH_RESUMED'")
  const intentConsumedIndex = settingsViewSource.indexOf('cooldownAutoResumeIntent.value = null', resumeMarkerIndex)
  assert.ok(resumeMarkerIndex >= 0 && intentConsumedIndex > resumeMarkerIndex,
    '自动恢复意图必须在 INFO_BATCH_RESUMED 已尝试落日志后才消费')
})

test('冷却恢复已启动时防重复，账号检查点失效时明确判过期', () => {
  const base = {
    batchId: 'batch-cooldown', pendingAccountIds: [1], busy: false, now: 60_000
  }
  assert.equal(evaluateSelectionCooldownResume({
    ...base,
    intent: { batchId: 'batch-cooldown', accountId: 1, deadline: 60_000, attempts: 0, phase: 'starting' }
  }), 'already_starting')
  assert.equal(evaluateSelectionCooldownResume({
    ...base,
    pendingAccountIds: [],
    intent: { batchId: 'batch-cooldown', accountId: 1, deadline: 60_000, attempts: 0, phase: 'pending' }
  }), 'stale_account')
  assert.match(settingsViewSource, /renderer_auto_resume_batch_resumed/)
  assert.match(settingsViewSource, /renderer_auto_resume_retry_scheduled/)
})

test('新建和恢复选品直接执行，登录校验与已保存的设置仍生效', () => {
  const start = settingsViewSource.indexOf('async function runSelectionBatch():')
  const end = settingsViewSource.indexOf('let selectionStartUserInitiated', start)
  assert.ok(start >= 0 && end > start)
  const batchSource = settingsViewSource.slice(start, end)
  assert.match(batchSource, /if \(isAutomaticRecovery\) \{[\s\S]{0,240}await loadGlobal\(\)/)
  assert.match(batchSource, /if \(refreshableUpdate\?\.settingsChanged\) \{[\s\S]*?'batch', 'refresh-candidates'/)
  assert.match(batchSource, /'batch', 'create'/)
  assert.match(batchSource, /await collectAccountSwitchFailures\(/)
  assert.doesNotMatch(batchSource, /window\.confirm|stage:\s*'已取消启动'|等待确认恢复设置/)
  assert.match(settingsViewSource, /async function abandonStaleBatch\b[\s\S]*?window\.confirm\(/)
})

test('统一发布的首次登录预检、重连和重新检查均保留选品车模式', () => {
  assert.match(settingsViewSource, /const target: LoginPreflightTarget = \{[\s\S]{0,260}publishOnly: batchPhase === 'publish'/)
  assert.match(settingsViewSource, /await collectAccountSwitchFailures\(\s*\[target\]/)
  assert.match(settingsViewSource, /const retried = await checkLoginTargets\(\[target\], false\)/)
  assert.match(settingsViewSource, /window\.api\.browser\.checkAccountLogins\(\{[\s\S]{0,200}publishOnly: target\.publishOnly/)
  assert.match(settingsViewSource, /const targets = current\.accounts\.map\(\(\{[^}]*publishOnly \}\)/)
  assert.match(settingsViewSource, /publishOnly: item\.publishOnly === true/)
})

test('排除类目切换父类目后，全选、反选、清空保留其他分支的勾选', () => {
  const firstBranch = ['child-a1', 'child-a2']
  const secondBranch = ['child-b1', 'child-b2']
  const saved = ['child-b1']
  const all = applyVisibleCategorySelection(saved, firstBranch, 'all')
  assert.deepEqual(all, ['child-b1', 'child-a1', 'child-a2'])
  const inverted = applyVisibleCategorySelection(all, secondBranch, 'invert')
  assert.deepEqual(inverted, ['child-a1', 'child-a2', 'child-b2'])
  assert.deepEqual(applyVisibleCategorySelection(inverted, firstBranch, 'clear'), ['child-b2'])
  assert.deepEqual(applyVisibleCategorySelection(inverted, [], 'clear'), inverted)
  assert.deepEqual(saved, ['child-b1'])
})

test('恢复上下文差异忽略 Windows 路径大小写和分隔符漂移', () => {
  const previousContexts = {
    '1': {
      profileKey: 'account-1',
      profilePath: 'D:/Profiles/Account-1/',
      resolvedProfilePath: 'D:/Profiles/Account-1',
      downloadPath: 'D:/Downloads/Account-1/',
      settings: { selectionMode: 'general', filters: { commission: 5 } }
    }
  }
  const equivalentContexts = {
    '1': {
      profileKey: 'account-1',
      profilePath: 'd:\\profiles\\account-1',
      resolvedProfilePath: 'd:\\profiles\\account-1\\',
      downloadPath: 'd:\\downloads\\account-1',
      settings: { filters: { commission: 5 }, selectionMode: 'general' }
    }
  }
  const same = compareRecoverySettings(
    { selectionMode: 'general' }, { selectionMode: 'general' },
    previousContexts, equivalentContexts, [1]
  )
  assert.deepEqual(same, {
    changed: false,
    snapshotChanged: false,
    changedContextAccountIds: [],
    changedContextFields: []
  })

  const pathChanged = compareRecoverySettings(
    { selectionMode: 'general' }, { selectionMode: 'general' },
    previousContexts, { ...equivalentContexts, '1': { ...equivalentContexts['1'], downloadPath: 'd:\\other' } }, [1]
  )
  assert.equal(pathChanged.snapshotChanged, false)
  assert.deepEqual(pathChanged.changedContextAccountIds, [1])
  assert.deepEqual(pathChanged.changedContextFields, [{ accountId: 1, fields: ['downloadPath'] }])

  const changed = compareRecoverySettings(
    { selectionMode: 'general' }, { selectionMode: 'category' },
    previousContexts, { ...equivalentContexts, '1': { ...equivalentContexts['1'], downloadPath: 'd:\\other' } }, [1]
  )
  assert.equal(changed.changed, true)
  assert.equal(changed.snapshotChanged, true)
  assert.deepEqual(changed.changedContextAccountIds, [1])
})

const recoveryCategoryTree = [
  { id: '9', name: '美妆', children: [
    { id: '1000002395', name: '彩妆香水', children: [
      { id: '1000002395__RC_CASCADER_SPLIT__1000007909', name: '奢品彩妆', children: [] }
    ] }
  ] },
  { id: '13', name: '食品饮料', children: [
    { id: '1000000724', name: '休闲食品', children: [
      { id: '1000000724__RC_CASCADER_SPLIT__1000009094', name: '冰淇淋', children: [] },
      { id: '1000000724__RC_CASCADER_SPLIT__1000000728', name: '坚果炒货', children: [] }
    ] }
  ] },
  { id: '16', name: '鞋靴箱包', children: [
    { id: '1000000958', name: '箱包', children: [
      { id: '1000000958__RC_CASCADER_SPLIT__1000000963', name: '功能箱包', children: [] }
    ] }
  ] }
]

const accounts = [
  { id: 3, name: '账号C', status: 'active' },
  { id: 2, name: '账号B', status: 'active' },
  { id: 4, name: '新增账号D', status: 'active' },
  { id: 5, name: '已停用账号', status: 'disabled' },
  { id: 1, name: '账号A', status: 'active' }
]

test('批次按账号 ID 串行处理启用账号并跳过停用账号', async () => {
  const events = []
  const outcomes = await runSequentialSelectionBatch(
    accounts,
    async (account) => {
      events.push(`start:${account.id}`)
      await new Promise((resolve) => setTimeout(resolve, 5))
      events.push(`end:${account.id}`)
      return { status: '完成' }
    },
    (account, status) => events.push(`status:${account.id}:${status}`)
  )

  assert.deepEqual(outcomes.map((item) => item.accountId), [1, 2, 3, 4])
  assert.equal(events.includes('start:5'), false)
  assert.ok(events.indexOf('end:1') < events.indexOf('start:2'))
  assert.ok(events.indexOf('end:3') < events.indexOf('start:4'))
})

test('账号 A 遇 11001 保留失败原因，后续账号 B 仍立即执行', async () => {
  const batchAccounts = [accounts.find((account) => account.id === 1), accounts.find((account) => account.id === 2)]
  const started = []
  const statuses = []
  const checkpoints = new Map()
  const outcomes = await runSequentialSelectionBatch(
    batchAccounts,
    async (account) => {
      started.push(account.id)
      if (account.id === 1) {
        const reason = 'material_list 返回业务错误 11001；保留当前账号检查点'
        checkpoints.set(account.id, {
          state: getSelectionErrorRecoveryState(reason),
          stage: 'candidate_fetch',
          error: reason
        })
        throw new Error(reason)
      }
      return { status: '完成' }
    },
    (account, status) => statuses.push(`${account.id}:${status}`)
  )

  assert.deepEqual(started, [1, 2])
  assert.deepEqual(outcomes.map((item) => item.status), ['失败', '完成'])
  assert.match(outcomes[0].message, /11001/)
  assert.equal(getSelectionErrorRecoveryState(outcomes[0].message), 'needs_retry')
  assert.deepEqual(checkpoints.get(1), {
    state: 'needs_retry',
    stage: 'candidate_fetch',
    error: outcomes[0].message
  })
  assert.ok(statuses.includes('2:执行中'))
  assert.equal(outcomes.some((item) => item.status === '未执行'), false)
})

test('账号 A 遇验证码、登录或断连时保留失败原因，账号 B 仍立即执行', async () => {
  const cases = [
    ['ACCOUNT_SWITCH_CAPTCHA：百应要求手动完成滑块验证。', 'failed'],
    ['ACCOUNT_SWITCH_LOGIN：当前账号创作者中心尚未登录。', 'failed'],
    ['ACCOUNT_SWITCH_DISCONNECT：托管 Chrome 已关闭，CDP 连接失效。', 'failed']
  ]
  for (const [reason, checkpointState] of cases) {
    const started = []
    const checkpoints = new Map()
    const outcomes = await runSequentialSelectionBatch(
      [accounts.find((account) => account.id === 1), accounts.find((account) => account.id === 2)],
      async (account) => {
        started.push(account.id)
        if (account.id === 1) {
          checkpoints.set(account.id, { state: getSelectionErrorRecoveryState(reason), error: reason })
          throw new Error(reason)
        }
        return { status: '完成' }
      },
      () => undefined
    )

    assert.deepEqual(started, [1, 2], reason)
    assert.deepEqual(checkpoints.get(1), { state: checkpointState, error: reason })
    assert.deepEqual(outcomes.map((item) => item.status), ['失败', '完成'])
  }
})

test('冷却恢复先重试限流账号，再按原规则继续其他账号', async () => {
  const started = []
  const outcomes = await runSequentialSelectionBatch(
    [
      { id: 2, name: '账号B', status: 'active' },
      { id: 4, name: '账号D', status: 'active' },
      { id: 3, name: '账号C', status: 'active' }
    ],
    async (account) => {
      started.push(account.id)
      return { status: '完成' }
    },
    () => undefined,
    4
  )

  assert.deepEqual(started, [4, 2, 3])
  assert.deepEqual(outcomes.map((outcome) => outcome.accountId), [4, 2, 3])
})

test('账号 A 部分完成且未显式允许续批时，账号 B 仍执行并保留 A 的说明', async () => {
  const batchAccounts = [accounts.find((account) => account.id === 1), accounts.find((account) => account.id === 2)]
  const started = []
  const outcomes = await runSequentialSelectionBatch(
    batchAccounts,
    async (account) => {
      started.push(account.id)
      if (account.id === 1) return { status: '部分完成', message: '当前账号选品失败，已保存检查点' }
      return { status: '完成' }
    },
    () => undefined
  )

  assert.deepEqual(started, [1, 2])
  assert.deepEqual(outcomes.map((item) => item.status), ['部分完成', '完成'])
  assert.equal(outcomes[0].message, '当前账号选品失败，已保存检查点')
})

test('重复触发批次复用当前任务，不会再次调用执行函数', async () => {
  let calls = 0
  let finish
  const runOnce = createSingleFlight(() => {
    calls += 1
    return new Promise((resolve) => { finish = resolve })
  })

  const first = runOnce()
  const second = runOnce()
  assert.equal(first, second)
  assert.equal(calls, 1)
  finish('完成')
  assert.equal(await first, '完成')

  const third = runOnce()
  assert.equal(calls, 2)
  finish('第二批完成')
  assert.equal(await third, '第二批完成')
})

test('人工勾选只作用于预览所属账号，其他账号使用各自自动精选', () => {
  const candidates = [
    { productId: '商品A-1', selected: true },
    { productId: '商品A-2', selected: false }
  ]
  const reviewed = new Set(['商品A-2'])

  assert.deepEqual(
    [...selectCandidateIdsForAccount(1, 1, reviewed, candidates)],
    ['商品A-2']
  )
  assert.deepEqual(
    [...selectCandidateIdsForAccount(2, 1, reviewed, candidates)],
    ['商品A-1']
  )
})

test('账号资源路径大小写或分隔符相同会被识别为冲突', () => {
  const conflicts = findAccountResourcePathConflicts([
    { accountId: 1, accountName: '账号A', browserProfilePath: 'D:/profiles/a/', downloadPath: 'D:/downloads/a' },
    { accountId: 2, accountName: '账号B', browserProfilePath: 'd:\\profiles\\A', downloadPath: 'D:\\downloads\\b' },
    { accountId: 3, accountName: '账号C', browserProfilePath: 'D:\\profiles\\c', downloadPath: 'D:\\downloads\\a\\' }
  ])

  assert.equal(conflicts.get(1)?.length, 2)
  assert.equal(conflicts.get(2)?.length, 1)
  assert.equal(conflicts.get(3)?.length, 1)
})

test('加车失败检查点恢复时按原候选 ID 重试加车', () => {
  const checkpoint = [{ productId: '原商品', cartAdded: false }]
  assert.deepEqual(getSelectionRecoveryMode('quota_cart', true, checkpoint), {
    resumeAfterCart: false,
    resumeCart: true
  })
  assert.deepEqual(getSelectionRecoveryMode('video_pending', true, checkpoint), {
    resumeAfterCart: false,
    resumeCart: true
  })
})

test('已确认加车的检查点继续后续阶段且不重新加车', () => {
  const checkpoint = [{ productId: '原商品', cartAdded: true }]
  assert.deepEqual(getSelectionRecoveryMode('quota_cart', true, checkpoint), {
    resumeAfterCart: true,
    resumeCart: false
  })
  assert.deepEqual(getSelectionRecoveryMode('video_pending', true, checkpoint), {
    resumeAfterCart: true,
    resumeCart: false
  })
})

test('冲突的完整类目设置可按 cart_pending 已选商品来源收窄到唯一末级路径', () => {
  const savedSelection = {
    level1: ['9', '13', '16'],
    level2: ['1000000724'],
    level3: ['1000000724__RC_CASCADER_SPLIT__1000009094']
  }
  const originalPlan = buildSelectionCategoryPlan(savedSelection, recoveryCategoryTree)
  assert.ok(originalPlan.conflicts.length > 0)

  const result = resolveRecoveryCategorySelection([{
    cardIndex: 14,
    productId: '3794586512230842386',
    sourceCategorySelection: {
      level1: ['13'],
      level2: ['1000000724'],
      level3: ['1000000724__RC_CASCADER_SPLIT__1000009094']
    }
  }], [14], recoveryCategoryTree)

  assert.deepEqual(result.selection, {
    level1: ['13'],
    level2: ['1000000724'],
    level3: ['1000000724__RC_CASCADER_SPLIT__1000009094']
  })
  assert.equal(buildSelectionCategoryPlan(result.selection, recoveryCategoryTree).queryCount, 1)
  assert.deepEqual(savedSelection.level1, ['9', '13', '16'])
})

test('恢复多个候选时保留每个已选商品的有效来源末级类目', () => {
  const result = resolveRecoveryCategorySelection([
    {
      cardIndex: 14,
      productId: 'product-ice-cream',
      sourceCategorySelection: {
        level1: ['13'], level2: ['1000000724'],
        level3: ['1000000724__RC_CASCADER_SPLIT__1000009094']
      }
    },
    {
      cardIndex: 18,
      productId: 'product-nuts',
      sourceCategorySelection: {
        level1: ['13'], level2: ['1000000724'],
        level3: ['1000000724__RC_CASCADER_SPLIT__1000000728']
      }
    }
  ], [14, 18], recoveryCategoryTree)

  assert.deepEqual(result.selection?.level3, [
    '1000000724__RC_CASCADER_SPLIT__1000009094',
    '1000000724__RC_CASCADER_SPLIT__1000000728'
  ])
  assert.equal(buildSelectionCategoryPlan(result.selection, recoveryCategoryTree).queryCount, 2)
})

test('缺失、重复或与目录冲突的候选来源路径会阻止恢复查询', () => {
  const valid = {
    cardIndex: 14,
    productId: 'original-product',
    sourceCategorySelection: {
      level1: ['13'], level2: ['1000000724'],
      level3: ['1000000724__RC_CASCADER_SPLIT__1000009094']
    }
  }

  assert.match(resolveRecoveryCategorySelection([
    { cardIndex: 14, productId: 'original-product' }
  ], [14], recoveryCategoryTree).error, /缺少来源类目/)
  assert.match(resolveRecoveryCategorySelection([valid], [14, 15], recoveryCategoryTree).error, /找不到索引/)
  assert.match(resolveRecoveryCategorySelection([
    { ...valid, sourceCategorySelection: {
      level1: ['16'], level2: ['1000000724'],
      level3: ['1000000724__RC_CASCADER_SPLIT__1000009094']
    } }
  ], [14], recoveryCategoryTree).error, /无法映射到唯一查询路径/)
})


test('加车回执立即按批次账号商品去重，拒绝失败、预览和其他账号事件', () => {
  const start = settingsViewSource.indexOf('function recordLiveCartReceipt(')
  const end = settingsViewSource.indexOf('function liveConsumerStage(', start)
  const emitted = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const progress = { value: { mode: 'batch', state: 'running', accountId: 2 } }
  const active = { value: 'batch-a' }
  const batch = { value: { batchId: 'batch-a' } }
  const receipts = { value: {} }
  const record = new Function('selectionProgress', 'activeSelectionRunBatchId', 'recoveryBatch', 'liveCartReceipts',
    emitted + '\nreturn recordLiveCartReceipt')(progress, active, batch, receipts)
  const event = { accountId: 2, stage: '加车回读已确认', productId: '3437416736280974914' }
  record({ ...event, stage: '开始加车' })
  record({ ...event, accountId: 3 })
  assert.deepEqual(receipts.value, {})
  record(event)
  record(event)
  record({ ...event, productId: '3820927851633443249' })
  assert.equal(receipts.value['batch-a:2'].length, 2)
  progress.value.mode = 'preview'
  record({ ...event, productId: '3707706438580306304' })
  progress.value.mode = 'batch'
  batch.value.batchId = 'batch-b'
  record({ ...event, productId: '3707706438580306304' })
  assert.equal(receipts.value['batch-a:2'].length, 2)
})

test('来源筛选提示只在消费候选池阶段改为定位加车，采集和预览保持原提示', () => {
  const start = settingsViewSource.indexOf('function liveConsumerStage(')
  const end = settingsViewSource.indexOf('\n}', start) + 2
  const emitted = ts.transpileModule(settingsViewSource.slice(start, end), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  const progress = { value: { mode: 'batch' } }
  const phase = { value: 'account' }
  const present = new Function('selectionProgress', 'batchProgressPhase', 'candidatePoolProgress',
    emitted + '\nreturn liveConsumerStage')(progress, phase, { value: {} })
  assert.match(present('应用当前类目及商品筛选'), /定位候选池商品.*加车/)
  assert.equal(present('商品详情图转视频'), '商品详情图转视频')
  phase.value = 'pool'
  assert.equal(present('应用当前类目及商品筛选'), '应用当前类目及商品筛选')
  phase.value = 'account'
  progress.value.mode = 'preview'
  assert.equal(present('应用当前类目及商品筛选'), '应用当前类目及商品筛选')
})


function poolResumeFixture() {
  const section=(start,end)=>{
    const from=settingsViewSource.indexOf(start),to=settingsViewSource.indexOf(end,from)
    assert.ok(from>=0&&to>from,start);return settingsViewSource.slice(from,to)
  }
  const compiled=ts.transpileModule([
    section('function clearCandidatePoolResumeTimer(', 'function clearSelectionRefillTimer('),
    section('async function canResumePendingCandidatePool(', 'function cooldownAutoResumeDecision('),
    section('async function startSelection(', 'async function loadDailySelectionSchedule(')
  ].join('\n'),{compilerOptions:{target:ts.ScriptTarget.ES2022}}).outputText
  return new Function('NativeDate','setImmediate',`
    let clock=1_000_000;
    class Date extends NativeDate {constructor(...args){super(...(args.length?args:[clock]));}static now(){return clock;}}
    const ref=value=>({value});
    const pool={status:'collecting',target:80,rows:Array.from({length:50},(_,i)=>({productId:String(i)})),collectorAccountIds:[1],sourceState:{autoResumeAllowed:true,collectors:{}}};
    const batch={batchId:'batch',state:'needs_retry',accounts:[{accountId:1,state:'queued'}],payload:{candidatePool:pool}};
    const recoveryBatch=ref(batch),selectionWorkflowMode=ref('pool'),manualPauseRequested=ref(false),loginPreflight=ref(null),busy=ref(false),error=ref('');
    const candidatePoolResumeStatus=ref(''),selectionCooldownRemaining=ref(0),cooldownAutoResumeIntent=ref(null),autoResumeAccountId=ref(null);
    const recoverySelectionBatchId=ref(null),recoverySelectedAccountIds=ref([]);
    const loginLostCollectorBatchId=ref(null),loginLostCollectorIds=new Set();
    const props={dialogOnly:false};let sessionSelectionBatchId='batch',selectionViewUnmounted=false;
    let candidatePoolResumeTimer=null,candidatePoolLoginWaitBatchId=null,automaticPoolResumeBatchId=null;
    let automaticResumeBatchId=null,automaticResumeAccountId=null,automaticRefillBatchId=null,automaticRefillAccountId=null;
    let selectionCooldownTimer=null,selectionCooldownDeadline=null,selectionStartUserInitiated=false;
    const selectionCooldownArmed=ref(false),CANDIDATE_POOL_READ_INTERVAL_MS=10_000;
    const timers=new Map(),calls=[];let seq=0,zeroPasses=0,readFailures=0,duringRead=null,consumerCalls=0,checkpointBlocked=false;
    const window={setTimeout(fn,delay){const id=++seq;timers.set(id,{fn,delay});return id;},clearTimeout(id){timers.delete(id);},clearInterval(){},api:{selectionCooldown:{cancel:async()=>{}}}};
    const manualPausePending=()=>manualPauseRequested.value||batch.payload.manualPause?.active===true;
    const batchIsManuallyPaused=item=>item?.payload.manualPause?.active===true;
    const hasStartedSelectionConsumer=item=>item.consumerStarted===true;
    const hasStaleReadyPoolAccount=()=>false,requiresManualAccountRecovery=()=>false;
    const freshPublishRecoveryBlock=()=>checkpointBlocked?'checkpoint pending':'';
    const candidatePoolRateLimitDeadline=item=>item.sourceState.rateLimitDeadline??0;
    const safeCandidateCollectorErrorDetail=String,conciseFailureMessage=String,eligibleBatchPoolRows=item=>item.rows;
    const clearAutoResumeTimer=()=>{},traceSelectionCooldown=()=>{},showSavedPoolCheckpoint=()=>{};
    const runRecovery=async args=>{
      if(args[1]==='logs')return{runLogs:[]};
      if(args[1]!=='latest')throw Error('unexpected command');
      if(readFailures-->0)throw Error('fixture temporary checkpoint read');
      duringRead?.();return{batch:recoveryBatch.value};
    };
    function runSelectionBatchOnce(){
      busy.value=true;error.value='';
      return Promise.resolve().then(()=>{
        const mode=selectionWorkflowMode.value;calls.push({mode,batchId:recoveryBatch.value.batchId,count:pool.rows.length});
        if(mode==='pool'){
          if(zeroPasses>0)zeroPasses--;
          else {const goal=Math.min(80,pool.rows.length+10);while(pool.rows.length<goal)pool.rows.push({productId:String(pool.rows.length)});}
          if(pool.rows.length>=80)pool.status='ready';
        } else if(pool.rows.length>=80){consumerCalls++;batch.consumerStarted=true;batch.state='completed';batch.accounts[0].state='completed';}
        busy.value=false;
      });
    }
    ${compiled}
    return {pool,batch,recoveryBatch,selectionWorkflowMode,manualPauseRequested,loginPreflight,busy,error,candidatePoolResumeStatus,calls,
      get consumerCalls(){return consumerCalls;},get timer(){return timers.get(candidatePoolResumeTimer);},get timerCount(){return timers.size;},
      schedule:()=>scheduleCandidatePoolResume(batch,pool),start:()=>startSelection(true),
      set zeroPasses(value){zeroPasses=value;},set readFailures(value){readFailures=value;},set duringRead(value){duringRead=value;},
      set unmounted(value){selectionViewUnmounted=value;},set checkpointBlocked(value){checkpointBlocked=value;},
      async tick(){const id=candidatePoolResumeTimer,t=timers.get(id);if(!t)throw Error('no timer');timers.delete(id);clock+=t.delay;t.fn();await new Promise(setImmediate);}
    };
  `)(Date,setImmediate)
}

test('未满池：原批次连续自动补采，达到完整80件后才通过原入口交接一次',async()=>{
  const f=poolResumeFixture();f.schedule()
  assert.equal(f.timer.delay,10_000);assert.match(f.candidatePoolResumeStatus.value,/50\/80.*下次自动续采/)
  for(let i=0;i<3;i++){await f.tick();if(i<2){assert.equal(f.consumerCalls,0);assert.equal(f.timerCount,1)}}
  assert.equal(f.pool.rows.length,80);assert.equal(f.consumerCalls,1);assert.equal(f.timerCount,0)
  assert.deepEqual(f.calls.map(x=>x.mode),['pool','pool','pool','selection'])
  assert.ok(f.calls.every(x=>x.batchId==='batch'))
})

test('继续选品切换模式后，未满池仍只接回准备，不提前消费或要求再次点击',async()=>{
  const f=poolResumeFixture();f.selectionWorkflowMode.value='selection';await f.start()
  assert.equal(f.consumerCalls,0);assert.equal(f.timerCount,1)
  await f.tick();assert.equal(f.calls.at(-1).mode,'pool');assert.equal(f.pool.rows.length,60);assert.equal(f.consumerCalls,0)
})

test('普通一轮无新增且内部没安排定时器，外层仍补回唯一续采安排',async()=>{
  const f=poolResumeFixture();f.zeroPasses=1;await f.start()
  assert.equal(f.pool.rows.length,50);assert.equal(f.timerCount,1)
  await f.tick();assert.equal(f.timerCount,1);assert.equal(f.consumerCalls,0)
})

test('暂时忙碌与检查点读取失败保留自动接力，不重建批次',async()=>{
  const f=poolResumeFixture();f.schedule();f.busy.value=true;await f.tick()
  assert.equal(f.calls.length,0);assert.equal(f.timerCount,1)
  f.busy.value=false;f.readFailures=1;await f.tick();assert.equal(f.timerCount,1);assert.equal(f.calls.length,0)
  await f.tick();assert.equal(f.calls.length,1);assert.equal(f.calls[0].batchId,'batch');assert.equal(f.timerCount,1)
})

test('来源已有重试时间时显示真实下一次排期，不缩短现有等待',async()=>{
  const f=poolResumeFixture();f.pool.sourceState.collectors[1]={ruleStates:{square:{nextRetryAt:new Date(1_000_000+300_000).toISOString()}}}
  f.schedule();assert.equal(f.timer.delay,300_000);assert.match(f.candidatePoolResumeStatus.value,/下次自动续采/)
  assert.equal(f.calls.length,0)
})

test('手动暂停、登录验证码、人工核查和关闭页面均不自动执行',async()=>{
  for(const kind of ['manual','persisted','login','verification','blocked','checkpoint','unmounted']){
    const f=poolResumeFixture();f.schedule()
    if(kind==='manual')f.manualPauseRequested.value=true
    if(kind==='persisted')f.batch.payload.manualPause={active:true}
    if(kind==='login'||kind==='verification')f.loginPreflight.value={accounts:[{state:kind}]}
    if(kind==='blocked')f.pool.sourceState.autoResumeAllowed=false
    if(kind==='checkpoint')f.checkpointBlocked=true
    if(kind==='unmounted')f.unmounted=true
    await f.tick();assert.equal(f.calls.length,0,kind);assert.equal(f.timerCount,0,kind)
    if(kind==='login'||kind==='verification')assert.match(f.candidatePoolResumeStatus.value,/登录.*验证/)
  }
})

test('旧批次回调不启动新批次，已启动消费账号也不被切回初始准备',async()=>{
  const f=poolResumeFixture();f.schedule();f.recoveryBatch.value={...f.batch,batchId:'new-batch'};await f.tick()
  assert.equal(f.calls.length,0);assert.equal(f.timerCount,0)
  const active=poolResumeFixture();active.selectionWorkflowMode.value='selection';active.batch.consumerStarted=true;active.schedule()
  assert.equal(active.timerCount,0);assert.equal(active.calls.length,0)
})


test('失效定时器回调不会清掉后来安排的续采或重复执行',async()=>{
  const f=poolResumeFixture();f.schedule();const old=f.timer
  f.schedule();old.fn();await new Promise(setImmediate)
  assert.equal(f.timerCount,1);assert.equal(f.calls.length,0)
  await f.tick();assert.equal(f.calls.length,1);assert.equal(f.timerCount,1)
})

test('读取检查点期间发生登录验证、手动暂停或检查点待核查，执行前再次停住',async()=>{
  for(const kind of ['login','pause','checkpoint','batch']){
    const f=poolResumeFixture();f.schedule();f.duringRead=()=>{
      if(kind==='login')f.loginPreflight.value={accounts:[{state:'verification'}]}
      if(kind==='pause')f.manualPauseRequested.value=true
      if(kind==='checkpoint')f.checkpointBlocked=true
      if(kind==='batch')f.recoveryBatch.value={...f.batch,batchId:'replacement'}
    }
    await f.tick();assert.equal(f.calls.length,0,kind);assert.equal(f.timerCount,0,kind)
  }
})
