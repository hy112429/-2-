import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/renderer/src/utils/selection_error_ux.ts', import.meta.url), 'utf8')
const settingsView = await readFile(new URL('../src/renderer/src/components/SelectionSettingsView.vue', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const moduleValue = { exports: {} }
new Function('exports', 'require', 'module', compiled)(moduleValue.exports, () => undefined, moduleValue)
const { toUserSelectionError, toUserSelectionMessage } = moduleValue.exports
const navigationMessage = '百应工作台未能通过官方导航进入选品广场，登录状态无法确认（BaiyingCollectorPageBlocked: BAIYING_COLLECTOR_PAGE_BLOCKED：点击百应「选品」导航失败（TimeoutError，有其他元素挡住了点击位置）。当前页面：buyin.jinritemai.com/dashboard。）。'

test('11001 映射为限流说明并保留倒计时，不泄露 IPC 和 Trace', () => {
  const result = toUserSelectionError(
    "Error invoking remote method 'browser:runBaiyingSelection': material_list 11001，冷却剩余 42 秒。 Trace ID: abc"
  )
  assert.equal(result.classification, 'BAIYING_RATE_LIMIT')
  assert.match(result.userMessage, /约 42 秒后可继续选品/)
  assert.doesNotMatch(result.userMessage, /Error invoking|browser:|Trace|material_list/)
  assert.match(result.diagnostic, /Trace ID: abc/)
})

test('11001 冷却结束时提供可继续选品的业务提示', () => {
  const result = toUserSelectionError({ code: 11001, cooldownRemaining: 0, message: '业务错误' })
  assert.match(result.userMessage, /冷却已结束，可以继续选品/)
  assert.equal(toUserSelectionError({ classification: 'BAIYING_RATE_LIMIT', cooldownRemaining: 23 }).cooldownSeconds, 23)
  const diagnosticOnly = toUserSelectionError({ message: '选品未完成', diagnostic: 'BAIYING_RATE_LIMIT，冷却剩余 17 秒' })
  assert.equal(diagnosticOnly.classification, 'BAIYING_RATE_LIMIT')
  assert.match(diagnosticOnly.userMessage, /约 17 秒后可继续选品/)
})

test('选品太多、请求过多和常见频控文案统一识别为百应限流', () => {
  for (const message of [
    '百应提示：选品太多，请稍后再试',
    '接口请求过多，请等待冷却后继续',
    '请求频繁，请稍后重试',
    'Too many requests, please wait 30 seconds'
  ]) {
    const result = toUserSelectionError(message)
    assert.equal(result.classification, 'BAIYING_RATE_LIMIT', message)
    assert.match(result.userMessage, /百应暂时限流/)
    assert.doesNotMatch(result.userMessage, /Error invoking|browser:|Trace|IPC/i)
  }
})

test('验证码、登录和浏览器断连映射为换号可读文案', () => {
  const cases = [
    ['百应要求手动完成滑块验证', 'ACCOUNT_SWITCH_CAPTCHA', /验证码|安全验证/],
    ['当前账号创作者中心尚未登录', 'ACCOUNT_SWITCH_LOGIN', /登录状态/],
    ['托管 Chrome 已关闭，CDP 连接失效', 'ACCOUNT_SWITCH_DISCONNECT', /浏览器连接已断开/]
  ]
  for (const [message, classification, phrase] of cases) {
    const result = toUserSelectionError(`Error invoking remote method 'browser:runBaiyingSelection': ${message}. Trace ID: hidden`)
    assert.equal(result.classification, classification, message)
    assert.match(result.userMessage, phrase)
    assert.match(result.userMessage, /停止该账号并继续其他账号/)
    assert.doesNotMatch(result.userMessage, /Error invoking|browser:|Trace|IPC|CDP/i)
  }
})

test('登录和连接状态分类可与限流分类区分', () => {
  assert.equal(toUserSelectionError('LOGIN_OR_PAGE_STATE_UNCONFIRMED').classification, 'LOGIN_OR_PAGE_STATE_UNCONFIRMED')
  assert.equal(toUserSelectionError('Too many requests 11001, wait for cooldown').classification, 'BAIYING_RATE_LIMIT')
})

test('百应导航遮挡从普通预检未知状态中识别，明确登录和验证提示优先', () => {
  const result = toUserSelectionError(navigationMessage)
  assert.equal(result.classification, 'BAIYING_NAVIGATION_BLOCKED')
  assert.match(result.userMessage, /导航受遮挡/)
  assert.match(result.diagnostic, /挡住了点击位置/)
  assert.equal(toUserSelectionError('百应工作台已打开，登录状态暂时无法确认。').classification, 'ACCOUNT_SWITCH_LOGIN')
  assert.equal(toUserSelectionError(`${navigationMessage} 创作者中心尚未登录`).classification, 'ACCOUNT_SWITCH_LOGIN')
  assert.equal(toUserSelectionError(`${navigationMessage} 页面要求安全验证`).classification, 'ACCOUNT_SWITCH_CAPTCHA')
  assert.equal(toUserSelectionError(`${navigationMessage} 百应访问权限不足`).classification, 'ACCOUNT_PERMISSION')
})

test('预检遮挡保留已加车检查点并继续下一账号，批次保持待续跑', async () => {
  const viewScript = settingsView.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)?.[1] ?? ''
  const viewAst = ts.createSourceFile('SelectionSettingsView.ts', viewScript, ts.ScriptTarget.ES2022, true)
  const names = ['isBaiyingNavigationBlocked', 'getAccountSwitchFailure', 'createAccountSwitchFailure',
    'collectAccountSwitchFailures', 'accountManualAction', 'isConfirmedLoginLostReason']
  const preflightCode = names.map(name => {
    const fn = viewAst.statements.find(node => ts.isFunctionDeclaration(node) && node.name?.text === name)
    assert.ok(fn, name)
    return fn.getText(viewAst)
  }).join('\n')
  const selectionBatchSource = await readFile(new URL('../src/renderer/src/utils/selection_batch.ts', import.meta.url), 'utf8')
  const selectionBatch = { exports: {} }
  new Function('exports', 'require', 'module', ts.transpileModule(selectionBatchSource, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
  }).outputText)(selectionBatch.exports, () => moduleValue.exports, selectionBatch)
  const { getSelectionBatchFinalState, isUnconfirmedLoginFalseNegative, runSequentialSelectionBatch,
    selectionRefillDelayMinutes, MAX_SELECTION_REFILL_ROUNDS } = selectionBatch.exports
  const blocked = { accountId: 1, accountName: '甲', baiying: { state: 'unknown', message: navigationMessage },
    creatorCenter: { state: 'logged_in', message: '' } }
  let reported = blocked
  const loginPreflight = { value: null }
  const { collectAccountSwitchFailures } = new Function('deps', `
    const { toUserSelectionError, toUserSelectionMessage, loginPreflight, isUnconfirmedLoginFalseNegative, checkLoginTargets } = deps
    const loginTargetsPassed = results => results.every(row => row.baiying.state === 'logged_in' && row.creatorCenter.state === 'logged_in')
    const loginPreflightFingerprint = () => 'fixture'
    const isBaiyingCooldownClassification = value => ['BAIYING_RATE_LIMIT', 'BAIYING_NETWORK_ERROR', 'BAIYING_11001_UNCONFIRMED'].includes(value)
    const selectionProgress = { value: null }
    let verifiedLoginPreflight = null
    ${ts.transpileModule(preflightCode, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText}
    return { collectAccountSwitchFailures }
  `)({ toUserSelectionError, toUserSelectionMessage, loginPreflight, isUnconfirmedLoginFalseNegative,
    checkLoginTargets: async () => [reported] })
  const failures = await collectAccountSwitchFailures([blocked], 'fixture-batch', false, true)
  const switchFailure = failures.get(1)
  assert.equal(switchFailure.classification, 'BAIYING_NAVIGATION_BLOCKED')
  assert.equal(loginPreflight.value, null)

  const branchStart = "} else if (switchFailure?.classification === 'BAIYING_NAVIGATION_BLOCKED') {"
  const start = settingsView.indexOf(branchStart)
  assert.ok(start >= 0)
  const body = settingsView.slice(start + branchStart.length, settingsView.indexOf('} else if (waitingForLogin || switchFailure)', start))
  const recoverAccount = new Function('deps', `
    const { switchFailure, task, account, persist, appendAccountLog, safeCandidateCollectorErrorDetail, navigationDeferredAccounts } = deps
    return (async () => {
      let keepBrowserOpenForLogin = true
      const accountOutcome = await (async () => { ${body} })()
      return { accountOutcome, keepBrowserOpenForLogin }
    })()
  `)
  const task = { state: 'in_progress', stage: 'video_pending', completed: [{ productId: '123456789', cartAdded: true }] }
  const navigationDeferredAccounts = new Set()
  const started = []
  const outcomes = await runSequentialSelectionBatch([
    { id: 1, name: '甲', status: 'active' }, { id: 2, name: '乙', status: 'active' }
  ], async (account) => {
    started.push(account.id)
    if (account.id === 2) return { status: '完成' }
    const result = await recoverAccount({ switchFailure, task, account, navigationDeferredAccounts,
      persist: async (patch) => { Object.assign(task, patch) }, appendAccountLog: async () => {},
      safeCandidateCollectorErrorDetail: detail => detail })
    assert.equal(result.keepBrowserOpenForLogin, false)
    return result.accountOutcome
  }, () => {}, null, true)
  assert.deepEqual(started, [1, 2])
  assert.deepEqual(outcomes.map(row => row.status), ['部分完成', '完成'])
  assert.deepEqual([...navigationDeferredAccounts], [1])
  assert.equal(task.stage, 'video_pending')
  assert.deepEqual(task.completed, [{ productId: '123456789', cartAdded: true }])
  assert.equal(getSelectionBatchFinalState([task, { state: 'completed', error: '' }]), 'needs_retry')
  const refillStart = settingsView.indexOf('const previousRound =', settingsView.indexOf('for (const outcome of outcomes)'))
  assert.ok(refillStart >= 0)
  const refillCode = settingsView.slice(refillStart, settingsView.indexOf('const waitingOnPublication =', refillStart))
  const refillLog = []
  const nextRefillMinutes = new Function('deps', `
    const { task, toUserSelectionError, selectionRefillDelayMinutes, MAX_SELECTION_REFILL_ROUNDS, persistAccount, runRecovery } = deps
    return (async () => {
      const batchId = 'fixture-batch'
      const contexts = new Map()
      for (const task of [deps.task]) {
        ${refillCode}
        return minutes
      }
      return null
    })()
  `)
  const refillDeps = { task, toUserSelectionError, selectionRefillDelayMinutes, MAX_SELECTION_REFILL_ROUNDS,
    persistAccount: async (row, patch) => Object.assign(row, patch), runRecovery: async (args, entry) => refillLog.push(entry) }
  const delays = []
  for (let previous = 0; previous <= 5; previous++) {
    task.sourcePoolState = { refillRound: previous, refillRetryAt: '2026-12-02T00:00:00Z', otherCheckpoint: true }
    delays.push(await nextRefillMinutes(refillDeps))
  }
  assert.deepEqual(delays, [1, 2, 4, 8, 15, null])
  assert.equal(task.sourcePoolState.refillRetryAt, undefined)
  assert.equal(task.sourcePoolState.otherCheckpoint, true)
  assert.equal(refillLog[0].code, 'WARNING_ACCOUNT_REFILL_LIMIT_REACHED')
  assert.match(settingsView, /requestedRefillAccountId === account.accountId[\s\S]{0,130}BAIYING_NAVIGATION_BLOCKED/)

  reported = { ...blocked, creatorCenter: { state: 'login_required', message: '创作者中心尚未登录' } }
  assert.equal((await collectAccountSwitchFailures([blocked], 'fixture-batch', false, true)).size, 0)
  assert.deepEqual(loginPreflight.value.accounts, [reported])
})

