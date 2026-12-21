import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'
import { compile } from '@vue/compiler-dom'
import { parse, compileScript } from '@vue/compiler-sfc'
import { renderToString } from '@vue/server-renderer'

const files = ['PublishQueueView', 'AssetLibraryView', 'QianchuanPlansView', 'QianchuanWorkflowView',
  'QianchuanOverviewView', 'QianchuanPublishLogsView']
const pages = new Map(await Promise.all(files.map(async (name) => [name,
  await readFile(new URL(`../src/renderer/src/components/${name}.vue`, import.meta.url), 'utf8')])))
const summary = await readFile(new URL('../src/renderer/src/components/ProductSummary.vue', import.meta.url), 'utf8')
const descriptor = parse(summary).descriptor
const compiled = ts.transpileModule(compileScript(descriptor, { id: 'workflow-product', inlineTemplate: true }).content, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const module = { exports: {} }
new Function('require', 'module', 'exports', compiled)((name) => {
  if (name === 'vue') return vue
  assert.equal(name, '../utils/notifications')
  return { notifyGlobal() {} }
}, module, module.exports)

function findNodes(source, predicate) {
  const results = []
  function visit(node, ancestors = []) {
    if (predicate(node)) results.push({ node, ancestors })
    for (const child of node.children ?? []) visit(child, [...ancestors, node])
    for (const branch of node.branches ?? []) visit(branch, ancestors)
  }
  visit(parse(source).descriptor.template.ast)
  return results
}
const snippets = new Map([...pages].map(([name, source]) => [name,
  findNodes(source, (node) => node.type === 1 && node.tag === 'ProductSummary').map(({ node }) => node.loc.source)]))
const productId = '3829105980558409'
const title = '隔离演示商品名称'.repeat(8)

function context() {
  return {
    activeAccount: { name: '抖音账号甲' }, accountId: 1, activeAccounts: [{ id: 1, name: '抖音账号甲' }],
    accounts: [{ id: 1, name: '抖音账号甲' }],
    row: { productId, product_id: productId, product_name: title, productTitle: title,
      account_name: '抖音账号甲', accountName: '抖音账号甲', accountId: 1, source: 'cart', id: 7, identity: '抖音账号甲 · 广告主 1001' },
    item: { productId, title, productName: title, name: title, accountName: '抖音账号甲', accountId: 1,
      publishQueueId: 7, queueId: 7, candidate: { productId, productName: title },
      binding: { account_name: '抖音账号甲', principal_name: '千川主体甲', principal_account_id: 2 } },
    group: { productId, productName: title, advertiserId: '1001', status: 'published',
      binding: { account_name: '抖音账号甲' }, candidate: null,
      plans: [{ product_id: productId, product_name: title, remote_plan_id: 'remote-plan-1' }] },
    run: { productId, productName: title, accountId: 1, publishQueueId: 7, attemptCount: 0,
      reason: '等待处理', status: 'needs_review' },
    productStatusLabels: { published: '已发布' }, cartStatus: (value) => value,
    postPublishStatus: (value) => value, loadDetails() {}
  }
}
function freeze(value) {
  if (value && typeof value === 'object') { Object.values(value).forEach(freeze); Object.freeze(value) }
  return value
}
async function render(fragment, data = context()) {
  freeze(data)
  const before = JSON.stringify(data)
  const render = new Function('Vue', compile(fragment, { mode: 'function', prefixIdentifiers: true }).code)(vue)
  const app = vue.createSSRApp({
    components: { ProductSummary: module.exports.default }, setup: () => data, render
  })
  const warnings = []
  app.config.warnHandler = (message) => warnings.push(message)
  const html = await renderToString(app)
  assert.deepEqual(warnings, [], '真实摘要模板不能读取未绑定字段')
  assert.equal(JSON.stringify(data), before, '商品、队列、账号与计划记录保持只读')
  return html
}

test('六个页面十处摘要使用真实模板、已有字段渲染，不补抓商品信息', async () => {
  assert.deepEqual([...snippets.values()].map((items) => items.length), [2, 1, 1, 3, 2, 1])
  for (const [name, items] of snippets) {
    for (const snippet of items) {
      const html = await render(snippet)
      assert.ok(html.includes(productId), name)
      assert.ok(html.includes('抖音账号甲'), name)
      if (name === 'AssetLibraryView') {
        assert.match(html, /商品名称未采集/)
        assert.doesNotMatch(html, /展开或收起完整商品名称/)
      } else assert.ok(html.includes(title), name)
      assert.doesNotMatch(html, /<img/)
    }
  }
  assert.doesNotMatch(summary, /window\.api|runEngine|fetch\(|localStorage|setTimeout/)
})

test('缺少ID和名称的旧计划不复制分组名、计划名，也不假装商品已采集', async () => {
  const data = context()
  data.group = { productId: '计划 #77', productName: '旧计划名称', advertiserId: '', status: 'published',
    plans: [{ product_id: '', product_name: '', plan_name: '旧计划名称', remote_plan_id: '' }], candidate: null }
  const html = await render(snippets.get('QianchuanPlansView')[0], data)
  assert.match(html, /商品 ID 未记录/)
  assert.match(html, /商品名称未采集/)
  assert.match(html, /button[^>]+disabled/)
  assert.doesNotMatch(html, /计划 #77|旧计划名称|展开或收起完整商品名称/)
})

test('同商品的账号和广告主按当前记录分别展示，缺额和状态不冒充成功', async () => {
  const snippet = snippets.get('QianchuanPlansView')[0]
  const first = context()
  first.group.status = 'material'
  first.productStatusLabels = { material: '素材待补齐' }
  const second = context()
  second.activeAccounts = [{ id: 1, name: '抖音账号乙' }]
  second.group.advertiserId = '2002'
  const html1 = await render(snippet, first)
  const html2 = await render(snippet, second)
  assert.match(html1, /广告主 1001/)
  assert.match(html1, /素材待补齐/)
  assert.doesNotMatch(html1, /已发布/)
  assert.match(html2, /抖音账号乙/)
  assert.match(html2, /广告主 2002/)
  assert.doesNotMatch(html2, /抖音账号甲|广告主 1001/)
})

test('千川概览身份来自原记录字段，计划筛选、防重与已回读回执仍有效', () => {
  const ast = ts.createSourceFile('workflow.ts', parse(pages.get('QianchuanWorkflowView')).descriptor.scriptSetup.content,
    ts.ScriptTarget.Latest, true)
  const declaration = ast.statements.find((node) => ts.isVariableStatement(node) &&
    node.declarationList.declarations.some((entry) => entry.name.getText(ast) === 'overviewRows'))
  const code = ts.transpileModule(declaration.getText(ast), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const plan = { id: 1, product_id: productId, product_name: title, account_id: 1, publish_queue_id: 7,
    qianchuan_account_id: 2, advertiser_id: '1001', remote_plan_id: 'remote-plan-1' }
  const run = { publishQueueId: 7, accountId: 1, qianchuanAccountId: 2, productId, productName: title, status: 'material' }
  const get = new Function('computed', 'overviewTab', 'overviewPublished', 'overviewPlans', 'overviewRuns',
    'overviewAccountNames', 'hasVerifiedPlan', 'overviewPlanMetrics', 'overviewStatuses',
    `${code}; return overviewRows.value`)
  const evaluate = (tab, plans, runs) => get(vue.computed, vue.ref(tab), vue.ref(plans), vue.ref(plans),
    vue.ref(runs), vue.ref({ 1: '抖音账号甲' }), (item) => Boolean(item.remote_plan_id), () => '原计划指标', { material: '素材待补齐' })
  const published = evaluate('published', [plan], [run])
  assert.equal(published.length, 1)
  assert.equal(published[0].productId, productId)
  assert.equal(published[0].productTitle, title)
  assert.equal(published[0].state, '已发布')
  assert.match(published[0].detail, /remote-plan-1/)
  const pending = evaluate('pending', [{ ...plan, remote_plan_id: '', status: 'material' }], [run])
  assert.equal(pending.length, 1, '已有对应计划时不重复追加素材运行记录')
  assert.equal(pending[0].state, '素材待补齐')
  const empty = evaluate('pending', [], [{ ...run, productId: '', productName: '' }])
  assert.equal(empty[0].productId, '')
  assert.equal(empty[0].productTitle, '')
})

test('复制按钮不嵌套在原按钮或折叠标题内，记录仍有独立查看入口', () => {
  for (const [name, source] of pages) {
    for (const { ancestors } of findNodes(source, (node) => node.type === 1 && node.tag === 'ProductSummary')) {
      assert.ok(!ancestors.some((node) => ['button', 'a', 'label', 'summary'].includes(node.tag)), name)
    }
  }
  const logs = pages.get('QianchuanPublishLogsView')
  assert.match(logs, /<article v-for="item in items"/)
  assert.match(logs, /:aria-pressed="selectedKey === item.key" @click="loadDetails\(item\)">查看记录/)
  assert.match(logs, /@details="loadDetails\(item\)"/)
})

test('发布、下载和千川的确认守卫、进度、失败原因与分页入口保留', () => {
  const publish = pages.get('PublishQueueView')
  assert.match(publish, /v-if="!batchDeleteMode && canRetryManually\(row\)"/)
  assert.match(publish, /:disabled="batchDeleteRunning"/)
  assert.match(publish, /row\.platform_error/)
  assert.match(publish, /label="发布记录"/)
  const downloads = pages.get('AssetLibraryView')
  assert.match(downloads, /v-if="canRetryDownload\(row\)" v-model="selectedDownloadIds"/)
  assert.match(downloads, /@click="retryDownloads\(\[row\]\)"/)
  assert.match(downloads, /:value.attr="row.filePercent"/)
  assert.match(downloads, /v-if="row.reason" class="download-reason"/)
  assert.match(downloads, /v-for="entry in row.screening"/)
  const plans = pages.get('QianchuanPlansView')
  assert.match(plans, /@click="emit\('run-product', group.candidate.publishQueueId, group.candidate.accountId, group.candidate.qianchuanAccountId, group.candidate.productId\)"/)
  assert.match(plans, /@click="openSchedule\(group.candidate.publishQueueId, group.candidate.qianchuanAccountId\)"/)
  const workflow = pages.get('QianchuanWorkflowView')
  assert.match(workflow, /label="本轮执行进度" v-bind="executionPager"/)
  assert.match(workflow, /label="本轮执行预览"/)
  assert.match(workflow, /item\.remotePlanId/)
  assert.match(workflow, /item\.upload\?\.issues/)
})
