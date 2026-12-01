<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { notifyGlobal } from '../utils/notifications'
import { useAppRefresh } from '../utils/app_refresh'

/**
 * 通用链接批量解析下载工具（T-11 真实任务接入 UI）
 * ─────────────────────────────────────────────
 * 打通「粘贴多条链接 → 逐条解析 → 批量下载 → 打开文件」闭环：
 *   · 解析：engine.run link_batch.py（统一入口，抖音/头条/小红书自动识别；
 *           小红书登录 cookie 走 stdin，不经过进程命令行）
 *   · 下载：复用 download_queue.py（并发/退避重试/断点续传/SQLite 记账）
 *           落盘 {下载目录}\抖音素材\{日期}\{vid}.mp4
 * 复用产出：engine.ts（子进程管家 + NDJSON 事件流 + 进程树取消）、
 *           link_parser.py / link_batch.py、download_queue.py、app-dirs.ts
 */

// ---- 连通性测试（沿袭 EngineConsole） ----
const pingState = ref<'idle' | 'running' | 'ok' | 'fail'>('idle')
const pingDetail = ref('')

async function testPing(): Promise<void> {
  if (pingState.value === 'running') return
  pingState.value = 'running'
  pingDetail.value = ''
  const res = await window.api.engine.ping()
  if (res.ok) {
    pingState.value = 'ok'
    pingDetail.value = `Python ${res.python} ｜ requests=${res.requests ?? '?'} ｜ ${res.engine_dir ?? ''}`
  } else {
    pingState.value = 'fail'
    pingDetail.value = res.error ?? '连通性测试失败'
  }
}

// ---- 批量链接解析 ----
interface ParseOutcome {
  ok?: boolean
  platform?: string
  tid?: string
  input?: string
  title?: string | null
  author?: string | null
  duration_ms?: number | null
  cover_url?: string | null
  no_watermark_url?: string | null
  watermarked_url?: string | null
  aweme_id?: string | null
  note_id?: string | null
  video_id?: string | null
  error?: string | null
}

type DownloadStatus = 'pending' | 'running' | 'retrying' | 'success' | 'failed' | 'skipped'
interface LinkItem extends ParseOutcome {
  tid: string
  parseStatus: 'pending' | 'success' | 'failed'
  parseMessage: string
  downloadTaskId?: string
  downloadStatus?: DownloadStatus
  downloadPercent: number
  downloadAttempts: number
  downloadMessage: string
  file_path?: string
}

const linkText = ref('')
const parsing = ref(false)
const parseEngineId = ref('')
const linkItems = ref<LinkItem[]>([])
const parseSummary = ref('')
const parseErr = ref('')
let parseStartedAt = 0

watch(parseErr, (message) => {
  if (message) notifyGlobal(message, 'error')
})

const PLATFORM_TEXT: Record<string, string> = {
  douyin: '抖音',
  xiaohongshu: '小红书',
  toutiao: '头条/西瓜'
}

const inputCount = computed(() => linkText.value.split(/\r?\n/).map((value) => value.trim()).filter(Boolean).length)
const parseSuccessCount = computed(() => linkItems.value.filter((item) => item.parseStatus === 'success' && item.no_watermark_url).length)

function parseVideoId(item: LinkItem): string {
  return item.video_id ?? item.note_id ?? item.aweme_id ?? item.tid
}

function contentKey(item: LinkItem): string {
  const videoId = item.video_id ?? item.note_id ?? item.aweme_id
  return videoId ? `${item.platform ?? 'video'}:${videoId}` : `${item.platform ?? 'video'}:${item.no_watermark_url ?? item.input ?? item.tid}`
}

