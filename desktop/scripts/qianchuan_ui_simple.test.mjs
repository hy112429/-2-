import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'
import * as vue from 'vue'
import { compile } from '@vue/compiler-dom'
import { parse } from '@vue/compiler-sfc'
import { renderToString } from '@vue/server-renderer'

const source = await readFile(new URL('../src/renderer/src/components/QianchuanWorkflowView.vue', import.meta.url), 'utf8')
const plans = await readFile(new URL('../src/renderer/src/components/QianchuanPlansView.vue', import.meta.url), 'utf8')
function nodes(source) {
  const result = []
  function visit(n) { if(n.type === 1) result.push(n); for(const child of n.children ?? []) visit(child) }
  visit(parse(source).descriptor.template.ast)
  return result
}
function attr(node, name) { return node.props.find(p => p.type === 6 && p.name === name)?.value?.content }
function fragment(source, cls) {
  const node=nodes(source).find(n=>(attr(n,'class') ?? '').split(' ').includes(cls))
  assert.ok(node,cls); return node.loc.source
}
const header = fragment(source, 'workflow-heading')
function context(overrides={}) {
  const actions=[]
  return { workflowView:'plans',workflowBusy:false,planActionBusy:false,previewLoading:false,
    executionSettingsLoading:false,executionSettingsSaving:false,waitingForWorkflowLogin:false,
    savedTargets:[{accountId:1}],currentPreview:null,canStartPreviewedRun:false,
    executeSavedScope:()=>actions.push('saved'),loadExecutionPreview:()=>actions.push('preview'),
    runWorkflow:()=>actions.push('run'),openSettingsDialog:()=>actions.push('settings'),
    openMaterialsDialog:()=>actions.push('materials'),emit:(...args)=>actions.push(args),actions,...overrides }
}
function renderTree(template, data) {
  const render=new Function('Vue',compile(template,{mode:'function',prefixIdentifiers:true}).code)(vue)
  return render.call(data,data,[])
}
function elements(tree) {
  if(!tree || typeof tree !== 'object') return []
  return [tree,...(Array.isArray(tree.children)?tree.children.flatMap(elements):[])]
}
function primary(data) {
  const buttons=elements(renderTree(header,data)).filter(n=>n.type==='button' && n.props?.class==='btn primary')
  assert.equal(buttons.length,1,'顶部只有一个主操作'); return buttons[0]
}
async function html(template,data) {
  const warnings=[]
  const app=vue.createSSRApp({setup:()=>data,render:new Function('Vue',compile(template,{mode:'function',prefixIdentifiers:true}).code)(vue)})
  app.config.warnHandler=m=>warnings.push(m)
  const result=await renderToString(app);assert.deepEqual(warnings,[]);return result
}

