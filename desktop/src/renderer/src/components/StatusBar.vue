<script setup lang="ts">
import { ref } from 'vue'

defineProps<{
  startupReady: boolean
  startupError: string
  assetCount: number
  recordCount: number
  downloadDir: string
}>()

const cleanup = ref<Awaited<ReturnType<typeof window.api.taskCleanup.preview>> | null>(null)
const cleanupBusy = ref(false)
const cleanupError = ref('')

async function loadCleanupPreview(): Promise<void> {
  cleanupBusy.value = true
  cleanupError.value = ''
  cleanup.value = null
  try {
    cleanup.value = await window.api.taskCleanup.preview()
  } catch (error) {
    cleanupError.value = error instanceof Error ? error.message : String(error)
  } finally {
    cleanupBusy.value = false
  }
}

async function scheduleCleanup(): Promise<void> {
  cleanupBusy.value = true
  cleanupError.value = ''
  try {
    if ((await window.api.taskCleanup.schedule()).scheduled) return
  } catch (error) {
    cleanupError.value = error instanceof Error ? error.message : String(error)
  }
  cleanupBusy.value = false
}

async function openFolder(target: 'downloads' | 'backups'): Promise<void> {
  cleanupError.value = ''
  try {
    await window.api.taskCleanup.openFolder(target)
  } catch (error) {
    cleanupError.value = error instanceof Error ? error.message : String(error)
  }
}
</script>

<template>
  <footer class="status">
    <span class="item">本地素材 <b>{{ assetCount }}</b> 条</span>
    <details class="status-details">
      <summary>本机信息</summary>
      <div class="status-popover">
        <span>记录数：{{ recordCount }}</span>
        <span>下载目录：{{ downloadDir || '尚未设置' }}</span>
        <div class="cleanup-buttons">
          <button class="btn" @click="openFolder('downloads')">打开下载目录</button>
          <button class="btn" :disabled="cleanupBusy" @click="loadCleanupPreview">清理旧任务</button>
          <button class="btn" v-if="cleanup?.lastCleanup" @click="openFolder('backups')">打开清理备份</button>
        </div>
        <div v-if="cleanup" class="cleanup-preview">
          <span>保留账号登录资料、已发布记录 {{ cleanup.published }} 条及成片</span>
          <span v-if="cleanup.protected">保留 {{ cleanup.protected }} 条受保护或待核查的发布记录</span>
          <span>清理 {{ cleanup.batches }} 个选品批次、{{ cleanup.tasks }} 条任务、{{ cleanup.assets }} 条素材记录</span>
          <span>移入备份 {{ cleanup.files }} 个文件（{{ (cleanup.bytes / 1048576).toFixed(1) }} MB）</span>
          <span>确认后重启并备份。每日选品、自动发布及千川自动任务开关会关闭。</span>
          <span>自定义下载目录的文件可通过「打开下载目录」手动检查。</span>
          <span v-if="cleanup.lastCleanup">最近一次备份：{{ cleanup.lastCleanup.backup }}</span>
          <button v-if="cleanup.canApply" class="btn danger" :disabled="cleanupBusy" @click="scheduleCleanup">
            备份并重启清理
          </button>
        </div>
        <span v-if="cleanupBusy" role="status">正在处理…</span>
        <span v-if="cleanupError" class="cleanup-error" role="alert">{{ cleanupError }}</span>
      </div>
    </details>
    <span class="state" :class="{ 'state-error': startupError, 'state-pending': !startupReady && !startupError }" role="status">
      {{ startupError ? '启动失败' : startupReady ? '本机就绪' : '正在启动…' }}
    </span>
  </footer>
</template>

<style scoped>
.status {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 14px;
  background: var(--bg-status);
  border-top: 1px solid var(--border);
  color: var(--text-muted);
  font-size: 12px;
  box-shadow: 0 -1px 0 rgba(0, 0, 0, .025);
  /* 路径可能要选中复制，这里放开文本选择 */
  user-select: text;
}

.item {
  white-space: nowrap;
}

.item b {
  color: var(--text);
  font-weight: 600;
}

.status-details { position: relative; }
.status-details summary { cursor: pointer; color: var(--text-muted); }
.status-popover { position: absolute; z-index: 5; bottom: 28px; left: 0; display: flex; flex-direction: column; gap: 6px; width: min(440px, 75vw); padding: 14px; border: 1px solid var(--border); border-radius: var(--radius); background: #fff; box-shadow: var(--shadow-float); color: var(--text); overflow-wrap: anywhere; }

.cleanup-buttons { display: flex; flex-wrap: wrap; gap: 6px; }
.cleanup-preview { display: grid; gap: 6px; border-top: 1px solid var(--border); padding-top: 8px; }
.cleanup-preview button { justify-self: start; }
.cleanup-error { color: var(--danger, #b42318); }

.state {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--success);
  white-space: nowrap;
}
.state-error { color: var(--danger); }
.state-pending { color: var(--text-muted); }
.state::before { content: ''; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
</style>
