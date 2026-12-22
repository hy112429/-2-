import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { EventEmitter } from 'node:events'
import ts from 'typescript'
const require = createRequire(import.meta.url)
const browserSource = await readFile(new URL('../src/main/external_browser.ts',import.meta.url),'utf8')
const publisherSource = await readFile(new URL('../src/main/auto_publisher.ts',import.meta.url),'utf8')
const compile = source => ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText

function browserFixture({reply={browserClosed:true,pageClosed:true},probe}={}) {
  const messages=[],logs=[]
  const f={port:50501,path:'/devtools/browser/00112233-aabb-ccdd-eeff-001122334455',listening:true,autoReply:true,reply,messages,logs}
  const localRequire = name => {
    if(name==='fs')return {existsSync:()=>true,mkdirSync(){},readFileSync(path){assert.ok(path.endsWith('DevToolsActivePort'));return `${f.port}\n${f.path}\n`}}
    if(name==='child_process')return {spawn:()=>assert.fail('回收不能启动Chrome或Python')}
    if(name==='./engine')return {getEngineDir:()=>'',getPythonPath:()=>'',getPythonSpawnEnvironment:()=>({})}
    if(name==='./app-dirs')return {getClientPaths:()=>({databasePath:'D:/software/codex/isolated.db',browserProfilesDir:'D:/software/codex/isolated-browser-profiles'})}
    if(name==='./probe')return {captureExternalBaiyingResponse(){}}
    return require(name)
  }
  const mod={exports:{}}; let time=0
  class Clock extends Date {static now(){return time+=1000}}
  new Function('exports','require','module','fetch','console','Date','setTimeout',compile(browserSource)+`
    module.exports.fixture = f => {
      const options={profileKey:'account-1'},profilePath=resolveProfilePath(options,false),key=canonicalProfilePath(profilePath);
      const child=new (require('node:events').EventEmitter)(); child.exitCode=null;
      const session={profilePath,port:f.port,child,pending:new Map(),timedOutCommands:new Set(),ready:true,sequence:1,stderrTail:''};
      child.stdin={end(){f.ended=true},write(raw){const message=JSON.parse(raw);f.messages.push(message);if(f.autoReply)queueMicrotask(()=>respond(message));}};
      function respond(message=f.messages.at(-1)){
        if(f.reply.browserClosed&&!f.keepListening)f.listening=false;
        parseBridgeLine(JSON.stringify({type:'result',id:message.id,ok:true,...f.reply}),session,()=>{},()=>{});
      }
      bridgeSessions.set(key,session);automationLaunchedProfiles.add(key);
      const launch={target:{port:f.port,browserPath:f.path},pid:1234,marker:MANAGED_START_PAGE};automationLaunchTargets.set(key,launch);
      return {options,key,session,respond,manual:()=>userOpenedProfiles.set(key,Symbol()),
        unknown:()=>automationLaunchTargets.delete(key),borrowed:()=>automationLaunchedProfiles.delete(key),
        replace:()=>bridgeSessions.set(key,{...session,sequence:2}),
        retry:()=>retryCompletedPublishCleanup(key),pendingCleanup:()=>completedPublishCleanup.has(key),
        releaseWindow:()=>closeManagedAccountBrowser(options)};
    };`)(mod.exports,localRequire,mod,
      async url=>{
        await probe?.(f)
        assert.ok(url.startsWith('http://127.0.0.1:'))
        if(!f.listening)throw new TypeError('closed',{cause:{code:'ECONNREFUSED'}})
        return {ok:true,json:async()=>({webSocketDebuggerUrl:`ws://127.0.0.1:${f.port}${f.path}`})}
      },{info:(...a)=>logs.push(a),warn:(...a)=>logs.push(a),error:(...a)=>logs.push(a)},Clock,
      (fn,ms)=>setTimeout(fn,ms===250?0:ms))
  const client=mod.exports,fixture=client.fixture(f)
  return {...fixture,client,f,task:{accountId:1,queueId:7,productId:'123456789'}}
}