test('主入口分别复用已保存范围、读取限定范围和继续投放，渲染不执行业务',()=>{
  for(const [state,action,label] of [
    [{},'saved','开始投放'],
    [{savedTargets:[]},'saved','设置投放账号'],
    [{workflowView:'execution'},'preview','查看可投商品'],
    [{workflowView:'execution',currentPreview:{},canStartPreviewedRun:true},'run','继续投放所列商品'],
    [{workflowBusy:true},'saved','查看投放进度'],
    [{workflowBusy:true,waitingForWorkflowLogin:true},'saved','查看登录提示']]) {
    const data=context(state),button=primary(data)
    assert.deepEqual(data.actions,[]);assert.ok(button.children.includes(label));assert.equal(button.props.disabled,false)
    button.props.onClick();assert.deepEqual(data.actions,[action])
  }
})
test('读取、保存和计划操作期间禁用主入口，无可投商品时不允许继续',()=>{
  for(const state of [{previewLoading:true},{executionSettingsLoading:true},{executionSettingsSaving:true},{planActionBusy:true},
    {workflowView:'execution',currentPreview:{},canStartPreviewedRun:false},
    {workflowView:'execution',currentPreview:{},canStartPreviewedRun:true,planActionBusy:true}]) {
    const data=context(state);assert.equal(primary(data).props.disabled,true);assert.deepEqual(data.actions,[])
  }
})
test('素材和诊断收进原生折叠工具，原入口和执行中禁用保留',async()=>{
  const tools=fragment(source,'workflow-tools'),data=context({workflowBusy:true})
  const tree=elements(renderTree(tools,data))
  assert.ok(tree.some(n=>n.type==='details'&&!n.props?.open))
  const buttons=tree.filter(n=>n.type==='button')
  assert.equal(buttons.length,3);assert.equal(buttons[0].props.disabled,true)
  buttons[1].props.onClick();buttons[2].props.onClick()
  assert.deepEqual(data.actions,[['navigate','千川日志'],['open-qianchuan-accounts']])
  assert.match(await html(tools,data),/更多工具/)
})
test('待确认预算和待处理计划自动展开，成功记录不冒充待处理',()=>{
  const ast=nodes(plans).find(n=>attr(n,'class')==='plan-product-history')
  const bind=ast.props.find(p=>p.type===7&&p.name==='bind'&&p.arg?.content==='open')
  const check=new Function('group',`return ${bind.exp.content}`)
  for(const status of ['ready','blocked','needs_review','confirm_required']) assert.equal(check({status}),true)
  for(const status of ['published','scheduled','submitting','skipped','material']) assert.equal(check({status}),false)
  assert.match(ast.loc.source,/@click="publishPlan\(plan\)">确认预算并发布/)
  assert.match(ast.loc.source,/@click="resolvePlan\(plan, true\)"/)
})
test('状态名称面向用户，仍区分准备、确认、审核和真实成功',()=>{
  for(const [text,name] of [[source,'previewStates'],[plans,'productStatusLabels']]) {
    const ast=ts.createSourceFile('view.ts',parse(text).descriptor.scriptSetup.content,ts.ScriptTarget.Latest,true)
    const decl=ast.statements.filter(ts.isVariableStatement).flatMap(s=>[...s.declarationList.declarations]).find(d=>d.name.getText(ast)===name)
    const labels=new Function(`return (${decl.initializer.getText(ast)})`.replace('existingPlanSkipLabel',JSON.stringify('已有投放计划')))()
    assert.match(labels.ready,/确认预算/);assert.match(labels.material,/准备素材/)
    assert.equal(labels.blocked,'需要处理');assert.notEqual(labels.review,labels.published)
  }
})
test('预算确认、保存应用确认、单品目标和发布回执守卫保持在原流程中',()=>{
  assert.match(source,/if \(!window\.confirm\(`本轮拟提交以下商品：[\s\S]*?确认后，符合条件的商品将在千川提交并启动付费投放。现在执行？/)
  assert.match(source,/已保留.*待发布计划，已暂停在预算确认前/)
  assert.match(source,/\(!productId \|\| candidate\.productId === productId\)/)
  assert.match(source,/remote_plan_id/)
  assert.match(plans,/confirm\(`/)
  assert.match(plans,/@click="emit\('run-product', group.candidate.publishQueueId, group.candidate.accountId, group.candidate.qianchuanAccountId, group.candidate.productId\)"/)
  assert.match(source,/@click="finishWorkflowLoginWait\(true\)">登录后继续/)
  assert.match(source,/@click="finishWorkflowLoginWait\(false\)">结束本轮/)
})
test('商品预览、单品操作和历史查询保留，历史记录默认折叠',()=>{
  assert.match(fragment(source,'execution-preview-panel'),/@click="runWorkflow\(item.candidate.publishQueueId\)"/)
  assert.doesNotMatch(fragment(source,'qc-overview').split('>')[0],/\bopen\b/)
  assert.match(source,/label="本轮执行进度" v-bind="executionPager"/)
  assert.match(source,/v-bind="overviewPager"/)
})

function evaluateFunction(text, name, bindings) {
  const code=parse(text).descriptor.scriptSetup.content
  const ast=ts.createSourceFile('view.ts',code,ts.ScriptTarget.Latest,true)
  const fn=ast.statements.find(s=>ts.isFunctionDeclaration(s)&&s.name?.text===name)
  assert.ok(fn,name)
  const js=ts.transpileModule(fn.getText(ast),{compilerOptions:{target:ts.ScriptTarget.ES2022}}).outputText
  return new Function(...Object.keys(bindings),`${js};return ${name}`)(...Object.values(bindings))
}
test('单品执行仍核对账号、主体、广告主和商品ID，队列38与39保持禁止',()=>{
  const match=evaluateFunction(source,'candidateMatchesBinding',{})
  const binding={account_id:1,qianchuan_account_id:2,principal_account_id:3,qc_id:'10000001'}
  const candidate={publishQueueId:7,accountId:1,qianchuanAccountId:2,principalAccountId:3,advertiserId:'10000001',productId:'123456789'}
  assert.equal(match(candidate,binding,'123456789'),true)
  for(const delta of [{publishQueueId:38},{publishQueueId:39},{accountId:2},{qianchuanAccountId:4},
    {principalAccountId:4},{advertiserId:'10000002'},{productId:'987654321'}]) assert.equal(match({...candidate,...delta},binding,'123456789'),false)
})
test('真实单计划发布函数取消预算确认时零提交，确认后才传原预算和计划',async()=>{
  for(const mode of ['cancel','confirm','wrong-account','scheduled','dirty','invalid-budget']) {
    const calls=[], strategy={daily_budget_yuan:mode==='invalid-budget'?0:200}
    const data={busy:vue.ref(false),message:vue.ref(''),settingsDirty:vue.ref(mode==='dirty'),accountId:vue.ref(1),
      qianchuanAccountId:vue.ref(2),selectedQcName:vue.ref('隔离广告主'),planStrategy:()=>strategy,
      strategySummary:s=>`日预算 ${s.daily_budget_yuan} 元`,checked:x=>x,refreshPlanData:async()=>calls.push('refresh'),
      window:{confirm:text=>{calls.push({confirm:text});return mode==='confirm'},api:{qianchuan:{runPlan:async(...args)=>{calls.push({run:args});return {job:{status:'published',remote_plan_id:'12345678'}}}}}}
    }
    const publish=evaluateFunction(plans,'publishPlan',data)
    const plan={id:7,status:'ready',account_id:mode==='wrong-account'?9:1,qianchuan_account_id:2,
      schedule_state:mode==='scheduled'?'scheduled':'',execution_strategy_json:'saved-strategy',product_id:'123456789'}
    await publish(plan)
    const submissions=calls.filter(x=>x.run)
    assert.equal(submissions.length,mode==='confirm'?1:0,mode)
    if(mode==='confirm') {assert.deepEqual(submissions[0].run,[7,200,'saved-strategy']);assert.match(data.message.value,/12345678/)}
    if(mode==='cancel') {assert.equal(calls.length,1);assert.match(calls[0].confirm,/付费计划/);assert.match(calls[0].confirm,/200/)}
    if(!['cancel','confirm'].includes(mode)) assert.equal(calls.length,0)
    assert.equal(data.busy.value,false)
  }
})
