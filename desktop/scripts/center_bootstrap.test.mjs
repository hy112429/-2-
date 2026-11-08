import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { test } from 'node:test'
import ts from 'typescript'
const require = createRequire(import.meta.url)
function load(saved) {
  const source = readFileSync(new URL('../src/main/center_client_bootstrap.ts',import.meta.url),'utf8')
  const code = ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText
  const files=new Map(saved ? [['saved',saved]] : []), calls=[], warnings=[]
  const fs={existsSync:()=>files.has('saved'),readFileSync:()=>files.get('saved'),mkdirSync:()=>{},writeFileSync:(_p,value)=>files.set('saved',value)}
  const env={}
  const mocks={electron:{app:{getPath:()=> 'fixture-user-data'}},'node:fs':fs,'node:os':{hostname:()=> 'fixture-machine',networkInterfaces:()=> ({})}}
  const module={exports:{}}
  new Function('exports','require','module','process','fetch','console',code)(module.exports,name=>mocks[name]??require(name),module,{env},async(url,options)=>{calls.push({url:String(url),options});return {ok:true,status:200}}, {info:()=>{},warn:value=>warnings.push(value)})
  return {...module.exports,files,calls,warnings,env}
}
test('中心机器标识持久化后重启复用，损坏时拒绝自动更换',()=>{
  const first=load();const id=first.getOrCreateCenterMachineId();assert.match(id,/^[a-f0-9]{64}$/)
  assert.equal(first.getOrCreateCenterMachineId(),id)
  assert.equal(load(first.files.get('saved')).getOrCreateCenterMachineId(),id)
  assert.throws(()=>load(JSON.stringify({machineId:'broken'})).getOrCreateCenterMachineId())
})
test('未配置中心服务时不创建机器标识和网络请求',async()=>{
  const module=load();await module.registerCenterMachineOnStartup();assert.equal(module.files.size,0);assert.equal(module.calls.length,0)
})
test('中心地址拒绝凭证、查询参数和非 HTTP 协议',async()=>{
  for(const url of ['https://fixture:secret@example.invalid','https://example.invalid/?secret=fixture','file:///tmp/test']) {
    const module=load();module.env.TOUGUANG_CENTER_URL=url;await module.registerCenterMachineOnStartup()
    assert.equal(module.calls.length,0);assert.equal(module.files.size,0);assert.equal(module.warnings.length,1)
  }
})
test('启动登记携带稳定机器标识并使用注册 API',async()=>{
  const module=load();module.env.TOUGUANG_CENTER_URL='https://center.fixture.invalid';await module.registerCenterMachineOnStartup()
  assert.equal(module.calls.length,1);assert.equal(module.calls[0].url,'https://center.fixture.invalid/api/clients/register')
  assert.equal(JSON.parse(module.calls[0].options.body).machineId,module.getOrCreateCenterMachineId())
})
test('千川账号锁阻止同账号并发，释放后允许复用',()=>{
  const source=readFileSync(new URL('../src/main/qianchuan_account_lock.ts',import.meta.url),'utf8')
  const code=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText
  const module={exports:{}};new Function('exports','module',code)(module.exports,module)
  const {reserveQianchuanAccount:reserve,releaseQianchuanAccount:release}=module.exports
  assert.equal(reserve(1),true);assert.equal(reserve(1),false);assert.equal(reserve(2),true);release(1);assert.equal(reserve(1),true)
})