test('成功回收仅向原会话发窄范围命令并确认退出，不启动新浏览器',async()=>{
  const h=browserFixture();assert.equal(await h.client.recycleCompletedPublishBrowser(h.options,h.task),true)
  assert.equal(h.f.messages.length,1);const m=h.f.messages[0]
  assert.equal(m.action,'close-browser');assert.deepEqual(m.completedPublish,h.task);assert.equal(m.browserProcessId,1234)
  assert.equal(h.f.ended,true);assert.equal(h.pendingCleanup(),false)
})
test('用户打开、缺原启动凭据、借用旧窗、无桥接、受保护队列均不收尾',async()=>{
  for(const mode of ['manual','unknown','borrowed','replace','protected']) {
    const h=browserFixture();if(mode==='protected')h.task.queueId=38;else h[mode]()
    // 更换的桥接并没有原发布回执，但仍有同进程launch；由引擎回执判定保留。
    if(mode==='replace'){h.f.reply={browserClosed:false,reason:'receipt_changed'}}
    assert.equal(await h.client.recycleCompletedPublishBrowser(h.options,h.task),false)
    if(mode!=='replace')assert.equal(h.f.messages.length,0)
  }
})
test('命令进行中、超时未归还、停止选品时不发回收命令',async()=>{
  for(const mode of ['pending','timedOutCommands','stoppingSelection']){
    const h=browserFixture()
    if(mode==='pending')h.session.pending.set('busy',{})
    else if(mode==='timedOutCommands')h.session.timedOutCommands.add('busy')
    else h.session.stoppingSelection=true
    assert.equal(await h.client.recycleCompletedPublishBrowser(h.options,h.task),false);assert.equal(h.f.messages.length,0)
  }
})
test('探测期间用户接管或调试身份变更时保留原窗口',async()=>{
  let h
  h=browserFixture({probe:()=>h.manual()})
  assert.equal(await h.client.recycleCompletedPublishBrowser(h.options,h.task),false);assert.equal(h.f.messages.length,0)
  const changed=browserFixture();changed.f.path='/devtools/browser/ffeeddcc-bbaa-0099-8877-665544332211'
  assert.equal(await changed.client.recycleCompletedPublishBrowser(changed.options,changed.task),false);assert.equal(changed.f.messages.length,0)
})
test('关闭期间其他命令不能插队，回收完成后清理原会话',async()=>{
  const h=browserFixture();h.f.autoReply=false
  const closing=h.client.recycleCompletedPublishBrowser(h.options,h.task)
  for(let i=0;i<12;i++)await Promise.resolve()
  assert.equal(h.f.messages.length,1)
  await assert.rejects(h.client.commandManagedBrowser('open',{},h.options),/正在关闭/)
  h.respond();assert.equal(await closing,true);assert.equal(h.f.messages.length,1)
})
test('引擎要求保留、仅关闭自有页或报错都不误报窗口已关闭',async()=>{
  for(const reply of [{browserClosed:false,reason:'page_needs_attention'},
    {browserClosed:false,pageClosed:true,reason:'other_pages_preserved'},
    {ok:false,error:'模拟回收失败'}]) {
    const h=browserFixture({reply})
    assert.equal(await h.client.recycleCompletedPublishBrowser(h.options,h.task),false)
    assert.equal(h.f.listening,true);assert.equal(h.f.ended,undefined)
  }
})
test('下载占用时保留窗口，下载完成后仍用原归属补回收',async()=>{
  const h=browserFixture();h.session.pending.set('busy',{})
  const result=await h.client.withProductVideoBrowser(h.options,async()=>{
    h.session.pending.delete('busy')
    assert.equal(await h.client.recycleCompletedPublishBrowser(h.options,h.task),false)
    assert.equal(h.f.messages.length,0);assert.equal(h.pendingCleanup(),true)
    return '下载结果保留'
  },()=>{},'cart')
  assert.equal(result,'下载结果保留');assert.equal(h.f.messages.length,1);assert.equal(h.pendingCleanup(),false)
})
test('下载结束前桥接被替换时不接管新会话，不影响下载返回',async()=>{
  const h=browserFixture();h.session.pending.set('busy',{})
  const result=await h.client.withProductVideoBrowser(h.options,async()=>{
    h.session.pending.delete('busy');await h.client.recycleCompletedPublishBrowser(h.options,h.task);h.replace();return '原下载成功'
  },()=>{},'cart')
  assert.equal(result,'原下载成功');assert.equal(h.f.messages.length,0);assert.equal(h.pendingCleanup(),false)
})

