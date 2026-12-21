import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'
import { parse, compileScript } from '@vue/compiler-sfc'
import { renderToString } from '@vue/server-renderer'

const source = await readFile(new URL('../src/renderer/src/components/ProductSummary.vue', import.meta.url), 'utf8')
const selection = await readFile(new URL('../src/renderer/src/components/SelectionSettingsView.vue', import.meta.url), 'utf8')
const products = await readFile(new URL('../src/renderer/src/components/ProductListView.vue', import.meta.url), 'utf8')
const query = await readFile(new URL('../src/renderer/src/components/ProductQueryView.vue', import.meta.url), 'utf8')
const { descriptor } = parse(source)
const compiled = ts.transpileModule(compileScript(descriptor, { id: 'product-summary', inlineTemplate: true }).content, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const notifications = []
const module = { exports: {} }
new Function('require', 'module', 'exports', compiled)((name) => {
  if (name === 'vue') return vue
  assert.equal(name, '../utils/notifications')
  return { notifyGlobal: (...args) => notifications.push(args) }
}, module, module.exports)
const ProductSummary = module.exports.default
const fixture = { productId: '3829105980558409', title: '隔离测试商品' }
const render = (props = {}) => renderToString(vue.createSSRApp(ProductSummary, { ...fixture, ...props }))

function mount(props = {}) {
  const node = (type, text = '') => ({ type, text, props: {}, children: [], parent: null })
  const renderer = vue.createRenderer({
    createElement: node, createText: (text) => node('text', text), createComment: (text) => node('comment', text),
    setText: (item, text) => { item.text = text }, setElementText: (item, text) => { item.text = text; item.children = [] },
    patchProp: (item, key, _old, value) => { item.props[key] = value },
    insert(item, parent, anchor) {
      if (item.parent) item.parent.children.splice(item.parent.children.indexOf(item), 1)
      const index = anchor ? parent.children.indexOf(anchor) : -1
      parent.children.splice(index < 0 ? parent.children.length : index, 0, item)
      item.parent = parent
    },
    remove(item) { item.parent.children.splice(item.parent.children.indexOf(item), 1); item.parent = null },
    parentNode: (item) => item.parent, nextSibling: (item) => item.parent?.children[item.parent.children.indexOf(item) + 1]
  })
  const state = vue.reactive({ ...fixture, ...props })
  const root = node('root')
  const app = renderer.createApp({ render: () => vue.h(ProductSummary, state) })
  app.mount(root)
  const all = (item = root) => [item, ...item.children.flatMap((child) => all(child))]
  return { state, find: (predicate) => all().find(predicate), close: () => app.unmount() }
}

test('缺失数值不伪装成零，也不追加百分号或货币单位', async () => {
  for (const value of [null, undefined, '', '  ', NaN, Infinity, false, {}, []]) {
    const html = await render({ metrics: [{ label: '佣金', value, format: 'percent' }, { label: '价格', value, format: 'price' }] })
    assert.match(html, /未采集/)
    assert.doesNotMatch(html, /未采集%|-%|¥未采集|>0%|>¥0/)
  }
})

test('真实零值、金额、百分比及大数量保留各自含义', async () => {
  const html = await render({ metrics: [
    { label: '价格', value: 0, format: 'price' }, { label: '佣金', value: '0', format: 'percent' },
    { label: '月销', value: 1234567 }, { label: '体验分', value: 89.5 },
    { label: '佣金测试', value: 0.001, format: 'percent' }
  ] })
  for (const expected of ['¥0.00', '0%', '1,234,567', '89.5', '0.001%']) assert.ok(html.includes(expected), expected)
  assert.doesNotMatch(html, /未采集/)
})

test('完整名称、账号与来源可读，空名称有占位，文本自动转义', async () => {
  const title = '<script>测试</script>' + '很长的商品名称'.repeat(30)
  const html = await render({ title, accountName: '隔离账号', source: '联盟榜单' })
  assert.ok(html.includes('很长的商品名称'.repeat(30)))
  assert.match(html, /&lt;script&gt;/)
  assert.doesNotMatch(html, /<script>/)
  assert.match(html, /<details class="product-summary-name"/)
  assert.match(html, /隔离账号/)
  assert.match(html, /联盟榜单/)
  assert.match(await render({ title: '  ' }), /商品名称未采集/)
  assert.match(source, /\.product-summary-name\[open\] \.product-summary-title \{ display: block/)
})

test('图片错误立即回退占位，更换已有封面后恢复，图片仅懒加载', async () => {
  const item = mount({ coverUrl: 'https://fixture.invalid/old.png' })
  try {
    const img = item.find((node) => node.type === 'img')
    assert.equal(img.props.loading, 'lazy')
    img.props.onError()
    await vue.nextTick()
    assert.equal(item.find((node) => node.type === 'img'), undefined)
    assert.ok(item.find((node) => node.text === '图片不可用'))
    item.state.coverUrl = 'https://fixture.invalid/new.png'
    await vue.nextTick()
    assert.equal(item.find((node) => node.type === 'img').props.src, item.state.coverUrl)
    item.state.coverUrl = null
    await vue.nextTick()
    assert.ok(item.find((node) => node.text === '暂无图片'))
  } finally { item.close() }
})

test('复制ID和查看详情互不触发，剪贴板失败只提示，不启动业务', async () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
  const writes = []
  let unavailable = false
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { clipboard: {
    writeText: async (value) => { if (unavailable) throw Error('unavailable'); writes.push(value) }
  } } })
  let details = 0
  const item = mount({ details: true, onDetails: () => { details += 1 } })
  try {
    const copy = item.find((node) => node.type === 'button' && node.props['aria-label']?.startsWith('复制商品'))
    await copy.props.onClick({ stopPropagation() {} })
    assert.deepEqual(writes, [fixture.productId])
    assert.equal(details, 0)
    item.find((node) => node.type === 'button' && node.props['aria-label']?.startsWith('查看商品')).props.onClick({})
    assert.equal(details, 1)
    unavailable = true
    await copy.props.onClick({ stopPropagation() {} })
    assert.equal(details, 1)
    assert.match(notifications.at(-1)[0], /复制失败/)
    assert.doesNotMatch(source, /window\.api|runEngine|fetch\(|localStorage|setTimeout/)
  } finally {
    item.close()
    if (original) Object.defineProperty(globalThis, 'navigator', original)
    else delete globalThis.navigator
  }
})

