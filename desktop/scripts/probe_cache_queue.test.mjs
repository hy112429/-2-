import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readFile, mkdtemp, rm } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { createRequire } from 'node:module'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { tmpdir } from 'node:os'
import { join, resolve, relative, isAbsolute, sep } from 'node:path'
import ts from 'typescript'

const require = createRequire(import.meta.url)
const source = await readFile(new URL('../src/main/probe.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const url = 'https://buyin.jinritemai.com/synthetic/selection_square'
const pid = i => String(3800000000000000000n + BigInt(i))
const cid = i => String(3900000000000000000n + BigInt(i))
const flush = async () => { for (let i = 0; i < 8; i++) await Promise.resolve() }

function load(runOverride) {
  let now = 100_000, nextTimer = 0, active = 0, peak = 0, throws = 0
  const jobs = [], timers = new Map(), logs = []
  class Clock extends Date { static now() { return now } }
  const start = (script, options) => {
    if (throws) { throws--; throw Error('模拟启动失败') }
    assert.equal(script, 'baiying_cache.py')
    active++; peak = Math.max(peak, active)
    let finish, fail
    const promise = runOverride
      ? runOverride(script, options)
      : new Promise((resolve, reject) => { finish = resolve; fail = reject })
    const job = { args: options.args, options, done: false, finish(value = { ok: true }) { assert.ok(!job.done); job.done = true; finish(value) },
      fail(error) { assert.ok(!job.done); job.done = true; fail(error) } }
    const tracked = promise.finally(() => { active-- })
    job.promise = tracked; jobs.push(job)
    return { promise: tracked }
  }
  const moduleValue = { exports: {} }
  const requireStub = name => {
    if (name === './engine') return { runScript: start }
    if (name === 'fs') return { appendFileSync(_path, text) { logs.push(JSON.parse(text)) } }
    if (name === 'os') return { tmpdir: () => 'isolated-log' }
    if (name === 'path') return require(name)
    throw Error(`不允许的依赖 ${name}`)
  }
  const schedule = (fn, ms) => {
    const handle = { id: ++nextTimer, at: now + ms, fn, unref() {} }
    timers.set(handle.id, handle); return handle
  }
  new Function('exports', 'require', 'module', 'Date', 'setTimeout', 'clearTimeout', compiled + `
    module.exports.queueState = () => ({pending:[...pendingCommodities].map(([id,p])=>({id,...p})),active:[...writingCommodities]});
  `)(moduleValue.exports, requireStub, moduleValue, Clock, schedule, handle => timers.delete(handle.id))
  const api = moduleValue.exports
  return {
    api, jobs, logs, timers, get active() { return active }, get peak() { return peak },
    send(pairs, path = url) { api.captureExternalBaiyingResponse(path, JSON.stringify({data:{items:pairs.map(([product_id, promotion_id]) => ({product_id,promotion_id}))}}), 1) },
    throwNext(count=1) { throws+=count }, state: api.queueState,
    async advance(ms) {
      const target = now + ms
      for (;;) {
        const next = [...timers.values()].filter(t => t.at <= target).sort((a,b) => a.at-b.at)[0]
        if (!next) break
        now = next.at; timers.delete(next.id); next.fn(); await flush()
      }
      now = target; await flush()
    },
    async finishAll() {
      for (;;) {
        const job = jobs.find(j => !j.done)
        if (!job) break
        job.finish(); await flush()
      }
      assert.equal(active, 0); assert.deepEqual(api.queueState().pending, [])
    }
  }
}

test('500件商品和重复页面响应最多2个列表写入，全部缓存映射最终写完', async () => {
  const h = load(), pairs = Array.from({length:500}, (_,i) => [pid(i),cid(i)])
  h.send(pairs); assert.equal(h.jobs.length,2)
  await h.advance(6000); h.send(pairs); h.send([...pairs].reverse())
  assert.equal(h.jobs.length,2, '慢写入时同一映射不能再次启动')
  await h.finishAll()
  assert.equal(h.jobs.length,500); assert.equal(h.peak,2); assert.equal(h.timers.size,0)
  assert.deepEqual(new Map(h.jobs.map(j => [j.args[2],j.args[4]])), new Map(pairs))
})
test('写入中更新同商品，只保留最新待写值且不能并行覆盖', async () => {
  const h=load(); h.send([[pid(1),cid(1)],[pid(2),cid(2)]])
  h.send([[pid(1),cid(3)],[pid(1),cid(4)]])
  assert.equal(h.jobs.length,2)
  h.jobs[0].finish(); await flush()
  assert.deepEqual(h.jobs[2].args,['set-commodity','--product-id',pid(1),'--commodity-id',cid(4)])
  assert.equal(h.jobs.filter(j=>j.args[2]===pid(1)&&!j.done).length,1)
  await h.finishAll();assert.equal(h.jobs.length,3);assert.equal(h.peak,2)
})
test('尚未启动的同商品反复更新合并，写入最新值且不丢其他商品',async()=>{
  const h=load();h.send([[pid(1),cid(1)],[pid(2),cid(2)],[pid(3),cid(3)]])
  h.send([[pid(3),cid(4)],[pid(3),cid(5)]]);await h.finishAll()
  assert.equal(h.jobs.length,3);assert.equal(h.jobs[2].args[4],cid(5))
})
test('成功的相同映射才防抖，5秒内出现新映射也必须写入',async()=>{
  const h=load();h.send([[pid(1),cid(1)]]);await h.finishAll()
  h.send([[pid(1),cid(1)]]);assert.equal(h.jobs.length,1)
  h.send([[pid(1),cid(2)]]);await h.finishAll();assert.equal(h.jobs.length,2)
  await h.advance(5001);h.send([[pid(1),cid(2)]]);await h.finishAll();assert.equal(h.jobs.length,3)
})
test('失败项保留并间隔重试，后续其他商品照常完成',async()=>{
  const h=load();h.send([[pid(1),cid(1)],[pid(2),cid(2)],[pid(3),cid(3)]])
  h.jobs[0].finish({ok:false,error:'模拟数据库繁忙'});await flush()
  assert.equal(h.jobs.length,3);assert.equal(h.state().pending.find(x=>x.id===pid(1)).failures,1)
  h.jobs[1].finish();h.jobs[2].finish();await flush()
  assert.equal(h.jobs.length,3);await h.advance(999);assert.equal(h.jobs.length,3)
  await h.advance(1);assert.equal(h.jobs.length,4)
  await h.finishAll();assert.ok(h.logs.some(x=>x.action==='link'&&x.ok===false));assert.equal(h.timers.size,0)
})
test('重复失败最大30秒重试间隔，重复响应不重置等待或扩大并发',async()=>{
  const h=load();h.send([[pid(1),cid(1)]])
  for(let i=0;i<8;i++) {
    h.jobs.at(-1).finish({ok:false,error:'持续失败'});await flush()
    assert.equal(h.timers.size,1);assert.equal(h.state().pending.length,1)
    const count=h.jobs.length;h.send([[pid(1),cid(1)]]);assert.equal(h.jobs.length,count)
    const delay=Math.min(30000,1000*2**Math.min(i,5));await h.advance(delay-1);assert.equal(h.jobs.length,count)
    await h.advance(1);assert.equal(h.jobs.length,count+1)
  }
  await h.finishAll();assert.equal(h.peak,1);assert.equal(h.timers.size,0)
})
test('失败旧值不会覆盖写入期间的新值，新值成功后清空队列',async()=>{
  const h=load();h.send([[pid(1),cid(1)]]);h.send([[pid(1),cid(2)]])
  h.jobs[0].finish({ok:false,error:'旧写入失败'});await flush()
  assert.equal(h.jobs.length,2);assert.equal(h.jobs[1].args[4],cid(2));assert.equal(h.timers.size,0)
  await h.finishAll()
})
test('同步启动异常和Promise拒绝都保留任务并释放并发位',async()=>{
  const h=load();h.throwNext();h.send([[pid(1),cid(1)],[pid(2),cid(2)]])
  await flush();assert.equal(h.state().active.length,1)
  h.jobs[0].fail(Error('模拟管道拒绝'));await flush();assert.equal(h.active,0)
  assert.equal(h.state().pending.length,2);await h.advance(1000);await h.finishAll()
  assert.equal(h.peak,2)
})
test('非法或无关响应不会启动缓存进程',()=>{
  const h=load();h.send([['invalid',cid(1)],[pid(2),'invalid']])
  h.send([[pid(3),cid(3)]],'https://example.invalid/selection_square')
  h.api.captureExternalBaiyingResponse(url,'not-json',1)
  assert.equal(h.jobs.length,0);assert.equal(h.timers.size,0)
})
test('详情捕获通知、账号归属和详情缓存入口保持即时可用',async()=>{
  const h=load(),seen=[];h.api.onProductCaptured(x=>seen.push(x))
  h.send(Array.from({length:10},(_,i)=>[pid(i),cid(i)]))
  h.api.captureExternalBaiyingResponse('https://buyin.jinritemai.com/synthetic/pack_detail',JSON.stringify({data:{product_id:pid(90),model:{product:{product_base:{title:'演示详情',media:{video_url:'https://example.invalid/video.mp4'},big_imgs:['https://example.invalid/cover.png']}}}}}),7)
  assert.equal(seen.length,1);assert.equal(seen[0].accountId,7);assert.equal(seen[0].productId,pid(90))
  assert.ok(h.jobs.some(j=>j.args[0]==='upsert'))
  await h.finishAll()
})

const python=process.env.TOUGUANG_TEST_PYTHON
const exec=promisify(execFile)
test('原Python CLI在临时SQLite中写全映射并保留已有商品详情及账号信息', {skip:!python||!existsSync(python)},async()=>{
  const folder=await mkdtemp(join(tmpdir(),'touguang-probe-queue-')),db=join(folder,'isolated.db')
  const script=new URL('../../engine/baiying_cache.py',import.meta.url)
  const {fileURLToPath}=await import('node:url')
  const command=async args=>JSON.parse((await exec(python,['-B','-X','utf8',fileURLToPath(script),'--db',db,...args],{windowsHide:true})).stdout)
  try {
    await command(['upsert','--product-id',pid(1),'--commodity-id',cid(0),'--title','原商品名称','--cover','https://example.invalid/cover.png','--cos-ratio','0.25','--video-url','https://example.invalid/video.mp4','--account-id','7'])
    const h=load(async(_script,options)=>{
      try{return await command(options.args)}catch(error){return {ok:false,error:error.message}}
    })
    h.send([[pid(1),cid(1)],[pid(2),cid(2)],[pid(3),cid(3)]]);h.send([[pid(1),cid(4)],[pid(3),cid(5)]])
    for(let i=0;i<20;i++) {
      await Promise.allSettled(h.jobs.map(j=>j.promise));await flush()
      if(!h.state().pending.length)break
      assert.equal(h.timers.size,0,'真实临时库不应写入失败')
    }
    assert.deepEqual(h.state().pending,[]);assert.equal(h.peak,2)
    const one=(await command(['get','--product-id',pid(1)])).product
    assert.equal(one.commodity_id,cid(4));assert.equal(one.title,'原商品名称');assert.equal(one.account_id,7);assert.equal(one.cover_url,'https://example.invalid/cover.png');assert.equal(one.cos_ratio,0.25);assert.equal(one.video_url,'https://example.invalid/video.mp4')
    assert.equal((await command(['get','--product-id',pid(2)])).product.commodity_id,cid(2))
    assert.equal((await command(['get','--product-id',pid(3)])).product.commodity_id,cid(5))
    assert.equal((await command(['count'])).count,3)
  } finally {
    const sub=relative(resolve(tmpdir()),resolve(folder));assert.ok(sub&&sub!=='..'&&!sub.startsWith('..'+sep)&&!isAbsolute(sub))
    await rm(folder,{recursive:true,force:true})
  }
})

test('连续1000次同步启动异常不递归爆栈、不删除待写数据或阻塞后续恢复',async()=>{
  const h=load();h.throwNext(1000);h.send(Array.from({length:1000},(_,i)=>[pid(i),cid(i)]))
  for(let i=0;i<1000;i++)await flush()
  assert.equal(h.jobs.length,0);assert.equal(h.state().pending.length,1000);assert.equal(h.state().active.length,0)
  assert.equal(h.timers.size,1);await h.advance(1000);await h.finishAll()
  assert.equal(h.jobs.length,1000);assert.equal(h.peak,2);assert.equal(h.timers.size,0)
})