function publisherFixture({status='published',saved=true,manualReview=false,wrongReceipt=false,route='submit'}={}){
  const calls=[],cleanups=[];const task={id:7,account_id:1,product_id:'123456789',product_name:'隔离商品',product_url:'https://example.invalid/product',video_path:'D:/isolated/video.mp4',description:'隔离说明',schedule_at:'2099-01-01T00:00:00',platform_status:'uploaded_waiting_publish'}
  const manualTask={id:7,accountId:1,productId:task.product_id,productName:task.product_name,productUrl:task.product_url,videoPath:task.video_path,description:task.description,autoPublish:true}
  const mod={exports:{}}
  const req=name=>{
    if(name==='electron')return {BrowserWindow:{getAllWindows:()=>[]}}
    if(name==='node:fs/promises')return {appendFile:async()=>{},mkdir:async()=>{}}
    if(name==='./app-dirs')return {getClientPaths:()=>({databasePath:'D:/software/codex/isolated.db',dataDir:'D:/software/codex/isolated'}),getDownloadDir:()=>''}
    if(name==='./publish_scheduler')return {}
    if(name==='./post_publish_qianchuan_material')return {queuePostPublishQianchuanMaterial:(...args)=>calls.push(['materials',...args])}
    if(name==='./external_browser')return {validateManagedProfilePath:()=>'',
      recycleCompletedPublishBrowser:async(...args)=>{cleanups.push(args);return false},
      commandManagedBrowser:async action=>{calls.push(['browser',action]);return {ok:true,accountId:1,queueId:wrongReceipt?8:7,productId:task.product_id,platformStatus:status,manualPublishRequired:false}}}
    if(name==='./engine')return {runEngineCommand:async(script,args)=>{
      if(script==='selection_settings.py')return {ok:true,result:{ok:true,settings:{account:{}}}}
      assert.equal(script,'publish_queue.py');const command=args[2];calls.push(['queue',command])
      let result={ok:true,id:7,accountId:1,productId:task.product_id,failed:true,held:true}
      if(command==='auto-next'||command==='publish-now')result={ok:true,task}
      if(command==='auto-settings')result={ok:true,manualReviewEnabled:manualReview}
      if(command==='submit-finish'||command==='upload-finish')result={ok:saved}
      if(command==='manual-retry-plan')result={ok:true,task:manualTask,previousStatus:'needs_review'}
      if(command==='manual-retry-start')result={ok:true,task:manualTask,route}
      return {ok:true,result}
    }}
    return require(name)
  }
  new Function('exports','require','module','console',compile(publisherSource)+`
    module.exports.runOne=()=>publishOneDueTask(7);
    module.exports.retryOne=()=>publishOneManualRetryTask(7,{});
  `)(mod.exports,req,mod,{info(){},warn(){},error(){}})
  return {client:mod.exports,calls,cleanups}
}

test('自动发布仅在匹配回执保存成功后回收，回收返回保留不改变发布成功',async()=>{
  const h=publisherFixture();await h.client.runOne();assert.equal(h.cleanups.length,1)
  assert.deepEqual(h.cleanups[0],[{profileKey:'account-1',profilePath:undefined},{accountId:1,queueId:7,productId:'123456789'}])
  assert.ok(h.calls.some(x=>x[1]==='submit-finish'));assert.equal(h.client.getAutoPublisherProgress().state,'succeeded')
})
test('平台审核、保存失败、回执不匹配或人工复核时零回收',async()=>{
  for(const options of [{status:'submitted_review'},{saved:false},{wrongReceipt:true},{manualReview:true},{status:'submission_uncertain'}]){
    const h=publisherFixture(options);await h.client.runOne();assert.equal(h.cleanups.length,0,JSON.stringify(options))
  }
})
test('手动重发提交与恢复上传两条成功路径均保留回执后再回收',async()=>{
  for(const route of ['submit','resume_upload']){
    const h=publisherFixture({route});await h.client.retryOne();assert.equal(h.cleanups.length,1,route)
    assert.equal(h.client.getAutoPublisherProgress().state,'succeeded');assert.ok(h.calls.some(x=>x[0]==='queue'&&['submit-finish','upload-finish'].includes(x[1])))
  }
})
test('手动发布待处理和平台审核不会回收其页面',async()=>{
  for(const options of [{route:'ready_manual'},{status:'submitted_review'},{saved:false},{wrongReceipt:true}]){
    const h=publisherFixture(options);await h.client.retryOne();assert.equal(h.cleanups.length,0,JSON.stringify(options))
  }
})