test('筛选和页面状态按 classification 映射为业务可读文案', () => {
  assert.equal(
    toUserSelectionMessage({ classification: 'CATEGORY_FILTER_APPLY_FAILED', message: "Error invoking remote method 'browser:runBaiyingSelection'" }),
    '百应筛选条件经过自动重试仍未确认，请检查当前筛选项后启动新批次。'
  )
  assert.equal(
    toUserSelectionMessage({ classification: 'LOGIN_OR_PAGE_STATE_UNCONFIRMED', message: 'Locator.click timeout' }),
    '该账号登录状态或页面无法确认，本轮已停止该账号并继续其他账号；请检查该账号专属浏览器后再恢复。'
  )
})

test('普通中文业务进度原样显示，未知技术异常隐藏在诊断详情', () => {
  assert.equal(toUserSelectionMessage('正在读取当前账号的候选商品'), '正在读取当前账号的候选商品')
  const result = toUserSelectionError(new Error('TimeoutError: internal failure'))
  assert.equal(result.userMessage, '选品未完成，请查看诊断详情后重试。')
  assert.match(result.diagnostic, /TimeoutError: internal failure/)
})

test('选品通知、进度和结果绑定映射文案，冷却后有恢复入口', () => {
  assert.match(settingsView, /notifyGlobal\(presentation\.userMessage/)
  assert.match(settingsView, /selectionProgressPresentation\.userMessage/)
  assert.match(settingsView, /selectionErrorPresentation\.userMessage/)
  assert.match(settingsView, /selectionNoticePresentation\.userMessage/)
  assert.match(settingsView, /冷却中（\$\{selectionCooldownRemaining\} 秒）/)
  assert.match(settingsView, /'继续选品'/)
  assert.match(settingsView, /saveCandidateFetchRateLimitCheckpoint/)
  assert.match(settingsView, /evaluateSelectionCooldownResume/)
  assert.match(settingsView, /scheduleCooldownAutoResume/)
  assert.match(settingsView, /requestedAutoResumeBatchId/)
  assert.match(settingsView, /requestedAutoResumeAccountId/)
  assert.match(settingsView, /const runSelectionBatchOnce = createSingleFlight\(runSelectionBatch\)/)
  assert.match(settingsView, /冷却已结束，正在从保存的检查点自动继续/)
  const unmountHook = settingsView.slice(settingsView.indexOf('onUnmounted(() =>'))
  assert.match(unmountHook, /clearAutoResumeTimer\(\)/)
})

test('账号级验证保留人工处理状态后交给串行调度器，候选预览失败可排除单账号', () => {
  const preflightStart = settingsView.indexOf('let switchFailure = loginFailures.get(account.id)')
  const accountPreflight = settingsView.slice(
    preflightStart,
    settingsView.indexOf("code: 'INFO_ACCOUNT_STARTED'", preflightStart)
  )
  assert.match(accountPreflight, /const retried = await checkLoginTargets\(\[target\], false\)/)
  assert.match(accountPreflight, /state: switchFailure\?\.manualAction \? 'needs_retry' : 'failed'/)
  assert.match(accountPreflight, /await markManualAction\(switchFailure.manualAction, 'preflight'\)/)
  assert.match(accountPreflight, /return \{ status: '部分完成', message: reason, continueBatch: true \}/)

  const outcomeStart = settingsView.indexOf('const accountUnavailable = Boolean(manualAction)', preflightStart)
  const outcomeEnd = settingsView.indexOf('if (browserCloseFailure)', outcomeStart)
  const failureHandling = settingsView.slice(outcomeStart, outcomeEnd)
  assert.match(failureHandling, /state: accountUnavailable && !manualAction \? 'failed' : 'needs_retry'/)
  assert.match(failureHandling, /accountFailure = null/)
  assert.match(failureHandling, /continueBatch: true/)
  assert.match(failureHandling, /await window.api.browser.closeAccount\(/)
  assert.match(settingsView, /account\.stage === 'video_pending' && error\.startsWith\('CREATOR_FRESH_SUBMISSION_UNCERTAIN：'\)/)
  assert.match(settingsView, /account\.state === 'failed' && !savedSubmissionReview && !requiresManualAccountRecovery\(account\)/)
  assert.match(settingsView, /!isAutomaticRecovery \|\| !requiresManualAccountRecovery\(account\)/)

  const candidateFailover = settingsView.slice(
    settingsView.indexOf('async function prepareBatchCandidatePlans('),
    settingsView.indexOf('async function prepareAccountRunContext(')
  )
  assert.match(candidateFailover, /ACCOUNT_SWITCH_CAPTCHA/)
  assert.match(candidateFailover, /ACCOUNT_SWITCH_LOGIN/)
  assert.match(candidateFailover, /ACCOUNT_SWITCH_DISCONNECT/)
  assert.match(candidateFailover, /accountSwitchFailures\.set\(account\.id/)
  assert.match(candidateFailover, /continue/)

  const accountRun = settingsView.slice(
    settingsView.indexOf('const switchItem = returned.find'),
    settingsView.indexOf("await persistStage('quota_cart'", settingsView.indexOf('const switchItem = returned.find'))
  )
  assert.match(accountRun, /manualAction === 'complete_baiying_verification'/)
  assert.match(accountRun, /state: 'failed', stage: failedStage/)
  assert.match(accountRun, /throw new Error\(reason\)/)

  const pendingCaptcha = settingsView.slice(
    settingsView.indexOf("if (item.manualAction === 'complete_baiying_verification' && !resumeAfterCart)"),
    settingsView.indexOf('if (resumeAfterCart && item.manualAction', settingsView.indexOf("if (item.manualAction === 'complete_baiying_verification' && !resumeAfterCart)"))
  )
  assert.match(pendingCaptcha, /state: 'failed', stage: 'video_pending'/)
  assert.match(pendingCaptcha, /throw new Error\(reason\)/)
})