const downloadableItems = computed(() => {
  const seen = new Set<string>()
  return linkItems.value.filter((item) => {
    if (item.parseStatus !== 'success' || !item.no_watermark_url) return false
    const key = contentKey(item)
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
})
const duplicateDownloadCount = computed(() => Math.max(0, parseSuccessCount.value - downloadableItems.value.length))
const queueItems = computed(() => linkItems.value.filter((item) => item.downloadTaskId))
const queueFinishedCount = computed(() => queueItems.value.filter((item) => ['success', 'failed', 'skipped'].includes(item.downloadStatus ?? '')).length)
const queuePercent = computed(() => {
  if (!queueItems.value.length) return 0
  const total = queueItems.value.reduce((sum, item) => {
    return sum + (['success', 'failed', 'skipped'].includes(item.downloadStatus ?? '') ? 100 : item.downloadPercent)
  }, 0)
  return Math.round(total / queueItems.value.length)
})

function safeFileName(value: string): string {
  return value.replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_').replace(/[. ]+$/g, '').slice(0, 100) || 'video'
}

async function parseLink(): Promise<void> {
  const links = linkText.value.split(/\r?\n/).map((value) => value.trim()).filter(Boolean)
  if (!links.length || parsing.value || queueRunning.value) return
  linkItems.value = links.map((input, index) => ({
    tid: `lk-${index + 1}`,
    input,
    parseStatus: 'pending',
    parseMessage: '等待解析',
    downloadPercent: 0,
    downloadAttempts: 0,
    downloadMessage: ''
  }))
  parseSummary.value = ''
  parseErr.value = ''
  parseStartedAt = performance.now()
  parsing.value = true
  // 小红书需登录态：导出小红书 cookie（未登录则为空，小红书条目会提示登录）
  let cookie = ''
  try {
    const sess = await window.api.login.exportForEngine('xiaohongshu')
    cookie = sess?.cookieHeader ?? ''
  } catch {
    cookie = ''
  }
  try {
    const reply = await window.api.engine.run({
      script: 'link_batch.py',
      stdinJson: { links, cookie, timeout: 15 } // 登录态走 stdin，不落盘、不过命令行
    })
    if (!reply.taskId) {
      parsing.value = false
      parseErr.value = reply.error ?? '解析启动失败'
      return
    }
    parseEngineId.value = reply.taskId
  } catch (error) {
    parsing.value = false
    parseErr.value = `解析启动失败：${String(error)}`
  }
}

const copied = ref(false)
const copiedTid = ref('')
async function copyUrl(item: LinkItem): Promise<void> {
  const url = item.no_watermark_url
  if (!url) return
  try {
    await navigator.clipboard.writeText(url)
    copied.value = true
    copiedTid.value = item.tid
    window.setTimeout(() => {
      copied.value = false
      copiedTid.value = ''
    }, 1500)
  } catch {
    /* 剪贴板不可用时静默 */
  }
}

// ---- 批量下载（走 download_queue.py） ----
const downloadDir = ref('')
const queueRunning = ref(false)
const queueEngineId = ref('')
const queueSummary = ref('')

watch(queueSummary, (message) => {
  if (message && !queueRunning.value) notifyGlobal(message)
})

const STATUS_TEXT: Record<DownloadStatus, string> = {
  pending: '等待',
  running: '下载中',
  retrying: '重试',
  success: '成功',
  failed: '失败',
  skipped: '跳过'
}

async function downloadParsed(): Promise<void> {
  const items = downloadableItems.value
  if (!items.length || queueRunning.value || parsing.value) return
  const date = new Date().toISOString().slice(0, 10)
  const usedNames = new Set<string>()
  const tasks = items.map((item) => {
    const videoId = safeFileName(parseVideoId(item))
    let fileName = videoId
    let suffix = 2
    while (usedNames.has(fileName.toLocaleLowerCase())) {
      fileName = `${videoId}-${suffix}`
      suffix += 1
    }
    usedNames.add(fileName.toLocaleLowerCase())
    const taskId = `q-${item.tid}`
    item.downloadTaskId = taskId
    item.downloadStatus = 'pending'
    item.downloadPercent = 0
    item.downloadAttempts = 0
    item.downloadMessage = '等待中'
    item.file_path = undefined
    return {
      id: taskId,
      url: item.no_watermark_url as string,
      dest: `${downloadDir.value}\\抖音素材\\${date}\\${fileName}.mp4`
    }
  })
  queueSummary.value = ''
  queueEngineId.value = ''
  queueRunning.value = true
  try {
    const reply = await window.api.engine.run({
      script: 'download_queue.py',
      args: ['--workers', '1', '--max-retries', '3'],
      stdinJson: tasks
    })
    if (!reply.taskId) {
      queueRunning.value = false
      queueSummary.value = `队列启动失败：${reply.error ?? '未知错误'}`
      items.forEach((item) => {
        item.downloadStatus = 'failed'
        item.downloadMessage = queueSummary.value
      })
      return
    }
    queueEngineId.value = reply.taskId
  } catch (error) {
    queueRunning.value = false
    queueSummary.value = `队列启动失败：${String(error)}`
    items.forEach((item) => {
      item.downloadStatus = 'failed'
      item.downloadMessage = queueSummary.value
    })
  }
}

async function cancelQueue(): Promise<void> {
  if (!queueEngineId.value) return
  await window.api.engine.cancel(queueEngineId.value)
  // 终态 error 事件由主进程补发
}

async function openQueueFolder(filePath: string): Promise<void> {
  await window.api.assets.openFolder(filePath)
}

// ---- 事件流（先订阅再启动，避免竞态） ----
let off: (() => void) | undefined

function onEngineEvent(e: EngineEventPayload): void {
  if (e.taskId === parseEngineId.value) {
    if (e.type === 'task' && e.tid) {
      const item = linkItems.value.find((row) => row.tid === e.tid)
      if (item) {
        item.parseStatus = e.status === 'success' ? 'success' : 'failed'
        item.parseMessage = e.message ?? (item.parseStatus === 'success' ? '解析成功' : '解析失败')
      }
    } else if (e.type === 'result') {
      parsing.value = false
      parseEngineId.value = ''
      const elapsedSeconds = parseStartedAt ? (performance.now() - parseStartedAt) / 1000 : 0
      parseStartedAt = 0
      const data = (e.data ?? {}) as { total?: number; ok?: number; failed?: number; items?: ParseOutcome[] }
      const byTid = new Map<string, ParseOutcome>()
      for (const item of Array.isArray(data.items) ? data.items : []) {
        if (item.tid) byTid.set(item.tid, item)
      }
      linkItems.value = linkItems.value.map((row) => {
        const parsed = byTid.get(row.tid)
        if (!parsed) return { ...row, parseStatus: 'failed', parseMessage: '解析结果缺失' }
        return {
          ...row,
          ...parsed,
          tid: row.tid,
          parseStatus: parsed.ok ? 'success' : 'failed',
          parseMessage: parsed.ok ? (parsed.title || '解析成功') : (parsed.error || '解析失败')
        }
      })
      parseSummary.value = `解析完成：成功 ${data.ok ?? 0} / 失败 ${data.failed ?? 0}，耗时 ${elapsedSeconds.toFixed(1)} 秒`
      if (data.ok) notifyGlobal(parseSummary.value, 'success')
      if (downloadableItems.value.length) void downloadParsed()
    } else if (e.type === 'error') {
      parsing.value = false
      parseEngineId.value = ''
      parseStartedAt = 0
      parseErr.value = e.message ?? '解析出错'
      linkItems.value = linkItems.value.map((row) => row.parseStatus === 'pending'
        ? { ...row, parseStatus: 'failed', parseMessage: parseErr.value }
        : row)
    }
    return
  }
  if (e.taskId === queueEngineId.value) {
    if (e.type === 'task' && e.tid) {
      const item = linkItems.value.find((row) => row.downloadTaskId === e.tid)
      if (item) {
        item.downloadStatus = (e.status ?? 'running') as DownloadStatus
        item.downloadPercent = e.percent ?? (['success', 'failed', 'skipped'].includes(item.downloadStatus) ? 100 : 0)
        item.downloadAttempts = e.attempts ?? item.downloadAttempts
        item.downloadMessage = e.message ?? ''
        item.file_path = e.file_path
      }
    } else if (e.type === 'stage') {
      queueSummary.value = e.stage ?? ''
    } else if (e.type === 'result') {
      queueRunning.value = false
      const d = e.data as { success?: number; failed?: number; skipped?: number; canceled?: boolean } | undefined
      queueSummary.value =
        `${d?.canceled ? '批量下载已取消' : '批量下载完成'}：成功 ${d?.success ?? 0} / 失败 ${d?.failed ?? 0} / 跳过 ${d?.skipped ?? 0}${duplicateDownloadCount.value ? ` / 合并重复 ${duplicateDownloadCount.value}` : ''}`
    } else if (e.type === 'error') {
      queueRunning.value = false
      queueSummary.value = e.message ?? '下载出错'
      linkItems.value.forEach((item) => {
        if (item.downloadStatus === 'pending' || item.downloadStatus === 'running' || item.downloadStatus === 'retrying') {
          item.downloadStatus = 'failed'
          item.downloadMessage = queueSummary.value
        }
      })
    }
  }
}

useAppRefresh(async () => { downloadDir.value = await window.api.dir.getDownloadDir() })
onMounted(async () => {
  downloadDir.value = await window.api.dir.getDownloadDir()
  off = window.api.engine.onEvent(onEngineEvent)
})
onBeforeUnmount(() => {
  off?.()
})
</script>

<template>
  <section class="link-tool" data-workspace-section="connection-link">
    <header class="head">
      <h3>链接解析下载</h3>
      <button class="btn" :disabled="pingState === 'running'" @click="testPing">
        测试连通性
      </button>
      <span class="badge" :class="pingState">
        {{ pingState === 'idle' ? '未测试' : pingState === 'running' ? '检测中…' : pingState === 'ok' ? '正常' : '失败' }}
      </span>
    </header>
    <p class="detail">{{ pingDetail }}</p>

    <!-- 链接输入 + 解析 -->
    <textarea
      v-model="linkText"
      class="link-input"
      rows="4"
      placeholder="每行粘贴一个链接：抖音分享链接 / 视频页链接 / 口令文本 / 视频ID / 小红书笔记链接"
      :disabled="parsing || queueRunning"
    />
    <div class="row">
      <button class="btn primary" :disabled="parsing || queueRunning || !linkText.trim()" @click="parseLink">
        {{ parsing ? '逐条解析中…' : inputCount > 1 ? `解析 ${inputCount} 条链接` : '解析链接' }}
      </button>
      <span class="hint">每行一条，逐条解析；支持抖音/小红书/头条，小红书需先登录</span>
    </div>
    <p v-if="parseErr" class="error-text">{{ parseErr }}</p>
    <p v-else-if="parseSummary" class="summary">{{ parseSummary }}{{ duplicateDownloadCount ? `；${duplicateDownloadCount} 条重复视频会合并` : '' }}{{ downloadableItems.length ? '；即将自动开始下载' : '' }}</p>

    <!-- 每条链接单独显示解析结果与下载状态 -->
    <div v-if="linkItems.length" class="batch-results">
      <div class="batch-results-head"><strong>链接结果（{{ linkItems.length }}）</strong><span>解析成功 {{ parseSuccessCount }} 条</span></div>
      <article v-for="item in linkItems" :key="item.tid" class="result-card" :class="item.parseStatus === 'failed' ? 'bad' : 'ok'">
        <div class="r-top">
          <span class="r-platform">{{ PLATFORM_TEXT[item.platform ?? ''] ?? item.platform ?? '链接' }}</span>
          <span class="r-state" :class="item.parseStatus === 'success' ? 'ok' : item.parseStatus === 'failed' ? 'bad' : ''">
            {{ item.parseStatus === 'pending' ? '解析中' : item.parseStatus === 'success' ? '解析成功' : '解析失败' }}
          </span>
        </div>
        <div v-if="item.title" class="r-row r-title">
          <span class="r-label">标题</span><span class="r-val">{{ item.title }}</span>
        </div>
        <div class="r-row">
          <span class="r-label">输入</span><span class="r-val mono" :title="item.input">{{ item.input }}</span>
        </div>
        <div v-if="item.video_id" class="r-row"><span class="r-label">视频 ID</span><span class="r-val mono">{{ item.video_id }}</span></div>
        <div v-if="item.no_watermark_url" class="r-row r-url">
          <span class="r-label">无水印地址</span>
          <span class="r-val mono" :title="item.no_watermark_url">{{ item.no_watermark_url }}</span>
          <button class="btn tiny" :disabled="copied && copiedTid === item.tid" @click="copyUrl(item)">
            {{ copied && copiedTid === item.tid ? '已复制' : '复制' }}
          </button>
        </div>
        <div v-if="item.parseStatus === 'failed'" class="r-error">{{ item.error || item.parseMessage }}</div>
        <div v-if="item.downloadTaskId" class="item-download">
          <div class="item-download-head">
            <strong>{{ STATUS_TEXT[item.downloadStatus ?? 'pending'] }} {{ item.downloadPercent }}%{{ item.downloadAttempts ? `（重试 ${item.downloadAttempts} 次）` : '' }}</strong>
            <span>{{ item.downloadMessage }}</span>
          </div>
          <div class="bar item-bar"><div class="bar-fill" :style="{ width: item.downloadPercent + '%' }" /></div>
          <div v-if="item.file_path" class="path-row">
            <button class="btn tiny" title="打开所在文件夹" @click="openQueueFolder(item.file_path!)">📁</button>
            <span class="path mono" :title="item.file_path">{{ item.file_path }}</span>
          </div>
        </div>
        <p v-else-if="item.parseStatus === 'success' && item.no_watermark_url && !downloadableItems.some((row) => row.tid === item.tid)" class="duplicate-note">
          与前面的链接指向同一视频，批量下载时会合并处理。
        </p>
        <p v-else-if="item.parseStatus === 'success' && !item.downloadTaskId" class="item-pending">等待加入下载队列</p>
      </article>
    </div>

    <!-- 下载 -->
    <div class="row">
      <button
        class="btn primary"
        :disabled="!parseSummary || !downloadableItems.length || parsing || queueRunning"
        @click="downloadParsed"
      >
        {{ queueRunning ? `批量下载中 ${queueFinishedCount}/${queueItems.length}` : `下载已解析视频（${downloadableItems.length}）` }}
      </button>
      <button class="btn danger" :disabled="!queueRunning" @click="cancelQueue">取消</button>
      <span v-if="queueSummary" class="summary">{{ queueSummary }}</span>
    </div>

    <div v-if="queueItems.length" class="bar batch-bar">
      <div class="bar-fill" :style="{ width: queuePercent + '%' }" />
      <span class="bar-text">批量进度 {{ queueFinishedCount }}/{{ queueItems.length }} · {{ queuePercent }}%</span>
    </div>
  </section>
</template>

<style scoped>
.link-tool {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  padding: 12px;
  gap: 8px;
  overflow-y: auto;
  background: linear-gradient(180deg, #ffffff, var(--bg-app));
}

.head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.head h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
}

.btn {
  border: 1px solid var(--border);
  background: var(--bg-status);
  color: var(--text);
  border-radius: var(--radius);
  padding: 4px 12px;
  font-size: 12px;
  cursor: pointer;
}

.btn:hover:not(:disabled) {
  border-color: var(--brand);
  color: var(--brand);
  background: var(--brand-soft);
}
.btn.primary:hover:not(:disabled) { background: var(--brand); color: #fff; }

.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.btn.primary {
  background: var(--brand);
  border-color: var(--brand);
  color: #fff;
}

.btn.danger {
  border-color: #dc2626;
  color: #dc2626;
}

.btn.tiny {
  padding: 1px 8px;
  font-size: 11px;
  flex-shrink: 0;
}

.badge {
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 10px;
  background: var(--bg-placeholder);
  color: var(--text-muted);
}

.badge.ok {
  background: rgba(22, 163, 74, 0.12);
  color: #16a34a;
}

.badge.fail {
  background: rgba(220, 38, 38, 0.12);
  color: #dc2626;
}

.detail {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
  word-break: break-all;
  min-height: 16px;
}

.link-input {
  flex-shrink: 0;
  padding: 8px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--bg-panel);
  color: var(--text);
  font-size: 13px;
  font-family: inherit;
  resize: vertical;
  min-height: 78px;
  line-height: 1.5;
}

.row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  flex-shrink: 0;
}

.hint {
  font-size: 12px;
  color: var(--text-muted);
}

.error-text {
  margin: 0;
  font-size: 12px;
  color: #dc2626;
  word-break: break-all;
}

.summary {
  font-size: 12px;
  color: var(--text-muted);
}

/* ---------- 解析结果卡 ---------- */
.result-card {
  flex-shrink: 0;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 10px;
  font-size: 13px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  background: var(--bg-status);
}

.result-card.bad {
  border-color: rgba(220, 38, 38, 0.5);
}

.r-top {
  display: flex;
  align-items: center;
  gap: 8px;
}

.r-platform {
  font-size: 12px;
  padding: 1px 8px;
  border-radius: 10px;
  background: var(--bg-placeholder);
  color: var(--text-muted);
}

.r-state {
  font-size: 12px;
  padding: 1px 8px;
  border-radius: 10px;
}

.r-state.ok {
  background: rgba(22, 163, 74, 0.12);
  color: #16a34a;
}

.r-state.bad {
  background: rgba(220, 38, 38, 0.12);
  color: #dc2626;
}

.r-row {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  min-width: 0;
}

.r-title {
  flex-direction: column;
  gap: 2px;
}

.r-label {
  flex-shrink: 0;
  color: var(--text-muted);
  font-size: 12px;
}

.r-label.r-sep {
  margin-left: 12px;
}

.r-val {
  color: var(--text);
  word-break: break-all;
  min-width: 0;
}

.r-url .r-val {
  flex: 1;
  font-size: 11px;
}

.mono {
  font-family: Consolas, monospace;
  word-break: break-all;
}

.r-error {
  font-size: 12px;
  color: #dc2626;
  word-break: break-all;
}

/* ---------- 下载进度 ---------- */
.bar {
  position: relative;
  height: 18px;
  flex-shrink: 0;
  background: var(--bg-placeholder);
  border-radius: var(--radius);
  overflow: hidden;
}

.bar-fill {
  height: 100%;
  background: var(--brand);
  transition: width 0.15s ease;
  width: 0;
}

.bar-text {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  color: var(--text);
}

.q-msg {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
  word-break: break-all;
}

.path-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.path {
  font-size: 11px;
  color: var(--text-muted);
  word-break: break-all;
}

.batch-results {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.batch-results-head,
.item-download-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
  font-size: 12px;
}

.batch-results-head span,
.item-download-head span {
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.item-download {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding-top: 4px;
  border-top: 1px solid var(--border);
}

.item-bar {
  height: 6px;
}

.duplicate-note,
.item-pending {
  margin: 0;
  font-size: 11px;
  color: var(--text-muted);
}

.batch-bar {
  height: 20px;
}

.link-tool { gap: 12px; padding: 14px; background: transparent; }
.head h3 { font-size: 18px; letter-spacing: -.02em; }
.btn { min-height: 32px; border-radius: var(--radius-control); }
.result-card { border-radius: var(--radius); box-shadow: var(--shadow-card); }
</style>