test('回收回执后端口超时、仍在线或身份变更不能误报已退出',async()=>{
  for(const mode of ['timeout','alive','changed']) {
    const h=browserFixture({probe:f=>{
      if(!f.messages.length)return
      if(mode==='timeout')throw new DOMException('临时超时','TimeoutError')
      if(mode==='changed')f.path='/devtools/browser/ffeeddcc-bbaa-0099-8877-665544332211'
    }})
    h.f.keepListening=true
    assert.equal(await h.client.recycleCompletedPublishBrowser(h.options,h.task),false,mode)
    assert.equal(h.f.ended,undefined);assert.equal(h.f.messages.length,1)
  }
})


function uploadLoginFixture({classification='CREATOR_LOGIN_REQUIRED',wrongIdentity=false,attempted=false,save=true,
  uploadControlFailures=0,autoEnabled=true,batchPaused=false,fileSelected,resourceAvailable=false,duringInspect}={}) {
  const tasks = new Map([7,8,9].map(id => [id, {
    id, account_id:id===9?2:1, product_id:String(3300000000000000000n+BigInt(id)),
    product_name:`fixture-${id}`,product_url:'https://example.invalid/product',
    video_path:'D:/isolated/video.mp4',description:'隔离说明',schedule_at:'2099-01-01T00:00:00',
    platform_status:'not_uploaded',status:'scheduled'
  }]))
  const calls=[],browserCalls=[],cleanups=[],loggedIn=new Set([2]),mod={exports:{}}
  const resources={available:resourceAvailable,paused:batchPaused,enabled:autoEnabled},waits=new Map()
  const receipt=t=>({ok:true,id:t.id,accountId:t.account_id,productId:t.product_id,videoPath:t.video_path,description:t.description,productUrl:t.product_url})
  const req=name=>{
    if(name==='electron')return {BrowserWindow:{getAllWindows:()=>[]}}
    if(name==='node:fs/promises')return {appendFile:async()=>{},mkdir:async()=>{}}
    if(name==='./app-dirs')return {getClientPaths:()=>({databasePath:'D:/isolated/fixture.db',dataDir:'D:/isolated'}),getDownloadDir:()=>''}
    if(name==='./publish_scheduler')return {}
    if(name==='./post_publish_qianchuan_material')return {queuePostPublishQianchuanMaterial:()=>{}}
    if(name==='./external_browser')return {
      validateManagedProfilePath:()=>'',recycleCompletedPublishBrowser:async(...args)=>cleanups.push(args),
      commandManagedBrowser:async(action,params)=>{
        browserCalls.push({action,queueId:params.queueId,accountId:params.accountId,forceFreshPage:params.forceFreshPage})
        if(action==='check-account-logins'&&params.resourceOnly===true){await duringInspect?.(resources,tasks);return {ok:true,available:resources.available}}
        if (params.accountId === 1 && action === 'prepare-douyin-publish' && uploadControlFailures-- > 0) {
          const error = new Error('未选择文件，上传控件暂未出现')
          error.bridgeResult = {ok:false,accountId:wrongIdentity?999:params.accountId,queueId:params.queueId,productId:params.productId,
            classification:'CREATOR_UPLOAD_CONTROL_MISSING',submissionAttempted:attempted}
          throw error
        }
        if(!loggedIn.has(params.accountId)){
          const error=new Error('当前账号的创作者中心尚未登录，需要重新登录；未选择上传文件')
          error.bridgeResult={ok:false,accountId:wrongIdentity?999:params.accountId,queueId:params.queueId,productId:params.productId,
            classification,submissionAttempted:attempted,fileSelectionAttempted:fileSelected,screenshotPath:'D:/isolated/login.png'}
          throw error
        }
        const preparedOnly=action==='prepare-douyin-publish'&&params.autoPublish!==true
        return {ok:true,accountId:params.accountId,queueId:params.queueId,productId:params.productId,
          platformStatus:preparedOnly?'uploaded_waiting_publish':'published',
          prepareOnly:preparedOnly,submissionAttempted:!preparedOnly,manualPublishRequired:preparedOnly}
      }
    }
    if(name==='./engine')return {runEngineCommand:async(script,args)=>{
      if(script==='selection_settings.py')return {ok:true,result:{ok:true,settings:{account:{}}}}
      if(script==='selection_recovery.py')return {ok:true,result:{ok:true,batch:{payload:{manualPause:{active:batchPaused}},accounts:[{accountId:1}]}}}
      const command=args[2];calls.push({command,args});const idAt=args.indexOf('--id');let id=idAt<0?undefined:Number(args[idAt+1]);
      const skip=new Set(args.flatMap((v,i)=>v==='--skip-model-wait-id'?[Number(args[i+1])]:[]))
      if(command==='auto-next'&&id===undefined)id=[...tasks.keys()].find(k=>tasks.get(k).platform_status==='not_uploaded'&&!skip.has(k))
      const task=tasks.get(id)
      let result={ok:true}
      if(command==='auto-next'||command==='publish-now')result={ok:true,task:task?{...task}:undefined}
      else if(command==='auto-settings')result={ok:true,manualReviewEnabled:false,autoPublishEnabled:resources.enabled}
      else if(command==='page-resource-wait'){
        const action=args[3]
        if(action==='hold'){
          if(save){task.platform_status='needs_review';waits.set(id,1)}
          result={ok:save,id,waiting:save,eventId:1}
        }else{
          const waiting=waits.has(id)&&task?.status==='scheduled'&&task.platform_status==='needs_review'
          const allowed=resources.enabled&&!resources.paused
          result={ok:true,id,waiting,allowed}
          if(action==='resume'&&waiting&&allowed){task.platform_status='not_uploaded';waits.delete(id);result.resumed=true}
        }
      }
      else if(command==='upload-start')result=receipt(task)
      else if(command==='upload-finish'||command==='submit-finish'){
        const status=args[args.indexOf('--status')+1]
        if(save)task.platform_status=status
        result={...receipt(task),ok:save,platformStatus:status}
      } else if(command==='submit-start')result=receipt(task)
      else if(command==='manual-retry-plan')result={ok:true,task:{id:task.id,accountId:task.account_id,productId:task.product_id,productName:task.product_name,
        productUrl:task.product_url,videoPath:task.video_path,description:task.description,autoPublish:true},previousStatus:task.platform_status}
      else if(command==='manual-retry-start')result={ok:true,task:{id:task.id,accountId:task.account_id,productId:task.product_id,productName:task.product_name,
        productUrl:task.product_url,videoPath:task.video_path,description:task.description,autoPublish:true},route:'upload_new'}
      else throw new Error('fixture未允许命令 '+command)
      return {ok:true,result}
    }}
    return require(name)
  }
  new Function('exports','require','module','console',compile(publisherSource)+`
    module.exports.runTask=id=>publishOneDueTask(id);
    module.exports.cycle=()=>publishDueTask();
    module.exports.retry=id=>publishOneManualRetryTask(id,{});
    module.exports.isBlocked=id=>creatorLoginBlockedAccounts.has(id);
    module.exports.isResourceWaiting=id=>pageResourceWaits.has(id);
    module.exports.stop=()=>{stopped=true};
  `)(mod.exports,req,mod,{info(){},warn(){},error(){}})
  return {client:mod.exports,tasks,calls,browserCalls,cleanups,loggedIn,resources}
}

