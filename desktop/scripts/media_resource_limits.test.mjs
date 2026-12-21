import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import { test } from 'node:test'
import ts from 'typescript'

const require = createRequire(import.meta.url)
const compile = source => ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }
}).outputText
const engine = compile(await readFile(new URL('../src/main/engine.ts', import.meta.url), 'utf8'))
const slots = compile(await readFile(new URL('../src/main/cart_download_slots.ts', import.meta.url), 'utf8'))
const flush = async () => { for (let i=0;i<12;i++) await Promise.resolve() }
function deferred() { let resolve; const promise=new Promise(done=>{resolve=done}); return {promise,resolve} }

function fixture() {
  const children=[],kills=[],module={exports:{}}
  let spawnFailure=false
  const localRequire=name=>{
    if(name==='electron')return {app:{isPackaged:false},ipcMain:{handle(){}}}
    if(name==='fs')return {existsSync:()=>true,readFileSync:()=>''}
    if(name==='./app-dirs')return {getClientPaths:()=>({dataDir:'D:/isolated/media',downloadsDir:'D:/isolated/downloads',databasePath:'D:/isolated/test.db'})}
    if(name==='child_process')return {spawn(command,args){
      if(command==='taskkill'){kills.push(args);return {unref(){}}}
      if(spawnFailure){spawnFailure=false;throw new Error('fixture-spawn-failure')}
      const child=new EventEmitter();child.pid=1000+children.length;child.stdin={write(){},end(){}}
      child.stdout=new PassThrough();child.stderr=new PassThrough();child.args=args
      child.end=(ok=true)=>{child.stdout.end(JSON.stringify({ok:true})+'\n');child.stderr.end();child.emit('close',ok?0:1)}
      children.push(child);return child
    }}
    return require(name)
  }
  new Function('exports','require','module','process',engine)(module.exports,localRequire,module,{
    env:{ENGINE_DIR:'D:/isolated/engine',TOUGUANG_PYTHON_EXE:'fixture-python'},platform:'win32'
  })
  return {...module.exports,children,kills,failSpawn:()=>{spawnFailure=true},run(script){
    return module.exports.runScript(script,{internal:true,args:[],onEvent(){}})
  }}
}

test('20个下载请求并发峰值为2，按顺序接力，失败不丢任务或占住槽',async()=>{
  const module={exports:{}}
  new Function('exports','module',slots)(module.exports,module)
  let active=0,peak=0
  const entered=[],gates=[]
  const tasks=Array.from({length:20},(_,id)=>module.exports.withCartDownloadSlot(async()=>{
    active++;peak=Math.max(peak,active);entered.push(id)
    const gate=deferred();gates.push(gate)
    try{await gate.promise;if(id===3)throw new Error('fixture-download');return id}finally{active--}
  }))
  const finished=Promise.allSettled(tasks)
  assert.deepEqual(entered,[0,1])
  for(let i=0;i<20;i++){gates[i].resolve();await flush();assert.ok(active<=2)}
  const results=await finished
  assert.equal(peak,2);assert.equal(active,0)
  assert.deepEqual(entered,Array.from({length:20},(_,i)=>i))
  assert.equal(results.filter(x=>x.status==='fulfilled').length,19)
  assert.equal(results[3].status,'rejected')
  assert.equal(await module.exports.withCartDownloadSlot(async()=> 'still-available'),'still-available')
})

test('图转视频、编辑和查重FIFO共用一个脚本槽，普通下载与发布查询不等待',async()=>{
  const f=fixture(),a=f.run('image_to_video.py'),b=f.run('auto_video_editor.py'),c=f.run('video_visual_dedupe.py')
  await flush();assert.equal(f.children.length,1)
  const download=f.run('download_queue.py'),publish=f.run('publish_queue.py')
  assert.equal(f.children.length,3)
  f.children[1].end();f.children[2].end();await Promise.all([download.promise,publish.promise])
  f.children[0].end();await a.promise;await flush()
  assert.equal(f.children.length,4);assert.match(f.children[3].args[0],/auto_video_editor.py$/)
  f.children[3].end();await b.promise;await flush()
  assert.equal(f.children.length,5);assert.match(f.children[4].args[0],/video_visual_dedupe.py$/)
  f.children[4].end();assert.equal((await c.promise).ok,true)
})

test('取消排队媒体任务立即返回取消，不启动Python、不越过正在执行的任务',async()=>{
  const f=fixture(),a=f.run('image_to_video.py'),b=f.run('auto_video_editor.py'),c=f.run('video_visual_dedupe.py')
  await flush();b.kill();assert.equal((await b.promise).canceled,true)
  assert.equal(f.children.length,1);assert.equal(f.kills.length,0)
  f.children[0].end();await a.promise;await flush()
  assert.equal(f.children.length,2);assert.match(f.children[1].args[0],/video_visual_dedupe.py$/)
  f.children[1].end();await c.promise
})

test('取消执行中任务仍走原进程树终止，关闭回执前不放行下一媒体任务',async()=>{
  const f=fixture(),a=f.run('image_to_video.py'),b=f.run('auto_video_editor.py')
  await flush();a.kill();a.kill()
  assert.deepEqual(f.kills,[['/pid','1000','/T','/F']])
  await flush();assert.equal(f.children.length,1)
  f.children[0].end(false);assert.equal((await a.promise).canceled,true);await flush()
  assert.equal(f.children.length,2);f.children[1].end();await b.promise
})

test('启动异常和脚本失败都会释放媒体槽，不改变后续任务返回结果',async()=>{
  const f=fixture();f.failSpawn()
  const a=f.run('image_to_video.py'),b=f.run('auto_video_editor.py'),c=f.run('video_visual_dedupe.py')
  assert.match((await a.promise).error,/fixture-spawn-failure/);await flush()
  assert.equal(f.children.length,1);f.children[0].end(false)
  assert.equal((await b.promise).ok,false);await flush()
  assert.equal(f.children.length,2);f.children[1].end();assert.equal((await c.promise).ok,true)
})

test('退出时取消内部媒体任务和排队任务，清理后不再启动媒体子进程',async()=>{
  const f=fixture(),a=f.run('image_to_video.py'),b=f.run('auto_video_editor.py')
  await flush();f.disposeEngine();assert.equal((await b.promise).canceled,true)
  assert.equal(f.children.length,1);f.children[0].end(false);await a.promise;await flush()
  assert.equal(f.children.length,1)
  assert.equal((await f.run('video_visual_dedupe.py').promise).canceled,true)
  assert.equal(f.children.length,1)
})

test('增加排队不放宽原脚本白名单',async()=>{
  const f=fixture();assert.match((await f.run('media_work_slot.py').promise).error,/不允许执行脚本/)
  assert.equal(f.children.length,0)
})