test('候选、历史、预览与查询/列表使用同一组件，原操作及分页保留', () => {
  assert.equal((selection.match(/<ProductSummary\b/g) ?? []).length, 3)
  assert.equal((query.match(/<ProductSummary\b/g) ?? []).length, 2)
  assert.equal((products.match(/<ProductSummary\b/g) ?? []).length, 1)
  for (const action of ['runCart', 'createPublishTask', 'openMaterialRecords', 'saveEdit', 'deleteRow']) assert.ok(products.includes(action), action)
  assert.match(query, /@change="toggleCached\(p\.product_id\)"/)
  assert.match(query, /:disabled="!cachedHasVideo\(p\)"/)
  assert.match(query, /label="缓存商品" v-bind="cachedPage"/)
  assert.match(selection, /@details="openCandidateDetails\(item, \$event\)"/)
  assert.match(selection, /label="当前候选"/)
  assert.match(selection, /label="历史候选"/)
  assert.match(selection, /label="预览候选"/)
  assert.doesNotMatch(query, /foundProduct\.cos_ratio \?\? '-'/)
  const ast = ts.createSourceFile('products.ts', parse(products).descriptor.scriptSetup.content, ts.ScriptTarget.Latest, true)
  const helper = ast.statements.find((node) => ts.isFunctionDeclaration(node) && node.name.text === 'productSummaryMetrics')
  const code = ts.transpileModule(helper.getText(ast), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
  const metrics = new Function(`${code}; return productSummaryMetrics`)()({ candidateSnapshot: null })
  assert.equal(metrics.length, 4)
  assert.ok(metrics.every((metric) => metric.value === undefined), '旧商品缺少快照时只展示未采集，不阻塞列表')
})

test('每页一万条时仍按窗口渲染，行高与占位使用相同数值，首尾不漏行', () => {
  const ast = ts.createSourceFile('selection.ts', parse(selection).descriptor.scriptSetup.content, ts.ScriptTarget.Latest, true)
  const declarations = ast.statements.filter((node) => ts.isVariableStatement(node) && node.declarationList.declarations.some((entry) =>
    ['activePoolRowHeight', 'activePoolOverscanRows', 'activePoolWindow'].includes(entry.name.getText(ast))))
  assert.equal(declarations.length, 3)
  const code = ts.transpileModule(declarations.map((node) => node.getText(ast)).join('\n'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 }
  }).outputText
  for (const count of [0, 20, 10000]) {
    for (const position of [0, 47, 9999]) {
      const items = Array.from({ length: count }, (_, i) => ({ productId: String(i) }))
      const { window, height } = new Function('computed', 'activePoolPageItems', 'activePoolFirstVisibleRow', 'activePoolViewportRows',
        `${code}; return { window: activePoolWindow.value, height: activePoolRowHeight }`)(vue.computed,
        vue.ref(items), vue.ref(position), vue.ref(5))
      assert.equal(height, 136)
      assert.ok(window.items.length <= 15)
      assert.equal(window.start + window.items.length + window.trailingRows, count)
      if (count && position >= count - 1) assert.equal(window.items.at(-1).productId, String(count - 1))
    }
  }
  assert.match(selection, /height: activePoolWindow\.start \* activePoolRowHeight/)
  assert.match(selection, /height: activePoolWindow\.trailingRows \* activePoolRowHeight/)
})