test('上传控件前两次失败沿用同一上传锁，第三次成功后只提交一次',async()=>{
  const h=uploadLoginFixture({uploadControlFailures:2});h.loggedIn.add(1)
  await h.client.runTask(7)
  assert.equal(h.tasks.get(7).platform_status,'published')
  assert.equal(h.calls.filter(x=>x.command==='upload-start').length,1)
  assert.equal(h.calls.filter(x=>x.command==='submit-start').length,1)
  const prepares=h.browserCalls.filter(x=>x.action==='prepare-douyin-publish')
  assert.equal(prepares.length,3)
  assert.deepEqual(prepares.map(x=>x.forceFreshPage),[undefined,true,true])
})

test('上传控件持续失败最多三次，保留检查点且其他账号继续',async()=>{
  const h=uploadLoginFixture({uploadControlFailures:99});h.loggedIn.add(1)
  await h.client.runTask(7)
  assert.equal(h.tasks.get(7).platform_status,'needs_review')
  assert.equal(h.browserCalls.length,3)
  assert.match(h.client.getAutoPublisherProgress().message,/已达到自动重试上限/)
  assert.equal(h.calls.some(x=>x.command==='submit-start'),false)
  await h.client.runTask(9)
  assert.equal(h.tasks.get(9).platform_status,'published')
  assert.equal(h.calls.some(x=>x.args.includes('--enabled')),false)
})

