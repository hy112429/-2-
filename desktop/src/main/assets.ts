import { BrowserWindow, ipcMain, shell } from 'electron'
import { readFileSync } from 'fs'

export interface MaterialScreeningDetail {
  kind: 'duplicate' | 'watermark'
  item: string
  reason: string
  overlap?: number
  matched?: string
}

export interface MaterialDownloadProgress {
  id: string
  source: 'cart' | 'postPublish'
  accountId: number
  accountName?: string
  productId: string
  status: 'queued' | 'preparing' | 'downloading' | 'verifying' | 'retrying' | 'completed' | 'partial' | 'failed' | 'skipped' | 'exhausted'
  completedCount: number
  targetCount?: number
  fileIndex?: number
  fileTotal?: number
  filePercent?: number
  retryAt?: string
  reason?: string
  screening?: MaterialScreeningDetail[]
  updatedAt: number
}

export interface MaterialDownloadSnapshot {
  revision: number
  rows: MaterialDownloadProgress[]
}

export interface MaterialDownloadUpdate extends MaterialDownloadSnapshot {
  removedIds: string[]
}

const materialDownloads = new Map<string, MaterialDownloadProgress>()
const changedDownloads = new Set<string>()
const finishedDownloadStatuses = new Set(['completed', 'partial', 'failed', 'skipped', 'exhausted'])
let downloadRevision = 0
let downloadUpdateTimer: ReturnType<typeof setTimeout> | undefined

function queueDownloadUpdate(id: string): void {
  changedDownloads.add(id)
  downloadRevision += 1
  if (downloadUpdateTimer) return
  downloadUpdateTimer = setTimeout(() => {
    downloadUpdateTimer = undefined
    const update: MaterialDownloadUpdate = { revision: downloadRevision, rows: [], removedIds: [] }
    for (const key of changedDownloads) {
      const row = materialDownloads.get(key)
      if (row) update.rows.push(row)
      else update.removedIds.push(key)
    }
    changedDownloads.clear()
    for (const window of BrowserWindow.getAllWindows()) {
      if (!window.isDestroyed() && !window.webContents.isDestroyed()) {
        window.webContents.send('assets:downloadProgress', update)
      }
    }
  }, 250)
}

export function startMaterialDownload(task: Pick<MaterialDownloadProgress, 'id' | 'source' | 'accountId' | 'productId' | 'status'>): void {
  const previous = materialDownloads.get(task.id)
  const screening = previous?.source === task.source && previous.accountId === task.accountId && previous.productId === task.productId
    ? previous.screening : undefined
  materialDownloads.set(task.id, { ...task, screening, completedCount: 0, updatedAt: Date.now() })
  queueDownloadUpdate(task.id)
}

type MaterialDownloadPatch = Partial<Omit<MaterialDownloadProgress, 'id' | 'source' | 'accountId' | 'productId' | 'updatedAt'>>

