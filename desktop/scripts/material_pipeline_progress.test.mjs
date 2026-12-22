import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/renderer/src/components/MaterialPipelineProgress.vue', import.meta.url), 'utf8')
const script = source.split('<script setup lang="ts">')[1].split('</script>')[0].replace(/^import .*$/gm, '')
const compiled = ts.transpileModule(script, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
function fixture(accountId) {
  let mount, unmount, listener, resolve, reject, stopped = 0
  const snapshot = new Promise((yes, no) => { resolve = yes; reject = no })
  const client = new Function('ref', 'computed', 'onMounted', 'onBeforeUnmount', 'defineProps', 'window', compiled +
    '\nreturn {downloads,summary,visibleRows,detail,error,loading};')(
    value => ({ value }), get => ({ get value() { return get() } }),
    fn => { mount = fn }, fn => { unmount = fn }, () => ({ accountId }),
    { api: { assets: { downloadSnapshot: () => snapshot, onDownloadProgress: fn => {
      listener = fn; return () => { stopped++ }
    } } } }
  )
  mount()
  return {client, resolve, reject, update: value => listener(value), unmount, stopped: () => stopped}
}
const row = (id, extra = {}) => ({id, source:'postPublish', accountId:1, productId:'123', status:'downloading',
  completedCount:2, targetCount:5, updatedAt:1, ...extra})
const flush = () => new Promise(resolve => setImmediate(resolve))

test('下载事件先到、旧快照后到仍保留新进度；按账号隔离并处理删除', async () => {
  const h = fixture(1)
  h.update({revision:2,rows:[row('a',{completedCount:4}),row('other',{accountId:2})],removedIds:[]})
  h.resolve({revision:1,rows:[row('a')]}); await flush()
  assert.equal(h.client.summary.value.files,4)
  assert.equal(h.client.summary.value.products,1)
  h.update({revision:1,rows:[row('a')],removedIds:[]})
  assert.equal(h.client.summary.value.files,4)
  h.update({revision:3,rows:[],removedIds:['a']})
  assert.equal(h.client.summary.value.products,0)
})

test('快照比缓存事件新时不倒退，状态区分完成、待重试和需处理', async () => {
  const h=fixture()
  h.update({revision:1,rows:[row('a')],removedIds:[]})
  h.resolve({revision:3,rows:[row('a',{status:'completed',completedCount:5}),
    row('retry',{status:'retrying',retryAt:'2099-01-01T10:00:00',reason:'等待来源恢复'}),
    row('bad',{status:'partial'})]}); await flush()
  assert.deepEqual(h.client.summary.value,{products:3,active:1,completed:1,files:9,attention:1})
  const detail=h.client.detail(h.client.downloads.value[1])
  assert.match(detail,/2\/5/); assert.match(detail,/2099-01-01 10:00:00/)
  assert.match(detail,/等待来源恢复/)
  assert.doesNotMatch(detail,/%/)
})

test('进度读取失败仍能接收后续事件；离开页面取消订阅且不接受迟到快照', async () => {
  const h=fixture(); h.reject(new Error('isolated read failure')); await flush()
  assert.match(h.client.error.value,/不会重新发起下载/)
  h.update({revision:2,rows:[row('a')],removedIds:[]})
  assert.equal(h.client.summary.value.products,1)
  h.unmount(); assert.equal(h.stopped(),1)
  h.update({revision:3,rows:[],removedIds:['a']})
  assert.equal(h.client.summary.value.products,1)
  const late=fixture(); late.unmount(); late.resolve({revision:9,rows:[row('a')]}); await flush()
  assert.equal(late.client.summary.value.products,0)
})