test('失败后全局暂停时不再进行第二次上传准备',async()=>{
  const h=uploadLoginFixture({uploadControlFailures:99,autoEnabled:false});h.loggedIn.add(1)
  await h.client.runTask(7)
  assert.equal(h.browserCalls.length,1)
  assert.equal(h.tasks.get(7).platform_status,'needs_review')
})

test('选品批次手动暂停同样阻止新增上传准备重试',async()=>{
  const h=uploadLoginFixture({uploadControlFailures:99,batchPaused:true});h.loggedIn.add(1)
  await h.client.runTask(7)
  assert.equal(h.browserCalls.length,1)
  assert.equal(h.tasks.get(7).platform_status,'needs_review')
})

test('上传失败回执身份不符或可能已提交时禁止自动重新上传',async()=>{
  for (const options of [{wrongIdentity:true},{attempted:true}]) {
    const h=uploadLoginFixture({uploadControlFailures:99,...options});h.loggedIn.add(1)
    await h.client.runTask(7)
    assert.equal(h.browserCalls.length,1)
    assert.equal(h.calls.some(x=>x.command==='submit-start'),false)
    assert.notEqual(h.tasks.get(7).platform_status,'published')
  }
})

test('明确登录失败保留原任务和截图，同账号后续指定任务不再开页或领取',async()=>{
  const h=uploadLoginFixture();await h.client.runTask(7)
  assert.equal(h.tasks.get(7).platform_status,'needs_review')
  assert.equal(h.client.isBlocked(1),true)
  assert.equal(h.client.getAutoPublisherProgress().classification,'CREATOR_LOGIN_REQUIRED')
  assert.equal(h.calls.find(x=>x.command==='upload-finish').args.includes('D:/isolated/login.png'),true)
  const before=JSON.stringify(h.tasks.get(8)),count=h.browserCalls.length
  await h.client.runTask(8)
  assert.equal(JSON.stringify(h.tasks.get(8)),before)
  assert.equal(h.browserCalls.length,count)
  assert.equal(h.calls.filter(x=>x.command==='upload-start').length,1)
  assert.equal(h.cleanups.length,0)
  assert.equal(h.calls.some(x=>x.args.includes('--enabled')),false)
})

test('后台扫描跳过待登录账号，其余账号继续并保存正常发布回执',async()=>{
  const h=uploadLoginFixture();const before=JSON.stringify(h.tasks.get(8));await h.client.cycle()
  assert.equal(h.tasks.get(7).platform_status,'needs_review')
  assert.equal(JSON.stringify(h.tasks.get(8)),before)
  assert.equal(h.tasks.get(9).platform_status,'published')
  assert.deepEqual(h.browserCalls.map(x=>x.queueId),[7,9,9])
  assert.equal(h.client.getAutoPublisherProgress().state,'succeeded')
  assert.equal(h.cleanups.length,1)
})

test('人工重试失败继续保留拦截，恢复登录并成功后同账号其余任务可继续',async()=>{
  const h=uploadLoginFixture();await h.client.runTask(7);await h.client.retry(7)
  assert.equal(h.client.isBlocked(1),true)
  h.loggedIn.add(1);await h.client.retry(7)
  assert.equal(h.client.isBlocked(1),false)
  assert.equal(h.tasks.get(7).platform_status,'published')
  await h.client.runTask(8)
  assert.equal(h.tasks.get(8).platform_status,'published')
})

test('安全验证与登录一样只拦本账号，普通控件失败或不匹配回执不能误拦账号',async()=>{
  const challenge=uploadLoginFixture({classification:'CREATOR_VERIFICATION_REQUIRED'});await challenge.client.runTask(7)
  assert.equal(challenge.client.isBlocked(1),true)
  assert.equal(challenge.client.getAutoPublisherProgress().classification,'CREATOR_VERIFICATION_REQUIRED')
  for(const options of [{classification:'CREATOR_LAYOUT_BLOCKED'},{wrongIdentity:true},{attempted:true}]){
    const h=uploadLoginFixture(options);await h.client.runTask(7)
    assert.equal(h.client.isBlocked(1),false,JSON.stringify(options))
  }
})

