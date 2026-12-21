import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'
import ts from 'typescript'
import { parse } from '@vue/compiler-sfc'

const component = async (name) => readFile(new URL(`../src/renderer/src/components/${name}.vue`, import.meta.url), 'utf8')
const selection = await component('SelectionSettingsView')
const queue = await component('PublishQueueView')
const query = await component('ProductQueryView')
const publisher = await readFile(new URL('../src/main/auto_publisher.ts', import.meta.url), 'utf8')

function compileFunction(source, name) {
  const ast = ts.createSourceFile('component.ts', parse(source).descriptor.scriptSetup.content, ts.ScriptTarget.Latest, true)
  const fn = ast.statements.find((node) => ts.isFunctionDeclaration(node) && node.name.text === name)
  assert.ok(fn, name)
  return ts.transpileModule(fn.getText(ast), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
}

test('自动、手动与选品发布不再请求模型检查或准备，不新增模型等待', () => {
  for (const source of [publisher, selection, queue]) {
    assert.doesNotMatch(source, /--check-publish-model|--prepare-publish-model|mark-speech-model-wait/)
    assert.doesNotMatch(source, /checkSpeechModel|originalSpeechTasksStillWaiting|localSpeechModelStillRequired/)
    assert.doesNotMatch(source, /publishSpeechModelWaiting\s*=\s*true/)
  }
  assert.doesNotMatch(queue, /speechModelRequired|preparePublishSpeechModel|准备口播模型/)
  assert.match(publisher, /legacyQueueArgs = \['--speech-model-ready'\]/)
  assert.match(publisher, /confirmed-not-submitted/)
  assert.match(selection, /manualPausePending\(\)/)
})

test('旧模型等待回读后解除，但只有原任务和已到排期的未上传记录可继续', async () => {
  const code = compileFunction(selection, 'refreshBatchPublishCheckpoints')
  for (const scenario of ['ready', 'future', 'cancelled', 'review', 'uncertain', 'different-task']) {
    const item = { productId: 'p-1', publishQueueTaskId: 100, cartAdded: true,
      video9x16: 'D:/isolated/source.mp4', publishSpeechModelWaiting: true }
    const lock = { taskIds: [scenario === 'different-task' ? 101 : 100],
      queueStatuses: [scenario === 'cancelled' ? 'cancelled' : 'scheduled'],
      platformStatuses: [scenario === 'review' ? 'needs_review' : scenario === 'uncertain' ? 'submission_uncertain' : 'not_uploaded'],
      scheduleTimes: [scenario === 'future' ? '2099-01-01T00:00:00' : '2000-01-01T00:00:00'],
      autoPublish: [true], permanentFailures: [false], speechModelWaiting: [true] }
    const run = new Function('loadProductPublishLocks', 'runEngine', 'DB_PATH',
      `${code}; return refreshBatchPublishCheckpoints`)(async () => new Map([['p-1', lock]]),
      () => { throw Error('不应请求模型、写库或执行发布') }, 'D:/isolated/not-used.db')
    await run({ accountId: 1, completed: [item] })
    if (scenario === 'different-task') {
      assert.equal(item.publishSpeechModelWaiting, true, '不能修改其他队列任务的历史检查点')
      assert.equal(item.batchVideoReady, undefined)
    } else {
      assert.equal(item.publishSpeechModelWaiting, false)
      assert.equal(item.batchVideoReady, scenario === 'ready')
    }
  }
})

test('历史特殊队列仍不自动修改，取消模型不绕过原禁区', async () => {
  const code = compileFunction(selection, 'refreshBatchPublishCheckpoints')
  for (const id of [38, 39, 42]) {
    const item = { productId: 'p-1', publishQueueTaskId: id, cartAdded: true, publishSpeechModelWaiting: true }
    const before = JSON.stringify(item)
    const run = new Function('loadProductPublishLocks', `${code}; return refreshBatchPublishCheckpoints`)(
      () => { throw Error('禁区任务不能被回读或恢复') })
    assert.equal(await run({ accountId: 1, completed: [item] }), false)
    assert.equal(JSON.stringify(item), before)
  }
})

test('编辑完成事件只呈现商品信息成片，不再展示或使用旧语音字幕结果', () => {
  const names = ['editStatus', 'editProgress', 'editBusy', 'editEngineId', 'editOutputPath', 'editError']
  const state = Object.fromEntries(names.map((name) => [name, { value: name === 'editBusy' }]))
  let stopped = 0
  const code = compileFunction(query, 'handleVideoEditEvent')
  const run = new Function(...names, 'notifyGlobal', 'offVideoEdit', `${code}; return handleVideoEditEvent`)(
    ...names.map((name) => state[name]), () => {}, () => { stopped += 1 })
  run({ type: 'result', data: { output: 'D:/isolated/result.mp4', subtitle: 'old.srt', subtitleCount: 50 } })
  assert.equal(state.editOutputPath.value, 'D:/isolated/result.mp4')
  assert.equal(state.editBusy.value, false)
  assert.equal(state.editProgress.value, 100)
  assert.match(state.editStatus.value, /保留视频原声/)
  assert.equal(stopped, 1)
  assert.doesNotMatch(query, /editSubtitlePath|首次.*下载.*模型|自动识别语音生成同步字幕/)
})

test('依赖与打包校验不再要求语音模型栈，媒体和OCR组件仍保留', async () => {
  const requirements = await readFile(new URL('../../engine/requirements.txt', import.meta.url), 'utf8')
  const staging = await readFile(new URL('./verify_python_staging.mjs', import.meta.url), 'utf8')
  assert.doesNotMatch(requirements, /faster-whisper/)
  assert.doesNotMatch(staging, /faster_whisper|ctranslate2|huggingface_hub|tokenizers/)
  for (const required of ['ffmpeg.exe', 'ffprobe.exe', 'rapidocr', 'cv2']) assert.ok(staging.includes(required), required)
})