function safeProgressText(text: string): string {
  return text
    .replace(/https?:\/\/[^\s"'<>]+/gi, '[链接已省略]')
    .replace(/[\w.-]*(?:authorization|cookie|token|secret|password|signature)[\w.-]*["']?\s*[:=][^\r\n]*/gi, '[凭证已省略]')
    .replace(/\bBearer\s+\S+/gi, '[凭证已省略]')
    .replace(/\s+/g, ' ').slice(0, 240)
}

export function updateMaterialDownload(id: string, patch: MaterialDownloadPatch): void {
  const row = materialDownloads.get(id)
  if (!row) return
  if (patch.reason) {
    patch = { ...patch, reason: safeProgressText(patch.reason) }
  }
  if ((Object.keys(patch) as Array<keyof MaterialDownloadPatch>).every(key => row[key] === patch[key])) return
  materialDownloads.set(id, { ...row, ...patch, updatedAt: Date.now() })
  queueDownloadUpdate(id)
  if (!patch.status || !finishedDownloadStatuses.has(patch.status)) return
  const finished = [...materialDownloads.values()].filter(item => finishedDownloadStatuses.has(item.status))
    .sort((a, b) => b.updatedAt - a.updatedAt)
  for (const item of finished.slice(40)) {
    materialDownloads.delete(item.id)
    queueDownloadUpdate(item.id)
  }
}

export function recordMaterialScreening(id: string, detail: MaterialScreeningDetail): void {
  const row = materialDownloads.get(id)
  if (!row) return
  const item = safeProgressText(detail.item)
  const screening = row.screening ?? []
  if (screening.some((entry) => entry.kind === detail.kind && entry.item === item)) return
  const overlap = detail.overlap
  updateMaterialDownload(id, { screening: [...screening, {
    kind: detail.kind, item, reason: safeProgressText(detail.reason),
    overlap: typeof overlap === 'number' && Number.isFinite(overlap) && overlap >= 0 && overlap <= 1 ? overlap : undefined,
    matched: detail.matched ? safeProgressText(detail.matched) : undefined
  }] })
}

export function failActiveMaterialDownload(id: string, reason: string): void {
  const row = materialDownloads.get(id)
  if (row && !finishedDownloadStatuses.has(row.status)) {
    updateMaterialDownload(id, { status: 'failed', reason, filePercent: undefined })
  }
}

export function reportMaterialDownloadFile(
  id: string, event: { type?: unknown; status?: unknown; percent?: unknown; message?: unknown; data?: unknown },
  fileIndex: number, fileTotal: number, item: string
): void {
  if (event.type !== 'task') return
  const message = typeof event.message === 'string' ? event.message : ''
  const file = { fileIndex, fileTotal, filePercent: undefined }
  switch (event.status) {
    case 'running': {
      const percent = typeof event.percent === 'number' && Number.isFinite(event.percent) ? event.percent : 0
      updateMaterialDownload(id, { ...file, status: percent >= 100 ? 'verifying' : 'downloading',
        filePercent: percent > 0 && percent < 100 ? percent : undefined, reason: '' })
      break
    }
    case 'retrying':
      updateMaterialDownload(id, { ...file, status: 'retrying', reason: message })
      break
    case 'success':
      updateMaterialDownload(id, { ...file, status: 'verifying', reason: '' })
      break
    case 'failed':
    case 'skipped':
      if (event.status === 'skipped' && typeof event.data === 'object' && event.data !== null) {
        const data = event.data as Record<string, unknown>
        if (data['kind'] === 'duplicate') {
          recordMaterialScreening(id, {
            kind: 'duplicate', item, reason: '与已保存素材画面高度相似',
            overlap: typeof data['overlap'] === 'number' ? data['overlap'] : undefined,
            matched: typeof data['matched'] === 'string' ? data['matched'] : undefined
          })
        }
      }
      updateMaterialDownload(id, { ...file, status: 'preparing', reason: message })
      break
  }
}

/**
 * 素材库辅助 IPC（AssetLibraryView 用）：
 *  - assets:getThumb   缩略图文件 → base64 dataURL（渲染进程避开 file:// 跨源限制）
 *  - assets:openFolder 打开素材所在文件夹并选中该文件（shell.showItemInFolder）
 */
export function registerAssetsIpc(): void {
  ipcMain.handle('assets:downloadSnapshot', (): MaterialDownloadSnapshot => ({
    revision: downloadRevision,
    rows: [...materialDownloads.values()]
  }))

  ipcMain.handle('assets:getThumb', (_event, filePath: string) => {
    try {
      const buf = readFileSync(filePath)
      return `data:image/jpeg;base64,${buf.toString('base64')}`
    } catch {
      return null
    }
  })

  ipcMain.handle('assets:openFolder', (_event, filePath: string) => {
    try {
      shell.showItemInFolder(filePath)
      return { ok: true }
    } catch (error) {
      return { ok: false, error: String(error) }
    }
  })
}