test('登录失败检查点写入失败仍按原规则报告，不假装任务已可靠保存',async()=>{
  const h=uploadLoginFixture({save:false});await h.client.runTask(7)
  assert.equal(h.client.getAutoPublisherProgress().classification,'CREATOR_FRESH_CHECKPOINT_FAILED')
  assert.equal(h.tasks.get(7).platform_status,'not_uploaded')
  assert.equal(h.cleanups.length,0)
})


test('页面满额只保存资源等待，同账号不反复开页，其余账号继续',async()=>{
  const h=uploadLoginFixture({classification:'BROWSER_PAGE_LIMIT'})
  await h.client.runTask(7)
  assert.equal(h.tasks.get(7).platform_status,'needs_review')
  assert.equal(h.client.getAutoPublisherProgress().classification,'BROWSER_PAGE_LIMIT')
  assert.equal(h.client.getAutoPublisherProgress().state,'warning')
  const count=h.browserCalls.length;await h.client.runTask(8)
  assert.equal(h.browserCalls.length,count);assert.equal(h.tasks.get(8).platform_status,'not_uploaded')
  await h.client.cycle();assert.equal(h.tasks.get(9).platform_status,'published');assert.equal(h.cleanups.length,1)
  h.loggedIn.add(1);await h.client.retry(7);assert.equal(h.client.isBlocked(1),false)
})

test('满额回执身份不匹配或提交未知时，不伪造可恢复资源等待',async()=>{
  for(const options of [{wrongIdentity:true},{attempted:true},{save:false}]){
    const h=uploadLoginFixture({...options,classification:'BROWSER_PAGE_LIMIT'});await h.client.runTask(7)
    assert.notEqual(h.client.getAutoPublisherProgress().classification,'BROWSER_PAGE_LIMIT')
    assert.equal(h.cleanups.length,0)
  }
})

test('满额后只读等待，释放页面后自动恢复同一任务一次且其他账号继续',async()=>{
  const h=uploadLoginFixture({classification:'BROWSER_PAGE_LIMIT',fileSelected:false})
  await h.client.runTask(7)
  assert.equal(h.client.getAutoPublisherProgress().resourceAutoResume,true)
  assert.equal(h.client.isResourceWaiting(1),true)
  assert.equal(h.client.isBlocked(1),false)
  const preparations=()=>h.browserCalls.filter(c=>c.action==='prepare-douyin-publish'&&c.queueId===7).length
  await h.client.cycle()
  assert.equal(preparations(),1)
  assert.equal(h.tasks.get(7).platform_status,'needs_review')
  assert.equal(h.tasks.get(9).platform_status,'published')
  h.resources.available=true;h.loggedIn.add(1)
  await h.client.cycle();await h.client.cycle()
  assert.equal(h.tasks.get(7).platform_status,'published')
  assert.equal(preparations(),2)
  assert.equal(h.calls.filter(c=>c.command==='page-resource-wait'&&c.args[3]==='resume').length,1)
  assert.equal(h.tasks.size,3)
})

test('资源释放期间暂停或停止不恢复，取消删除和人工改状态不重置',async()=>{
  for(const mode of ['pause','stop','cancel','delete','review']){
    let h
    h=uploadLoginFixture({classification:'BROWSER_PAGE_LIMIT',fileSelected:false,resourceAvailable:true,
      duringInspect:()=>{
        if(mode==='pause')h.resources.paused=true
        if(mode==='stop')h.client.stop()
        if(mode==='cancel')h.tasks.get(7).status='cancelled'
        if(mode==='delete')h.tasks.delete(7)
        if(mode==='review')h.tasks.get(7).platform_status='submission_uncertain'
      }})
    await h.client.runTask(7);await h.client.cycle()
    assert.equal(h.browserCalls.filter(c=>c.queueId===7&&c.action==='prepare-douyin-publish').length,1,mode)
  }
})

test('已选文件、身份不符、提交未知和旧回执均不进入满额自动恢复',async()=>{
  for(const options of [{fileSelected:true},{fileSelected:undefined},{fileSelected:false,wrongIdentity:true},
    {fileSelected:false,attempted:true},{fileSelected:false,save:false}]){
    const h=uploadLoginFixture({classification:'BROWSER_PAGE_LIMIT',resourceAvailable:true,...options})
    await h.client.runTask(7)
    assert.equal(h.client.isResourceWaiting(1),false)
    assert.notEqual(h.client.getAutoPublisherProgress().resourceAutoResume,true)
  }
})
