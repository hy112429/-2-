<script lang="ts">
import { reactive as sessionReactive, ref as sessionRef } from 'vue'

// 账号管理切页会重新挂载，检测结果在当前客户端窗口期间保留。
const webLoginResults = sessionReactive<Partial<Record<string, WebLoginCheckResult>>>({})
const webLoginCheckingKey = sessionRef('')
let discardPendingWebLogin = false
</script>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import SelectionSettingsView from './SelectionSettingsView.vue'
import { notifyGlobal } from '../utils/notifications'
import { useAppRefresh } from '../utils/app_refresh'

/**
 * 账号管理（Step 11 · 多账号矩阵）
 * ─────────────────────────────────────────────────────────────
 * 数据链路：
 *  - CRUD/统计/分组/千川 → engine:run 拉起 engine/account_manager.py
 *  - 账号级浏览器/登录态 → window.api.account.*（一账号一分区 + 指纹 + 加密备份）
 *  - 千川登录态 → 按百应账号绑定的主体 ID 使用独立托管 Chrome profile
 */

// ---------------------------------------------------------------- 类型

interface AccountRow {
  id: number
  name: string
  platform: string
  douyin_id: string | null
  qianchuan_id: string | null
  qianchuan_principal_id: number | null
  qianchuan_principal_name: string | null
  qianchuan_binding_state: string
  category: string | null
  selection_category: string
  success_count: number | null
  phone: string | null
  status: string
  nickname: string | null
  follower_count: number | null
  aweme_count: number | null
  remark: string | null
  created_at: string
  groups: string[]
  qc_bind_count: number
  material_count: number
  pending_publish: number
  today_douyin_published: number | null
  today_qianchuan_published: number | null
  publish_rate: number | null
  karl_rate: number | null
  ad_count: number | null
}

interface GroupRow {
  id: number
  name: string
  remark: string | null
  member_count: number
}

interface QcRow {
  id: number
  qc_name: string | null
  qc_id: string | null
  subject: string | null
  login_state: string
  last_check: string | null
  remark: string | null
  bind_count: number
  bound_account_ids: number[]
}

interface PrincipalRow {
  id: number
  name: string
  subject: string | null
  remark: string | null
  bind_count: number
  bound_account_ids: number[]
}

interface StatsRow {
  account_count: number
  grouped_count: number
  material_count: number
  pending_publish: number
  qianchuan_count: number
}

interface AccountBrowserPageStatus {
  state: 'checking' | 'unavailable' | 'checked'
  baiyingOpen: boolean
  creatorCenterOpen: boolean
}

const DB_PATH = 'D:\\software\\投广客户端\\data\\ad_client.db'
const TABS = ['账号列表', '账号分组', '主体千川账号', '广告主档案'] as const

const props = defineProps<{ initialTab?: string }>()

function normalizeTab(tab?: string): (typeof TABS)[number] {
  if (tab === '千川账户') return '主体千川账号'
  return TABS.includes(tab as (typeof TABS)[number]) ? tab as (typeof TABS)[number] : '账号列表'
}

// ---------------------------------------------------------------- 状态

const activeTab = ref<(typeof TABS)[number]>(normalizeTab(props.initialTab))
watch(() => props.initialTab, (tab) => { if (tab) activeTab.value = normalizeTab(tab) }, { immediate: true })
const stats = ref<StatsRow | null>(null)
const accounts = ref<AccountRow[]>([])
const groups = ref<GroupRow[]>([])
const qcs = ref<QcRow[]>([])
const principals = ref<PrincipalRow[]>([])
const selected = ref<Set<number>>(new Set())
const accountPage = ref(1)
const accountPageSize = ref(10)
const accountGroupId = ref(0)
const accountStatsDate = ref('')
const expandedAccountId = ref<number | null>(null)
const linkAccount = ref<Pick<AccountRow, 'id' | 'name'> | null>(null)
const accountUrl = ref('')
const openingAccountUrl = ref(false)
const accountUrlError = ref('')
const compactLayout = ref(window.innerWidth <= 2400)
function updateCompactLayout(): void { compactLayout.value = window.innerWidth <= 2400 }
const busy = ref(false)
const statusSavingAccountId = ref<number | null>(null)
const notice = ref('')
const errorMsg = ref('')

watch(notice, (message) => {
  if (message) notifyGlobal(message)
})
watch(errorMsg, (message) => {
  if (message) notifyGlobal(message, 'error')
})

// 新建/编辑账号表单
const accountForm = reactive({
  id: 0,
  name: '',
  douyin_id: '',
  qianchuan_id: '',
  qianchuan_principal_id: '0',
  category: '',
  phone: '',
  remark: '',
  status: 'active'
})
const showAccountForm = ref(false)
const qianchuanBindingForm = reactive({ accountId: 0, accountName: '', advertiserId: '', principalId: '0' })
const showQianchuanBindingForm = ref(false)

// 分组表单
const groupForm = reactive({ id: 0, name: '', remark: '' })
const showGroupForm = ref(false)

// 千川表单 + 绑定弹层
const qcForm = reactive({ id: 0, qc_name: '', qc_id: '', subject: '', remark: '' })
const showQcForm = ref(false)
const principalForm = reactive({ id: 0, name: '', subject: '', remark: '' })
const showPrincipalForm = ref(false)
const bindTarget = ref<QcRow | null>(null)
const bindSelected = ref<Set<number>>(new Set())
const showBindPanel = ref(false)

// 批量移动分组
const moveGroupId = ref<number | null>(null)
const selectionSettingsAccountId = ref<number | null>(null)

const filteredAccounts = computed(() => {
  if (accountGroupId.value === 0) return accounts.value
  const group = groups.value.find((item) => item.id === accountGroupId.value)
  return group ? accounts.value.filter((account) => account.groups.includes(group.name)) : []
})
const selectedIds = computed(() => filteredAccounts.value
  .filter((account) => selected.value.has(account.id))
  .map((account) => account.id))
const filteredAccountsSelected = computed(() =>
  filteredAccounts.value.length > 0 && selectedIds.value.length === filteredAccounts.value.length
)
const accountPageCount = computed(() => Math.max(1, Math.ceil(filteredAccounts.value.length / accountPageSize.value)))
const visibleAccounts = computed(() => {
  const start = (accountPage.value - 1) * accountPageSize.value
  return filteredAccounts.value.slice(start, start + accountPageSize.value)
})
const accountRangeStart = computed(() => filteredAccounts.value.length ? (accountPage.value - 1) * accountPageSize.value + 1 : 0)
const accountRangeEnd = computed(() => Math.min(accountPage.value * accountPageSize.value, filteredAccounts.value.length))
const accountListViewport = ref<HTMLDivElement | null>(null)
const visibleAccountsSelected = computed(() =>
  visibleAccounts.value.length > 0 && visibleAccounts.value.every((account) => selected.value.has(account.id))
)
const accountsWithUnlinkedQianchuanId = computed(() => accounts.value.filter((account) =>
  Boolean(account.qianchuan_id?.trim()) && (() => {
    const bound = qcs.value.filter((qc) => qc.bound_account_ids?.includes(account.id))
    return bound.length !== 1 || bound[0]?.qc_id?.trim() !== account.qianchuan_id?.trim()
  })()
))

watch(accountPageCount, () => {
  accountPage.value = Math.min(accountPage.value, accountPageCount.value)
})
watch(accountGroupId, () => {
  accountPage.value = 1
  selected.value.clear()
  expandedAccountId.value = null
  if (accountListViewport.value) accountListViewport.value.scrollTop = 0
}, { flush: 'sync' })
watch(accountPage, () => {
  if (accountListViewport.value) accountListViewport.value.scrollTop = 0
})

// 浏览器视图宿主 + 账号级登录态
const browserHost = ref<HTMLDivElement | null>(null)
const scrollEl = ref<HTMLDivElement | null>(null)
const viewState = ref<AccountViewState>({ open: false })
const loginMap = reactive<Record<number, AccountLoginState>>({})
const qcLoginMap = reactive<Record<number, AccountLoginState>>({})
const browserPageStatus = reactive<Record<number, AccountBrowserPageStatus>>({})
const browserProfilePathCache = new Map<number, string | undefined>()
const webLoginDetails = ref<{ platform: WebLoginPlatform; id: number; name: string } | null>(null)
const webLoginDetailsResult = computed(() => {
  const details = webLoginDetails.value
  return details ? webLoginResults[webLoginKey(details.platform, details.id)] : undefined
})
const webLoginLabels: Record<WebLoginCheckResult['state'] | 'unchecked' | 'checking', string> = {
  unchecked: '未检测',
  checking: '检测中',
  logged_in: '已登录',
  login_required: '需登录',
  verification_required: '需验证',
  unknown: '无法确认'
}
let unsubscribers: Array<() => void> = []
let browserPageScanTimer: number | undefined
let browserPageScanInFlight = false

// ---------------------------------------------------------------- 引擎调用

function runCli(args: string[], script = 'account_manager.py'): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    let settled = false
    let taskId: string | null = null
    let off: () => void = () => undefined
    const settle = (fn: () => void): void => {
      if (settled) return
      settled = true
      off()
      fn()
    }
    off = window.api.engine.onEvent((e) => {
      if (taskId && e.taskId !== taskId) return
      if (e.type === 'result') {
        settle(() => resolve((e.data ?? {}) as Record<string, unknown>))
      } else if (e.type === 'error') {
        settle(() => reject(new Error(e.message ?? '引擎返回错误')))
      }
    })
    window.setTimeout(() => settle(() => reject(new Error('命令超时（30 秒）'))), 30_000)
    void window.api.engine
      .run({ script, args })
      .then((reply) => {
        if (!reply.taskId) settle(() => reject(new Error(reply.error ?? '命令启动失败')))
        else taskId = reply.taskId
      })
  })
}

async function withBusy<T>(fn: () => Promise<T>): Promise<T | undefined> {
  busy.value = true
  errorMsg.value = ''
  try {
    return await fn()
  } catch (error) {
    errorMsg.value = String(error instanceof Error ? error.message : error)
    return undefined
  } finally {
    busy.value = false
  }
}

// ---------------------------------------------------------------- 数据加载

async function loadStats(): Promise<void> {
  const data = await runCli(['--db', DB_PATH, 'stats'])
  stats.value = data as unknown as StatsRow
}

async function loadAccounts(): Promise<void> {
  const data = await runCli(['--db', DB_PATH, 'account-list'])
  accounts.value = (data.accounts ?? []) as AccountRow[]
  accountStatsDate.value = typeof data.stats_date === 'string' ? data.stats_date : ''
  const currentIds = new Set(filteredAccounts.value.map((account) => account.id))
  selected.value.forEach((id) => { if (!currentIds.has(id)) selected.value.delete(id) })
  if (expandedAccountId.value !== null && !currentIds.has(expandedAccountId.value)) expandedAccountId.value = null
  accountPage.value = Math.min(accountPage.value, accountPageCount.value)
}

function toggleVisibleAccountSelection(): void {
  if (visibleAccountsSelected.value) visibleAccounts.value.forEach((account) => selected.value.delete(account.id))
  else visibleAccounts.value.forEach((account) => selected.value.add(account.id))
}

function metricLabel(value: number | null): string {
  return value === null || value === undefined ? '—' : String(value)
}

async function loadGroups(): Promise<void> {
  const data = await runCli(['--db', DB_PATH, 'group-list'])
  groups.value = (data.groups ?? []) as GroupRow[]
  if (accountGroupId.value !== 0 && !groups.value.some((group) => group.id === accountGroupId.value)) {
    accountGroupId.value = 0
  }
}

async function loadQcs(): Promise<void> {
  const data = await runCli(['--db', DB_PATH, 'qianchuan-list'])
  qcs.value = (data.qianchuan_accounts ?? []) as QcRow[]
}

async function loadPrincipals(): Promise<void> {
  const data = await runCli(['--db', DB_PATH, 'qianchuan-principal-list'])
  principals.value = (data.principals ?? []) as PrincipalRow[]
}

async function loadAll(): Promise<void> {
  browserProfilePathCache.clear()
  await withBusy(async () => {
    await Promise.all([loadStats(), loadAccounts(), loadGroups(), loadQcs(), loadPrincipals()])
  })
  void refreshOpenBrowserPages()
}

async function getAccountBrowserProfilePath(accountId: number): Promise<string | undefined> {
  const result = await runCli(['--db', DB_PATH, 'get', '--account-id', String(accountId)], 'selection_settings.py')
  const settings = result.settings as { account?: Record<string, unknown> } | undefined
  const profilePath = settings?.account?.browserProfilePath
  const resolved = typeof profilePath === 'string' && profilePath.trim() ? profilePath : undefined
  browserProfilePathCache.set(accountId, resolved)
  return resolved
}

function webLoginKey(platform: WebLoginPlatform, id: number): string {
  return platform + ':' + id
}

function webLoginState(platform: WebLoginPlatform, id: number): keyof typeof webLoginLabels {
  const key = webLoginKey(platform, id)
  return webLoginCheckingKey.value === key ? 'checking' : webLoginResults[key]?.state ?? 'unchecked'
}

function webLoginTime(platform: WebLoginPlatform, id: number, full = false): string {
  const date = webLoginResults[webLoginKey(platform, id)]?.checkedAt
  if (!date) return ''
  const value = new Date(date)
  return full ? value.toLocaleString('zh-CN') :
    value.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
}

function showWebLoginDetails(platform: WebLoginPlatform, id: number, name: string): void {
  webLoginDetails.value = { platform, id, name }
}

function showBoundPrincipalLoginDetails(row: AccountRow): void {
  if (row.qianchuan_principal_id !== null) {
    showWebLoginDetails('qianchuan', row.qianchuan_principal_id, row.qianchuan_principal_name || '千川主体')
  }
}

function clearWebLoginResult(platform: WebLoginPlatform, id: number): void {
  const key = webLoginKey(platform, id)
  delete webLoginResults[key]
  if (webLoginCheckingKey.value === key) discardPendingWebLogin = true
}

async function checkWebLogin(platform: WebLoginPlatform, id: number): Promise<void> {
  if (busy.value || webLoginCheckingKey.value) return
  const key = webLoginKey(platform, id)
  webLoginCheckingKey.value = key
  discardPendingWebLogin = false
  try {
    const result = await window.api.account.checkWebLogin(platform, id)
    if (!discardPendingWebLogin) webLoginResults[key] = result
  } catch {
    if (!discardPendingWebLogin) {
      webLoginResults[key] = {
        state: 'unknown', message: '客户端未收到检测结果，请稍后重试。', checkedAt: new Date().toISOString()
      }
    }
  } finally {
    webLoginCheckingKey.value = ''
  }
}

function checkWebLoginFromDetails(): void {
  const details = webLoginDetails.value
  if (details) void checkWebLogin(details.platform, details.id)
}

/** 只检查托管 Chrome 是否已有目标页面；不可读取时显示中性状态，不报登录错误。 */
async function refreshOpenBrowserPages(): Promise<void> {
  if (activeTab.value !== '账号列表' || browserPageScanInFlight || webLoginCheckingKey.value) return
  const targets = [...visibleAccounts.value]
  if (targets.length === 0) return
  browserPageScanInFlight = true
  try {
    await Promise.all(targets.map(async (row) => {
      browserPageStatus[row.id] = { state: 'checking', baiyingOpen: false, creatorCenterOpen: false }
      try {
        let profilePath: string | undefined
        if (browserProfilePathCache.has(row.id)) {
          profilePath = browserProfilePathCache.get(row.id)
        } else {
          profilePath = await getAccountBrowserProfilePath(row.id)
          browserProfilePathCache.set(row.id, profilePath)
        }
        const result = await window.api.browser.inspectAccountPages({ accountId: row.id, profilePath })
        browserPageStatus[row.id] = result.ok && result.inspectable
          ? {
              state: 'checked',
              baiyingOpen: result.baiyingOpen,
              creatorCenterOpen: result.creatorCenterOpen
            }
          : { state: 'unavailable', baiyingOpen: false, creatorCenterOpen: false }
      } catch {
        browserPageStatus[row.id] = { state: 'unavailable', baiyingOpen: false, creatorCenterOpen: false }
      }
    }))
  } finally {
    browserPageScanInFlight = false
  }
}

watch(
  () => `${activeTab.value}:${accountPage.value}:${visibleAccounts.value.map((row) => row.id).join(',')}`,
  () => { void refreshOpenBrowserPages() }
)

// ---------------------------------------------------------------- 账号增删改查

function openAddAccount(): void {
  Object.assign(accountForm, {
    id: 0, name: '', douyin_id: '', qianchuan_id: '', qianchuan_principal_id: '0', category: '', phone: '', remark: '', status: 'active'
  })
  showAccountForm.value = true
}

function openEditAccount(row: AccountRow): void {
  Object.assign(accountForm, {
    id: row.id,
    name: row.name,
    douyin_id: row.douyin_id ?? '',
    qianchuan_id: row.qianchuan_id ?? '',
    qianchuan_principal_id: String(row.qianchuan_principal_id ?? 0),
    category: row.category ?? '',
    phone: row.phone ?? '',
    remark: row.remark ?? '',
    status: row.status
  })
  showAccountForm.value = true
}

function openQianchuanBinding(row: AccountRow): void {
  Object.assign(qianchuanBindingForm, {
    accountId: row.id,
    accountName: row.name,
    advertiserId: row.qianchuan_id ?? '',
    principalId: String(row.qianchuan_principal_id ?? 0)
  })
  errorMsg.value = ''
  showQianchuanBindingForm.value = true
}

function addPrincipalForBinding(): void {
  showQianchuanBindingForm.value = false
  activeTab.value = '主体千川账号'
  openPrincipalForm()
}

async function saveQianchuanBinding(): Promise<void> {
  const advertiserId = qianchuanBindingForm.advertiserId.trim()
  if (advertiserId && !/^\d{8,20}$/.test(advertiserId)) {
    errorMsg.value = '千川广告主 ID 必须是 8–20 位数字。'
    return
  }
  await withBusy(async () => {
    const result = await runCli([
      '--db', DB_PATH, 'account-update', '--id', String(qianchuanBindingForm.accountId),
      '--qianchuan-id', advertiserId,
      '--qianchuan-principal-id', qianchuanBindingForm.principalId || '0'
    ])
    if (result.ok !== true) throw new Error(String(result.error ?? '保存千川绑定失败'))
    showQianchuanBindingForm.value = false
    await Promise.all([loadAccounts(), loadPrincipals(), loadStats()])
    setNotice(`已更新百应账号「${qianchuanBindingForm.accountName}」的千川广告主与主体绑定。`)
  })
}

async function saveAccount(): Promise<void> {
  await withBusy(async () => {
    if (accountForm.id === 0) {
      const result = await runCli([
        '--db', DB_PATH, 'account-add',
        '--name', accountForm.name,
        '--douyin-id', accountForm.douyin_id,
        '--qianchuan-id', accountForm.qianchuan_id,
        '--qianchuan-principal-id', accountForm.qianchuan_principal_id,
        '--category', accountForm.category,
        '--phone', accountForm.phone,
        '--remark', accountForm.remark,
        '--status', accountForm.status
      ])
      const account = result.account as { id?: number; name?: string } | undefined
      const accountId = Number(account?.id)
      if (!Number.isInteger(accountId) || accountId <= 0) {
        throw new Error('账号已提交，但引擎未返回账号编号；请刷新账号列表后再打开登录页。')
      }
      showAccountForm.value = false
      await Promise.all([loadAccounts(), loadStats()])
      const openFailures: string[] = []
      let profilePath: string | undefined
      try {
        profilePath = await getAccountBrowserProfilePath(accountId)
      } catch (error) {
        const reason = error instanceof Error ? error.message : String(error)
        openFailures.push(`账号 profile：${reason}`)
      }
      try {
        const opened = await window.api.account.openJingxuan(accountId, profilePath)
        if (!opened.ok) throw new Error(opened.error ?? '外部登录页未能打开')
      } catch (error) {
        const reason = error instanceof Error ? error.message : String(error)
        openFailures.push(`百应：${reason}`)
      }
      try {
        const opened = await window.api.browser.openDouyinCreator({ accountId, profilePath })
        if (opened['ok'] !== true) throw new Error(String(opened['error'] ?? '创作者中心页面未能打开'))
      } catch (error) {
        const reason = error instanceof Error ? error.message : String(error)
        openFailures.push(`创作者中心：${reason}`)
      }
      const accountName = account?.name ?? accountForm.name
      if (openFailures.length > 0) {
        errorMsg.value = `账号「${accountName}」已保存。以下登录入口未能打开：${openFailures.join('；')}。账号记录已保留，可在账号列表分别点击“打开百应”或“打开创作者中心”重试。`
      } else {
        setNotice(`账号「${accountName}」已保存，已在该账号专属 Chrome profile 打开百应和创作者中心。请分别在两个页面扫码/登录；登录态会保留在此账号的浏览器资料中。客户端只打开页面，不会自动判定两处登录是否完成。`)
      }
    } else {
      const args = ['--db', DB_PATH, 'account-update', '--id', String(accountForm.id)]
      if (accountForm.name) args.push('--name', accountForm.name)
      if (accountForm.douyin_id) args.push('--douyin-id', accountForm.douyin_id)
      args.push('--qianchuan-id', accountForm.qianchuan_id)
      args.push('--qianchuan-principal-id', accountForm.qianchuan_principal_id || '0')
      if (accountForm.category) args.push('--category', accountForm.category)
      if (accountForm.phone) args.push('--phone', accountForm.phone)
      if (accountForm.remark) args.push('--remark', accountForm.remark)
      if (accountForm.status) args.push('--status', accountForm.status)
      await runCli(args)
      showAccountForm.value = false
      await Promise.all([loadAccounts(), loadStats()])
    }
  })
}

async function deleteAccount(row: AccountRow): Promise<void> {
  if (!window.confirm(`确定删除账号「${row.name}」？其商品/视频/分组关联将一并删除。`)) return
  await withBusy(async () => {
    const result = await runCli(['--db', DB_PATH, 'account-delete', '--id', String(row.id)])
    if (result.ok === true) clearWebLoginResult('baiying', row.id)
    await Promise.all([loadAccounts(), loadStats()])
  })
}

async function toggleStatus(row: AccountRow): Promise<void> {
  if (busy.value) return
  const next = row.status === 'active' ? 'disabled' : 'active'
  statusSavingAccountId.value = row.id
  try {
    await withBusy(async () => {
      const result = await runCli(['--db', DB_PATH, 'account-set-status', '--id', String(row.id), '--status', next])
      const saved = result.account as Pick<AccountRow, 'id' | 'status'> | undefined
      if (result.ok !== true || saved?.id !== row.id || saved.status !== next) {
        throw new Error(String(result.error ?? '未收到账号状态保存结果，请刷新列表核对。'))
      }
      const current = accounts.value.find((account) => account.id === row.id)
      if (current) current.status = next
    })
  } finally {
    statusSavingAccountId.value = null
  }
}

// ---------------------------------------------------------------- 批量控制（FR-G6-01）

function toggleSelect(id: number): void {
  if (selected.value.has(id)) selected.value.delete(id)
  else selected.value.add(id)
}

function toggleSelectAll(): void {
  if (filteredAccountsSelected.value) selected.value.clear()
  else filteredAccounts.value.forEach((account) => selected.value.add(account.id))
}

/** 批量启用/停用 */
async function batchSetStatus(status: 'active' | 'disabled'): Promise<void> {
  if (selectedIds.value.length === 0) return setNotice('请先勾选账号')
  await withBusy(async () => {
    for (const id of selectedIds.value) {
      await runCli(['--db', DB_PATH, 'account-set-status', '--id', String(id), '--status', status])
    }
    setNotice(`已批量${status === 'active' ? '启用' : '停用'} ${selectedIds.value.length} 个账号`)
    await loadAccounts()
  })
}

/** 批量移动分组 */
async function batchMoveGroup(): Promise<void> {
  if (selectedIds.value.length === 0) return setNotice('请先勾选账号')
  if (moveGroupId.value == null) return setNotice('请先选择目标分组')
  await withBusy(async () => {
    for (const id of selectedIds.value) {
      await runCli([
        '--db', DB_PATH, 'group-assign',
        '--account-id', String(id), '--group-id', String(moveGroupId.value)
      ])
    }
    setNotice(`已把 ${selectedIds.value.length} 个账号移入分组`)
    await Promise.all([loadAccounts(), loadGroups()])
  })
}

/** 批量删除 */
async function batchDelete(): Promise<void> {
  if (selectedIds.value.length === 0) return setNotice('请先勾选账号')
  if (!window.confirm(`确定删除选中的 ${selectedIds.value.length} 个账号？`)) return
  await withBusy(async () => {
    for (const id of selectedIds.value) {
      await runCli(['--db', DB_PATH, 'account-delete', '--id', String(id)])
    }
    selected.value.clear()
    setNotice(`已删除 ${selectedIds.value.length} 个账号`)
    await Promise.all([loadAccounts(), loadStats(), loadGroups()])
  })
}

/** 重置设置：清空勾选与筛选 */
function resetSettings(): void {
  selected.value.clear()
  moveGroupId.value = null
  accountGroupId.value = 0
  setNotice('已重置勾选与批量设置')
}

/** 确认执行：对接批量执行引擎，当前占位提示 */
function confirmExecute(): void {
  setNotice('「确认执行」待接入批量执行引擎（后续模块）')
}

function setNotice(text: string): void {
  notice.value = text
  window.setTimeout(() => (notice.value = ''), 4000)
}

// ---------------------------------------------------------------- 分组管理

async function saveGroup(): Promise<void> {
  await withBusy(async () => {
    if (groupForm.id === 0) {
      await runCli(['--db', DB_PATH, 'group-add', '--name', groupForm.name, '--remark', groupForm.remark])
    } else {
      await runCli(['--db', DB_PATH, 'group-rename', '--id', String(groupForm.id), '--name', groupForm.name])
    }
    showGroupForm.value = false
    await Promise.all([loadGroups(), loadAccounts()])
  })
}

async function deleteGroup(row: GroupRow): Promise<void> {
  if (!window.confirm(`确定删除分组「${row.name}」？`)) return
  await withBusy(async () => {
    await runCli(['--db', DB_PATH, 'group-delete', '--id', String(row.id)])
    await loadGroups()
  })
}

async function autoGroup(): Promise<void> {
  await withBusy(async () => {
    const data = await runCli(['--db', DB_PATH, 'group-auto'])
    const r = data as { groups_created?: string[]; accounts_assigned?: number }
    setNotice(`自动分组完成：新建分组 ${r.groups_created?.length ?? 0} 个，归组账号 ${r.accounts_assigned ?? 0} 个`)
    await Promise.all([loadGroups(), loadAccounts(), loadStats()])
  })
}

/** 把单个账号移入/移出分组（分组行内快捷操作） */
async function assignToGroup(accountId: number, groupId: number | null): Promise<void> {
  if (groupId == null) return
  await withBusy(async () => {
    await runCli(['--db', DB_PATH, 'group-assign', '--account-id', String(accountId), '--group-id', String(groupId)])
    await Promise.all([loadAccounts(), loadGroups()])
  })
}

// ---------------------------------------------------------------- 千川账户

async function saveQc(): Promise<void> {
  const advertiserId = qcForm.qc_id.trim()
  if (advertiserId && !/^\d{8,20}$/.test(advertiserId)) {
    errorMsg.value = '千川广告主 ID 需为 8–20 位数字。'
    return
  }
  await withBusy(async () => {
    if (qcForm.id === 0) {
      await runCli([
        '--db', DB_PATH, 'qianchuan-add',
        '--name', qcForm.qc_name, '--qc-id', advertiserId,
        '--subject', qcForm.subject, '--remark', qcForm.remark
      ])
    } else {
      const args = ['--db', DB_PATH, 'qianchuan-update', '--id', String(qcForm.id)]
      if (qcForm.qc_name) args.push('--name', qcForm.qc_name)
      if (advertiserId) args.push('--qc-id', advertiserId)
      if (qcForm.subject) args.push('--subject', qcForm.subject)
      if (qcForm.remark) args.push('--remark', qcForm.remark)
      await runCli(args)
    }
    showQcForm.value = false
    await loadQcs()
  })
}

async function deleteQc(row: QcRow): Promise<void> {
  if (!window.confirm(`确定删除千川账户「${row.qc_name ?? row.qc_id}」？`)) return
  await withBusy(async () => {
    await runCli(['--db', DB_PATH, 'qianchuan-delete', '--id', String(row.id)])
    await loadQcs()
  })
}

function openPrincipalForm(row?: PrincipalRow): void {
  Object.assign(principalForm, row
    ? { id: row.id, name: row.name, subject: row.subject ?? '', remark: row.remark ?? '' }
    : { id: 0, name: '', subject: '', remark: '' })
  showPrincipalForm.value = true
}

async function savePrincipal(): Promise<void> {
  const name = principalForm.name.trim()
  if (!name) { errorMsg.value = '主体千川账号名称不能为空。'; return }
  await withBusy(async () => {
    if (principalForm.id === 0) {
      await runCli(['--db', DB_PATH, 'qianchuan-principal-add', '--name', name,
        '--subject', principalForm.subject, '--remark', principalForm.remark])
    } else {
      await runCli(['--db', DB_PATH, 'qianchuan-principal-update', '--id', String(principalForm.id),
        '--name', name, '--subject', principalForm.subject, '--remark', principalForm.remark])
    }
    showPrincipalForm.value = false
    await Promise.all([loadPrincipals(), loadAccounts(), loadStats()])
  })
}

async function deletePrincipal(row: PrincipalRow): Promise<void> {
  if (!window.confirm(`确定删除主体千川账号「${row.name}」？已绑定账号或历史任务引用时系统会阻止删除。`)) return
  await withBusy(async () => {
    const result = await runCli(['--db', DB_PATH, 'qianchuan-principal-delete', '--id', String(row.id)])
    if (result.ok !== true) throw new Error(String(result.error ?? '删除主体失败'))
    clearWebLoginResult('qianchuan', row.id)
    await Promise.all([loadPrincipals(), loadStats()])
  })
}

function principalAccounts(row: PrincipalRow): AccountRow[] {
  return accounts.value.filter((account) => account.qianchuan_principal_id === row.id)
}

function openBindPanel(row: QcRow): void {
  bindTarget.value = row
  bindSelected.value = new Set(row.bound_account_ids ?? [])
  showBindPanel.value = true
}

async function saveBind(): Promise<void> {
  if (!bindTarget.value) return
  const target = bindTarget.value
  await withBusy(async () => {
    // 先解绑该千川已绑定的账号，再按勾选重新绑定（一个千川可关联多个抖音号）
    for (const id of target.bound_account_ids) {
      await runCli([
        '--db', DB_PATH, 'qianchuan-bind',
        '--qianchuan-id', String(target.id), '--account-id', String(id), '--unbind'
      ])
    }
    for (const id of bindSelected.value) {
      await runCli([
        '--db', DB_PATH, 'qianchuan-bind',
        '--qianchuan-id', String(target.id), '--account-id', String(id)
      ])
    }
    showBindPanel.value = false
    setNotice(`已保存千川「${target.qc_name ?? target.qc_id}」的账号绑定`)
    await Promise.all([loadQcs(), loadAccounts()])
  })
}

async function linkSavedQianchuanIds(): Promise<void> {
  const pending = accountsWithUnlinkedQianchuanId.value.map((account) => ({
    accountId: account.id,
    accountName: account.name,
    qcId: account.qianchuan_id!.trim()
  }))
  if (!pending.length) return
  const summary = pending.map((item) => `${item.accountName} → ${item.qcId}`).join('\n')
  if (!window.confirm(`将核对账号里已填写的千川 ID：补全唯一绑定且 ID 为空的档案，或建立/复用档案并绑定账号。已有不同 ID 的档案不会自动覆盖。\n\n${summary}\n\n请先核对每个 ID。此操作只更新本机账户档案，不会登录或上传素材。`)) return
  await withBusy(async () => {
    await loadQcs()
    await loadAccounts()
    const existingById = new Map<string, QcRow[]>()
    for (const qc of qcs.value) {
      const id = qc.qc_id?.trim()
      if (id) existingById.set(id, [...(existingById.get(id) ?? []), qc])
    }
    for (const item of pending) {
      if ((existingById.get(item.qcId)?.length ?? 0) > 1) {
        throw new Error(`千川 ID ${item.qcId} 已有多个档案，请先在“千川账户”中核对，未自动绑定。`)
      }
    }
    let linked = 0
    let updatedProfiles = 0
    try {
      for (const item of pending) {
        if (!/^\d{8,20}$/.test(item.qcId)) {
          throw new Error(`账号「${item.accountName}」填写的千川广告主 ID 无效；请填写 8–20 位数字。`)
        }
        const boundProfiles = qcs.value.filter((qc) => qc.bound_account_ids?.includes(item.accountId))
        if (boundProfiles.length > 1) {
          throw new Error(`账号「${item.accountName}」绑定了多个千川档案，请先核对绑定关系，未自动同步。`)
        }
        if (boundProfiles.length === 1) {
          const boundProfile = boundProfiles[0]
          const savedId = boundProfile.qc_id?.trim() ?? ''
          if (savedId === item.qcId) continue
          if (savedId) {
            throw new Error(`账号「${item.accountName}」填写的 ID 与已绑定千川档案不一致；请在“千川账户 → 编辑”中核对后再同步。`)
          }
          await runCli([
            '--db', DB_PATH, 'qianchuan-update', '--id', String(boundProfile.id), '--qc-id', item.qcId
          ])
          boundProfile.qc_id = item.qcId
          const sameId = existingById.get(item.qcId) ?? []
          if (!sameId.some((qc) => qc.id === boundProfile.id)) sameId.push(boundProfile)
          existingById.set(item.qcId, sameId)
          updatedProfiles++
          continue
        }
        let qc = existingById.get(item.qcId)?.[0]
        if (!qc) {
          const created = await runCli([
            '--db', DB_PATH, 'qianchuan-add', '--name', item.accountName,
            '--qc-id', item.qcId
          ])
          if (created.ok !== true || !created.qianchuan) {
            throw new Error(`无法为「${item.accountName}」建立千川档案：${String(created.error ?? '未返回档案')}`)
          }
          qc = { ...(created.qianchuan as QcRow), bound_account_ids: [], bind_count: 0 }
          existingById.set(item.qcId, [qc])
        }
        const bound = await runCli([
          '--db', DB_PATH, 'qianchuan-bind',
          '--qianchuan-id', String(qc.id), '--account-id', String(item.accountId)
        ])
        if (bound.ok !== true) {
          throw new Error(`无法绑定「${item.accountName}」：${String(bound.error ?? '绑定失败')}`)
        }
        qc.bound_account_ids.push(item.accountId)
        linked++
      }
    } finally {
      await Promise.all([loadQcs(), loadAccounts(), loadStats()])
    }
    setNotice(`已同步 ${updatedProfiles} 个已绑定档案 ID，并新关联 ${linked} 个抖音账号；请刷新千川计划页查看状态。`)
  })
}

function copyText(text: string): void {
  void navigator.clipboard.writeText(text).then(
    () => setNotice(`已复制：${text}`),
    () => setNotice('复制失败（剪贴板不可用）')
  )
}

async function openAccountQcLogin(row: AccountRow): Promise<void> {
  await withBusy(async () => {
    const result = await window.api.qianchuan.openLogin(row.id)
    if (!result.ok) throw new Error(result.error ?? '打开主体千川浏览器失败')
    setNotice(`已打开「${row.qianchuan_principal_name}」的专属千川浏览器，并按广告主 ID ${row.qianchuan_id} 核对目标。`)
  })
}

async function openPrincipalLogin(row: PrincipalRow): Promise<void> {
  await withBusy(async () => {
    const result = await window.api.qianchuan.openPrincipalLogin(row.id)
    if (!result.ok) throw new Error(result.error ?? '打开主体千川登录页失败')
    setNotice(`已打开「${row.name}」的专属千川登录资料。首次使用请在窗口完成登录；登录后该资料可继续复用。`)
  })
}

async function checkQcLogin(row: QcRow): Promise<void> {
  await withBusy(async () => {
    const state = await window.api.qianchuan.checkLogin(row.id)
    qcLoginMap[row.id] = state
    setNotice(`内置缓存${state.loggedIn ? '有' : '没有'}记录；它与 Chrome 网页登录状态分开，不能用来判断千川网页是否已登录。`)
  })
}

// ---------------------------------------------------------------- 账号级操作

function syncBounds(): void {
  const el = browserHost.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  window.api.account.setBounds({
    x: Math.round(rect.left),
    y: Math.round(rect.top),
    width: Math.round(rect.width),
    height: Math.round(rect.height)
  })
}

/** 页面滚动时若浏览器视图打开，重报位置让覆盖层跟随，避免错位 */
function onScroll(): void {
  if (viewState.value.open) syncBounds()
}

async function openBrowser(row: AccountRow): Promise<void> {
  await withBusy(async () => {
    const profilePath = await getAccountBrowserProfilePath(row.id)
    const r = await window.api.account.openBrowser(row.id, profilePath)
    if (!r.ok) throw new Error(r.error ?? '打开浏览器失败')
    viewState.value = await window.api.account.getState()
    setNotice(`已在「${row.name}」专属 Chrome profile 打开抖音登录页；CDP 自动化复用此 profile，Electron 内置缓存独立。`)
  })
}

async function closeBrowser(): Promise<void> {
  await window.api.account.closeBrowser()
  viewState.value = await window.api.account.getState()
}

async function openJingxuan(row: AccountRow): Promise<void> {
  await withBusy(async () => {
    const profilePath = await getAccountBrowserProfilePath(row.id)
    const r = await window.api.account.openJingxuan(row.id, profilePath)
    if (!r.ok) throw new Error(r.error ?? '打开精选页失败')
    setNotice(`已在「${row.name}」专属 Chrome profile 打开百应精选页；自动化将通过 CDP 复用此 profile。`)
    window.setTimeout(() => { void refreshOpenBrowserPages() }, 500)
  })
}

function showAccountUrl(row: AccountRow): void {
  accountUrl.value = ''
  accountUrlError.value = ''
  linkAccount.value = { id: row.id, name: row.name }
}

function closeAccountUrl(): void {
  if (!openingAccountUrl.value) linkAccount.value = null
}

async function submitAccountUrl(): Promise<void> {
  const account = linkAccount.value
  if (!account || openingAccountUrl.value) return
  openingAccountUrl.value = true
  accountUrlError.value = ''
  try {
    const profilePath = await getAccountBrowserProfilePath(account.id)
    const result = await window.api.account.openUrl(account.id, accountUrl.value, profilePath)
    if (!result.ok) {
      accountUrlError.value = result.error ?? '打开网页失败'
      return
    }
    linkAccount.value = null
    accountUrl.value = ''
    setNotice(`已在「${account.name}」的专属 Chrome 打开新标签`)
  } catch (error) {
    accountUrlError.value = error instanceof Error ? error.message : '打开网页失败'
  } finally {
    openingAccountUrl.value = false
  }
}

async function openCreatorCenter(row: AccountRow): Promise<void> {
  await withBusy(async () => {
    const profilePath = await getAccountBrowserProfilePath(row.id)
    const result = await window.api.browser.openDouyinCreator({ accountId: row.id, profilePath })
    if (result.ok !== true) throw new Error(String(result.error ?? '打开抖音创作者中心失败'))
    setNotice(`已为「${row.name}」在账号专属 Chrome profile 打开创作者中心；需要登录或授权时，请在页面扫码并手动完成。`)
    window.setTimeout(() => { void refreshOpenBrowserPages() }, 500)
  })
}

function openSelectionSettings(row: AccountRow): void {
  browserProfilePathCache.delete(row.id)
  selectionSettingsAccountId.value = row.id
}

function onSelectionSettingsSaved(accountId: number): void {
  clearWebLoginResult('baiying', accountId)
  void loadAll()
}

async function checkAccountLogin(row: AccountRow): Promise<void> {
  const state = await window.api.account.checkLogin(row.id)
  loginMap[row.id] = state
    setNotice(state.loggedIn ? `「${row.name}」的客户端缓存已有登录凭证（cookie ${state.cookieCount} 条，已加密备份）。托管 Chrome profile 的状态由 CDP 使用。` : `「${row.name}」的客户端缓存没有登录凭证；托管 Chrome profile 登录状态不显示在此处。`)
}

async function pullInfo(row: AccountRow): Promise<void> {
  if (!row.douyin_id) return setNotice(`「${row.name}」未填抖音号，无法拉取`)
  await withBusy(async () => {
    setNotice(`正在从平台拉取「${row.name}」公开信息…`)
    const info = await window.api.account.pullInfo({ accountId: row.id, douyinId: row.douyin_id! })
    if (!info) {
      setNotice(`「${row.name}」拉取失败：客户端缓存会话未获取到用户数据（外部浏览器登录态不会同步；请确认客户端缓存已登录且抖音号正确）`)
      return
    }
    if ('error' in info) throw new Error(info.error)
    const u = info as AccountUserInfo
    await runCli([
      '--db', DB_PATH, 'info-update', '--account-id', String(row.id),
      '--nickname', u.nickname,
      '--follower-count', String(u.followerCount),
      '--aweme-count', String(u.awemeCount)
    ])
    await loadAccounts()
    setNotice(`已写入「${row.name}」：昵称 ${u.nickname}，粉丝 ${u.followerCount}，作品 ${u.awemeCount}`)
  })
}

async function openMaterialFolder(row: AccountRow): Promise<void> {
  const r = await window.api.account.openMaterialFolder(row.name)
  if (!r.ok) setNotice(r.error ?? '打开素材文件夹失败')
}

// ---------------------------------------------------------------- 生命周期

useAppRefresh(() => loadAll())
onMounted(() => {
  window.addEventListener('resize', updateCompactLayout)
  void loadAll()
  browserPageScanTimer = window.setInterval(() => { void refreshOpenBrowserPages() }, 10_000)
  const off1 = window.api.account.onStateChanged((s) => (viewState.value = s))
  const off2 = window.api.account.onLoginStateChanged((s) => {
    if (s.kind === 'acct') loginMap[s.id] = s
    else qcLoginMap[s.id] = s
  })
  const off3 = window.api.account.onNeedBounds(() => syncBounds())
  unsubscribers.push(off1, off2, off3)
  // 页面整体可滚动：滚动时若浏览器视图打开，重报 bounds 保持覆盖层跟随
  scrollEl.value?.addEventListener('scroll', onScroll)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', updateCompactLayout)
  if (browserPageScanTimer !== undefined) window.clearInterval(browserPageScanTimer)
  scrollEl.value?.removeEventListener('scroll', onScroll)
  unsubscribers.forEach((off) => off())
})

// ---------------------------------------------------------------- 展示辅助

function fmtCount(v: number | null | undefined): string {
  if (v == null) return '—'
  return String(v)
}

function selectionCategoryDisplay(value: string): { summary: string; paths: string[] } {
  const separator = value.indexOf('：')
  if (separator < 0) return { summary: value || '不限', paths: [] }
  const source = value.slice(0, separator).trim()
  const categoryText = value.slice(separator + 1).trim()
  if (!categoryText || categoryText === '不限' || categoryText === '已设置（类目目录待同步）') {
    return { summary: `${source}：${categoryText || '不限'}`, paths: [] }
  }
  const paths = categoryText.split(/[；;]/).map((item) => item.trim()).filter(Boolean)
  return paths.length
    ? { summary: `${source}：${paths.length} 个类目`, paths }
    : { summary: `${source}：${categoryText}`, paths: [] }
}

function statusText(row: AccountRow): string {
  return row.status === 'active' ? '启用' : '停用'
}

function qianchuanBindingLabel(row: AccountRow): string {
  const labels: Record<string, string> = {
    ready: '绑定完成',
    principal_required: '待绑定主体千川账号',
    advertiser_missing: '待填写广告主 ID',
    advertiser_ambiguous: '广告主档案重复，待核对',
    advertiser_unresolved: '广告主档案未唯一匹配',
    legacy_ambiguous: '旧多绑关系待人工处理'
  }
  return labels[row.qianchuan_binding_state] ?? '绑定待核对'
}

function qianchuanBindingShortLabel(row: AccountRow): string {
  const labels: Record<string, string> = {
    ready: '已绑',
    principal_required: '缺主体',
    advertiser_missing: '缺 ID',
    advertiser_ambiguous: '档案重',
    advertiser_unresolved: '未匹配',
    legacy_ambiguous: '旧冲突'
  }
  return labels[row.qianchuan_binding_state] ?? '待核对'
}

// 旧库的 login_state 默认是 offline，新增档案并不会检查专属 Chrome。
// 只有带最近校验时间的记录才能显示上次结果，不能把默认值当作当前离线。
function qcLoginLabel(row: QcRow): string {
  if (!row.last_check) return '登录未核实'
  return row.login_state === 'online' ? '上次记录已登录' : '上次记录未登录'
}

function qcLoginConfirmed(row: QcRow): boolean {
  return Boolean(row.last_check && row.login_state === 'online')
}

function boundQianchuanAccounts(account: AccountRow): QcRow[] {
  return qcs.value.filter((qc) => qc.bound_account_ids?.includes(account.id))
}

function openQianchuanBindings(): void {
  activeTab.value = '主体千川账号'
  setNotice('主体账号只保存独立网页登录身份；请在百应账号编辑表单中绑定广告主 ID 和主体。')
}

/** 千川绑定弹层的账号勾选（与表格勾选独立） */
function toggleSelectBind(id: number): void {
  if (bindSelected.value.has(id)) bindSelected.value.delete(id)
  else bindSelected.value.add(id)
}
</script>

<template>
  <div class="acct-view" ref="scrollEl">
    <!-- 全局统计卡 -->
    <div class="stats">
      <div class="stat-card"><div class="num">{{ stats?.account_count ?? 0 }}</div><div class="label">账号数</div></div>
      <div class="stat-card"><div class="num">{{ stats?.grouped_count ?? 0 }}</div><div class="label">已分组</div></div>
      <div class="stat-card"><div class="num">{{ stats?.material_count ?? 0 }}</div><div class="label">素材数</div></div>
      <div class="stat-card"><div class="num warn">{{ stats?.pending_publish ?? 0 }}</div><div class="label">待发布</div></div>
      <div class="stat-card"><div class="num">{{ stats?.qianchuan_count ?? 0 }}</div><div class="label">主体千川账号</div></div>
    </div>

    <!-- 工具栏 -->
    <div class="toolbar">
      <div class="tabs">
        <button
          v-for="tab in TABS"
          :key="tab"
          type="button"
          class="tab"
          :class="{ active: activeTab === tab }"
          :data-workspace-section-trigger="tab === '账号列表' ? 'account-list' : tab === '账号分组' ? 'account-groups' : 'account-qc'"
          data-workspace-section-stage="0"
          @click="activeTab = tab"
        >{{ tab }}</button>
      </div>
      <div class="spacer" />
      <button v-if="activeTab === '账号列表'" type="button" class="btn primary" :disabled="busy" @click="openAddAccount">新建账号</button>
      <button type="button" class="btn" :disabled="busy" @click="loadAll">刷新</button>
    </div>

    <div v-if="errorMsg" class="error-bar">{{ errorMsg }}</div>
    <div v-if="notice" class="notice-bar">{{ notice }}</div>

    <!-- ==================== 账号列表 Tab ==================== -->
    <div v-if="activeTab === '账号列表'" class="account-tab-content" data-workspace-section="account-list">
      <div class="account-filter-bar">
        <label>
          显示分组
          <select v-model.number="accountGroupId" class="mini-select" :disabled="busy">
            <option :value="0">全部账号</option>
            <option v-for="group in groups" :key="group.id" :value="group.id">{{ group.name }}</option>
          </select>
        </label>
        <span v-if="accountStatsDate" class="muted">统计日期 {{ accountStatsDate }}</span>
      </div>
      <!-- 批量控制条（FR-G6-01） -->
      <div class="batch-bar" data-workspace-section="account-groups">
        <label class="check-all">
          <input type="checkbox" :checked="filteredAccountsSelected" :disabled="busy || !filteredAccounts.length" @change="toggleSelectAll" />
          全选筛选结果
        </label>
        <button type="button" class="btn mini" :disabled="busy" @click="batchSetStatus('active')">批量启用</button>
        <button type="button" class="btn mini" :disabled="busy" @click="batchSetStatus('disabled')">批量停用</button>
        <select v-model.number="moveGroupId" class="mini-select" :disabled="busy" aria-label="批量分组目标">
          <option :value="null">移动到分组…</option>
          <option v-for="g in groups" :key="g.id" :value="g.id">{{ g.name }}</option>
        </select>
        <button type="button" class="btn mini" :disabled="busy" @click="batchMoveGroup">设置分组</button>
        <button type="button" class="btn mini" :disabled="busy" @click="batchDelete">批量删除</button>
        <button type="button" class="btn mini" :disabled="busy" @click="confirmExecute">确认执行</button>
        <button type="button" class="btn mini" :disabled="busy" @click="resetSettings">重置设置</button>
        <span class="batch-info">已选 {{ selectedIds.length }} 个</span>
      </div>

      <div class="pagination-bar">
        <span>共 {{ accounts.length }} 个账号<span v-if="accountGroupId"> · 筛选后 {{ filteredAccounts.length }} 个</span> · 当前 {{ accountRangeStart }}–{{ accountRangeEnd }}</span>
        <label>每页
          <select v-model.number="accountPageSize" @change="accountPage = 1">
            <option v-for="size in [10, 20, 30, 40, 50, 80, 100]" :key="size" :value="size">{{ size }}</option>
          </select>
          条
        </label>
        <button type="button" class="btn mini" :disabled="accountPage <= 1" @click="accountPage--">上一页</button>
        <span>{{ accountPage }} / {{ accountPageCount }}</span>
        <button type="button" class="btn mini" :disabled="accountPage >= accountPageCount" @click="accountPage++">下一页</button>
      </div>

      <div ref="accountListViewport" class="account-list-viewport" role="region" aria-label="账号列表，可滚动查看更多" tabindex="0" @scroll="onScroll">
        <div class="table-wrap account-table-wrap">
          <table class="grid account-grid">
            <colgroup>
              <col class="account-col-select" />
              <col class="account-col-identity" />
              <col class="account-col-qianchuan" />
              <col class="account-col-status" />
              <col class="account-col-material" />
              <col class="account-col-pending" />
              <col class="account-col-douyin" />
              <col class="account-col-plan" />
              <col class="account-col-actions" />
            </colgroup>
            <thead>
              <tr>
                <th scope="col"><input type="checkbox" aria-label="选择当前页账号" :checked="visibleAccountsSelected" :disabled="busy" @change="toggleVisibleAccountSelection" /></th>
                <th scope="col">百应账号与分组</th>
                <th scope="col" title="千川广告主 ID 与登录主体">广告主 / 主体</th>
                <th scope="col" title="账号状态">状态</th>
                <th scope="col" class="account-count">素材</th>
                <th scope="col" class="account-count" title="待发布任务">待发</th>
                <th scope="col" class="account-count" title="今日已确认抖音发布，审核中不计入">今日抖音</th>
                <th scope="col" class="account-count account-plan-count" title="今日首次收到有效千川计划 ID 的计划数">今日千川</th>
                <th scope="col">操作</th>
              </tr>
            </thead>
            <tbody>
              <template v-for="row in visibleAccounts" :key="row.id">
                <tr>
                  <td><input type="checkbox" :aria-label="'选择账号 ' + row.name" :checked="selected.has(row.id)" :disabled="busy" @change="toggleSelect(row.id)" /></td>
                  <td class="account-identity-cell">
                    <div class="account-identity-name">
                      <span class="cell-main account-text" :title="row.name">{{ row.name }}</span>
                      <span v-if="row.groups.length" class="tag ok account-text" :title="row.groups.join('、')">{{ row.groups.join('、') }}</span>
                    </div>
                    <div class="cell-sub account-text" :title="[row.nickname, row.douyin_id].filter(Boolean).join(' · ')">{{ [row.nickname, row.douyin_id].filter(Boolean).join(' · ') || '未填写抖音号' }}</div>
                    <div class="web-login-inline">
                      <button type="button" class="web-login-badge" :data-state="webLoginState('baiying', row.id)"
                        title="查看百应网页登录状态" @click="showWebLoginDetails('baiying', row.id, row.name)">
                        {{ webLoginLabels[webLoginState('baiying', row.id)] }}
                      </button>
                      <small v-if="webLoginTime('baiying', row.id)" :title="'最近检测 ' + webLoginTime('baiying', row.id, true)">{{ webLoginTime('baiying', row.id) }}</small>
                      <button type="button" class="web-login-check" :disabled="busy || !!webLoginCheckingKey"
                        title="检测百应网页登录" @click="checkWebLogin('baiying', row.id)">检测登录</button>
                    </div>
                  </td>
                  <td class="account-qc-cell">
                    <div class="account-qc-meta">
                      <span class="account-text account-qc-id" :title="`广告主 ID：${row.qianchuan_id || '未填写'}`">{{ row.qianchuan_id || '未填写' }}</span>
                      <span class="tag account-binding-state" :class="row.qianchuan_binding_state === 'ready' ? 'ok' : 'muted'" :title="qianchuanBindingLabel(row)">{{ qianchuanBindingShortLabel(row) }}</span>
                    </div>
                    <small class="cell-sub account-text account-qc-principal" :title="`主体：${row.qianchuan_principal_name || '未绑定'}`">主体 {{ row.qianchuan_principal_name || '未绑定' }}</small>
                    <div v-if="row.qianchuan_principal_id" class="web-login-inline">
                      <button type="button" class="web-login-badge" :data-state="webLoginState('qianchuan', row.qianchuan_principal_id)"
                        title="查看绑定主体的千川网页登录状态"
                        @click="showBoundPrincipalLoginDetails(row)">
                        {{ webLoginLabels[webLoginState('qianchuan', row.qianchuan_principal_id)] }}
                      </button>
                      <small v-if="webLoginTime('qianchuan', row.qianchuan_principal_id)" :title="'最近检测 ' + webLoginTime('qianchuan', row.qianchuan_principal_id, true)">{{ webLoginTime('qianchuan', row.qianchuan_principal_id) }}</small>
                    </div>
                  </td>
                  <td>
                    <button
                      type="button"
                      class="account-status-switch"
                      role="switch"
                      :aria-label="`账号 ${row.name} 启用状态`"
                      :aria-checked="row.status === 'active'"
                      :aria-busy="statusSavingAccountId === row.id ? 'true' : undefined"
                      :disabled="busy"
                      :title="statusSavingAccountId === row.id ? '正在保存' : (row.status === 'active' ? '点击停用账号' : '点击启用账号')"
                      @click="toggleStatus(row)"
                    >
                      <span class="account-status-track" aria-hidden="true"></span>
                      <span class="account-status-label" aria-hidden="true">{{ statusText(row) }}</span>
                      <span v-if="statusSavingAccountId === row.id" class="account-status-saving" aria-hidden="true">保存中</span>
                    </button>
                  </td>
                  <td class="account-count">{{ row.material_count }}</td>
                  <td class="account-count">{{ row.pending_publish }}</td>
                  <td class="account-count" :class="{ 'account-positive': (row.today_douyin_published ?? 0) > 0 }">{{ metricLabel(row.today_douyin_published) }}</td>
                  <td class="account-count account-plan-count" :class="{ 'account-positive': (row.today_qianchuan_published ?? 0) > 0 }">{{ metricLabel(row.today_qianchuan_published) }}</td>
                  <td>
                    <div class="account-row-actions">
                      <button type="button" class="btn mini" :disabled="busy" @click="openJingxuan(row)">百应</button>
                      <button type="button" class="btn mini" :disabled="busy"
                        aria-label="打开链接" title="在该账号的专属 Chrome 打开自填网址"
                        @click="showAccountUrl(row)">链接</button>
                      <button type="button" class="btn mini" :disabled="busy" title="打开创作者中心" @click="openCreatorCenter(row)">创作</button>
                      <button type="button" class="btn mini" :class="{ primary: row.qianchuan_binding_state !== 'ready' }" :disabled="busy" title="为该百应账号选择千川广告主 ID 和主体登录账号" @click="openQianchuanBinding(row)">{{ row.qianchuan_binding_state === 'ready' ? '改绑定' : '绑定千川' }}</button>
                      <button type="button" class="btn mini" :aria-expanded="expandedAccountId === row.id" :aria-controls="'account-details-' + row.id" @click="expandedAccountId = expandedAccountId === row.id ? null : row.id">{{ expandedAccountId === row.id ? '收起' : '详情' }}</button>
                    </div>
                  </td>
                </tr>
                <tr v-if="expandedAccountId === row.id" :id="'account-details-' + row.id" class="account-detail-row">
                  <td colspan="9">
                    <div class="compact-fields">
                      <span>账号 ID：{{ row.id }} · {{ row.groups.join('、') || '未分组' }}</span>
                      <span>运营分类：{{ row.category ?? '—' }} · 手机号：{{ row.phone ?? '—' }}</span>
                      <span>粉丝：{{ fmtCount(row.follower_count) }} · 作品：{{ fmtCount(row.aweme_count) }}</span>
                      <span>已加车商品：{{ metricLabel(row.success_count) }}</span>
                      <span>选品类目：{{ selectionCategoryDisplay(row.selection_category).summary }}</span>
                      <span>计划发布率：{{ metricLabel(row.publish_rate) }} · 卡优率：{{ metricLabel(row.karl_rate) }} · 广告条数：{{ metricLabel(row.ad_count) }}</span>
                      <span>客户端缓存：{{ loginMap[row.id] ? (loginMap[row.id]!.loggedIn ? '有客户端凭证' : '无客户端凭证') : '未检查' }}</span>
                      <span>托管浏览器：
                        <template v-if="browserPageStatus[row.id]?.state === 'checked'">
                          <template v-if="browserPageStatus[row.id]?.baiyingOpen">百应已打开 </template>
                          <template v-if="browserPageStatus[row.id]?.creatorCenterOpen">创作者中心已打开</template>
                          <template v-if="!browserPageStatus[row.id]?.baiyingOpen && !browserPageStatus[row.id]?.creatorCenterOpen">目标页面未打开</template>
                        </template>
                        <template v-else>{{ browserPageStatus[row.id]?.state === 'checking' ? '检测中' : '暂不可读取' }}</template>
                      </span>
                    </div>
                    <ul v-if="selectionCategoryDisplay(row.selection_category).paths.length" class="compact-category-paths">
                      <li v-for="path in selectionCategoryDisplay(row.selection_category).paths" :key="path">{{ path }}</li>
                    </ul>
                    <div class="compact-actions account-qc-actions">
                      <button type="button" class="btn mini primary" :disabled="busy || row.qianchuan_binding_state !== 'ready'" @click="openAccountQcLogin(row)">按绑定打开千川并核对广告主</button>
                      <span class="muted">主体登录态独立保存；更换绑定不会改写已创建任务的目标。</span>
                    </div>
                    <div class="compact-actions">
                      <button type="button" class="btn mini" :disabled="busy" @click="openBrowser(row)">抖音主站</button>
                      <button type="button" class="btn mini" :disabled="busy" @click="openSelectionSettings(row)">选品设置</button>
                      <button type="button" class="btn mini" :disabled="busy" @click="pullInfo(row)">拉取信息</button>
                      <button type="button" class="btn mini" :disabled="busy" @click="openMaterialFolder(row)">素材夹</button>
                      <button type="button" class="btn mini" :disabled="busy" @click="checkAccountLogin(row)">查客户端缓存</button>
                      <button type="button" class="btn mini" :disabled="busy" @click="openEditAccount(row)">编辑</button>
                      <button type="button" class="btn mini" :disabled="busy" @click="toggleStatus(row)">{{ row.status === 'active' ? '停用' : '启用' }}</button>
                      <button type="button" class="btn mini danger" :disabled="busy" @click="deleteAccount(row)">删除</button>
                    </div>
                  </td>
                </tr>
              </template>
              <tr v-if="!filteredAccounts.length">
                <td colspan="9" class="empty">{{ accounts.length ? '该分组下暂无账号' : '暂无账号，可点击「新建账号」' }}</td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- 浏览器视图宿主（覆盖图层，位置由本容器上报） -->
        <div v-if="viewState.open" class="browser-host" ref="browserHost">
          <div class="browser-bar">
            <span class="browser-title">{{ viewState.title || viewState.url }}</span>
            <button type="button" class="btn mini" @click="closeBrowser">关闭浏览器</button>
          </div>
        </div>
      </div>
    </div>

    <!-- ==================== 账号分组 Tab ==================== -->
    <template v-else-if="activeTab === '账号分组'">
      <div class="batch-bar" data-workspace-section="account-qc">
        <button type="button" class="btn mini" @click="groupForm.id = 0; groupForm.name = ''; groupForm.remark = ''; showGroupForm = true">新建分组</button>
        <button type="button" class="btn mini" @click="autoGroup">自动分组（按运营分类）</button>
      </div>
      <div class="group-grid">
        <div v-for="g in groups" :key="g.id" class="group-card">
          <div class="group-head">
            <strong>{{ g.name }}</strong>
            <span class="muted">{{ g.member_count }} 个账号</span>
          </div>
          <div class="group-ops">
            <button type="button" class="btn mini" @click="groupForm.id = g.id; groupForm.name = g.name; groupForm.remark = g.remark ?? ''; showGroupForm = true">重命名</button>
            <button type="button" class="btn mini danger" @click="deleteGroup(g)">删除</button>
          </div>
          <div class="group-members">
            <div v-for="a in accounts.filter((x) => x.groups.includes(g.name))" :key="a.id" class="member-row">
              <span>{{ a.name }}</span>
              <button type="button" class="btn mini" @click="assignToGroup(a.id, null)">移出</button>
            </div>
            <div v-if="accounts.filter((x) => x.groups.includes(g.name)).length === 0" class="muted">暂无账号</div>
          </div>
        </div>
      </div>
      <div v-if="groups.length === 0" class="empty-state">
        <strong>还没有账号分组</strong>
        <p>账号仍可正常使用。需要分组时点击上方“新建分组”；如果账号已填写运营分类，可点击“自动分组”。</p>
      </div>
    </template>

    <!-- ==================== 主体千川账号 Tab ==================== -->
    <template v-else-if="activeTab === '主体千川账号'">
      <div class="batch-bar">
        <button type="button" class="btn mini primary" @click="openPrincipalForm()">新增主体千川账号</button>
      </div>
      <p class="qc-login-guide">每个主体使用独立的 Chrome 登录资料。检测结果显示主体的网页登录状态，广告主权限由对应任务另行核对。</p>
      <div v-if="!compactLayout" class="table-wrap qc-table-wrap">
        <table class="grid">
          <thead><tr><th>主体账号</th><th>主体说明</th><th>已绑定百应账号</th><th>网页登录</th><th>备注</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="row in principals" :key="row.id">
              <td>{{ row.name }} <small class="cell-sub">ID {{ row.id }}</small></td>
              <td>{{ row.subject || '—' }}</td>
              <td>
                <span v-for="account in principalAccounts(row)" :key="account.id" class="tag account-principal-tag">
                  {{ account.name }} · {{ account.qianchuan_id || '缺广告主 ID' }}
                </span>
                <span v-if="!row.bind_count" class="muted">暂未绑定百应账号</span>
              </td>
              <td>
                <div class="web-login-inline">
                  <button type="button" class="web-login-badge" :data-state="webLoginState('qianchuan', row.id)"
                    title="查看千川网页登录状态" @click="showWebLoginDetails('qianchuan', row.id, row.name)">
                    {{ webLoginLabels[webLoginState('qianchuan', row.id)] }}
                  </button>
                  <small v-if="webLoginTime('qianchuan', row.id)" :title="'最近检测 ' + webLoginTime('qianchuan', row.id, true)">{{ webLoginTime('qianchuan', row.id) }}</small>
                </div>
              </td>
              <td>{{ row.remark || '—' }}</td>
              <td class="ops">
                <button type="button" class="btn mini primary" :disabled="busy" title="首次使用时在该主体专属浏览器登录；登录后仍可用此按钮重新打开" @click="openPrincipalLogin(row)">首次登录 / 打开</button>
                <button type="button" class="btn mini" :disabled="busy || !!webLoginCheckingKey" @click="checkWebLogin('qianchuan', row.id)">检测登录</button>
                <button type="button" class="btn mini" @click="openPrincipalForm(row)">编辑</button>
                <button type="button" class="btn mini danger" :disabled="busy" @click="deletePrincipal(row)">删除</button>
              </td>
            </tr>
            <tr v-if="!principals.length"><td colspan="6" class="empty">暂无主体千川账号，请新增登录身份后在百应账号中绑定。</td></tr>
          </tbody>
        </table>
      </div>
      <div v-else class="compact-list qc-card-list">
        <article v-for="row in principals" :key="row.id" class="compact-card">
          <div class="compact-head">
            <strong>{{ row.name }}</strong>
            <div class="web-login-inline">
              <button type="button" class="web-login-badge" :data-state="webLoginState('qianchuan', row.id)"
                title="查看千川网页登录状态" @click="showWebLoginDetails('qianchuan', row.id, row.name)">
                {{ webLoginLabels[webLoginState('qianchuan', row.id)] }}
              </button>
              <small v-if="webLoginTime('qianchuan', row.id)" :title="'最近检测 ' + webLoginTime('qianchuan', row.id, true)">{{ webLoginTime('qianchuan', row.id) }}</small>
              <span class="muted">ID {{ row.id }}</span>
            </div>
          </div>
          <div class="compact-summary"><span>{{ row.subject || '未填写主体说明' }}</span><span>绑定 {{ row.bind_count }} 个百应账号</span></div>
          <div class="compact-fields"><span v-for="account in principalAccounts(row)" :key="account.id">{{ account.name }} · 广告主 {{ account.qianchuan_id || '未填写' }}</span></div>
          <div class="compact-actions">
            <button type="button" class="btn mini primary" :disabled="busy" title="首次使用时在该主体专属浏览器登录；登录后仍可用此按钮重新打开" @click="openPrincipalLogin(row)">首次登录 / 打开</button>
            <button type="button" class="btn mini" :disabled="busy || !!webLoginCheckingKey" @click="checkWebLogin('qianchuan', row.id)">检测登录</button>
            <button type="button" class="btn mini" @click="openPrincipalForm(row)">编辑</button>
            <button type="button" class="btn mini danger" :disabled="busy" @click="deletePrincipal(row)">删除</button>
          </div>
        </article>
        <p v-if="!principals.length" class="empty">暂无主体千川账号。</p>
      </div>
    </template>

    <!-- ==================== 广告主档案（旧任务设置兼容） ==================== -->
    <template v-else>
      <div class="batch-bar">
        <button type="button" class="btn mini" @click="qcForm.id = 0; qcForm.qc_name = ''; qcForm.qc_id = ''; qcForm.subject = ''; qcForm.remark = ''; showQcForm = true">新增广告主档案</button>
      </div>
      <p class="qc-login-guide">这是旧版广告主配置档案，用于兼容已有的计划设置和历史记录；网页登录身份请在“主体千川账号”中管理，账号绑定在百应账号编辑表单中维护。</p>
      <div v-if="!compactLayout" class="table-wrap qc-table-wrap">
        <table class="grid">
          <thead>
            <tr>
              <th>广告主档案名</th>
              <th>广告主 ID</th>
              <th>所属主体</th>
              <th>旧关联账号数</th>
              <th>网页登录身份</th>
              <th>绑定状态</th>
              <th>最近校验</th>
              <th>备注</th>
              <th style="width: 300px">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in qcs" :key="row.id">
              <td>{{ row.qc_name ?? '—' }}</td>
              <td>
                {{ row.qc_id ?? '—' }}
                <button v-if="row.qc_id" type="button" class="btn mini" @click="copyText(row.qc_id!)">复制</button>
              </td>
              <td>{{ row.subject ?? '—' }}</td>
              <td>
                <span class="muted">仅供历史任务兼容</span>
              </td>
              <td>
                <span class="muted">不存于此档案</span>
              </td>
              <td>{{ row.bind_count }}</td>
              <td class="muted">{{ row.last_check ? new Date(row.last_check).toLocaleString('zh-CN') : '—' }}</td>
              <td>{{ row.remark ?? '—' }}</td>
              <td class="ops">
                <button type="button" class="btn mini" @click="qcForm.id = row.id; qcForm.qc_name = row.qc_name ?? ''; qcForm.qc_id = row.qc_id ?? ''; qcForm.subject = row.subject ?? ''; qcForm.remark = row.remark ?? ''; showQcForm = true">编辑</button>
                <button type="button" class="btn mini danger" @click="deleteQc(row)">删除</button>
              </td>
            </tr>
            <tr v-if="qcs.length === 0">
              <td colspan="9" class="empty">暂无千川账户，点左上「新增千川账户」开始</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="compactLayout" class="compact-list qc-card-list">
        <article v-for="row in qcs" :key="row.id" class="compact-card">
          <div class="compact-head"><strong>{{ row.qc_name || '未命名广告主档案' }}</strong><span class="tag muted">历史配置档案</span></div>
          <div class="compact-summary"><span>千川 ID：{{ row.qc_id || '—' }}</span><span>绑定 {{ row.bind_count }} 个账号</span><span>{{ row.subject || '未填写主体' }}</span></div>
          <div class="compact-actions">
            <button type="button" class="btn mini" @click="qcForm.id = row.id; qcForm.qc_name = row.qc_name ?? ''; qcForm.qc_id = row.qc_id ?? ''; qcForm.subject = row.subject ?? ''; qcForm.remark = row.remark ?? ''; showQcForm = true">编辑</button>
          </div>
          <details class="compact-details"><summary>详细信息与更多操作</summary>
            <div class="compact-fields"><span>内置缓存（与网页登录分开）：{{ qcLoginMap[row.id] ? (qcLoginMap[row.id]!.loggedIn ? '有记录' : '无记录') : '未检查' }}</span><span>最近登录记录：{{ row.last_check ? new Date(row.last_check).toLocaleString('zh-CN') : '—' }}</span><span>备注：{{ row.remark || '—' }}</span></div>
            <div class="compact-actions"><button v-if="row.qc_id" type="button" class="btn mini" @click="copyText(row.qc_id!)">复制 ID</button><button type="button" class="btn mini danger" @click="deleteQc(row)">删除</button></div>
          </details>
        </article>
        <p v-if="qcs.length === 0" class="empty">暂无千川账户，点「新增千川账户」开始</p>
      </div>
    </template>

    <div v-if="linkAccount" class="modal-mask" @click.self="closeAccountUrl" @keydown.esc.stop="closeAccountUrl">
      <form class="modal" role="dialog" aria-modal="true" aria-labelledby="account-url-title" @submit.prevent="submitAccountUrl">
        <h3 id="account-url-title">打开链接 · {{ linkAccount.name }}</h3>
        <div class="form-grid">
          <label class="full" for="account-url">
            网页网址
            <input id="account-url" v-model.trim="accountUrl" type="url" required autofocus
              :disabled="openingAccountUrl" placeholder="https://..." autocomplete="off" spellcheck="false" />
          </label>
        </div>
        <p v-if="accountUrlError" role="alert">{{ accountUrlError }}</p>
        <div class="modal-ops">
          <button type="button" class="btn" :disabled="openingAccountUrl" @click="closeAccountUrl">取消</button>
          <button type="submit" class="btn primary" :disabled="openingAccountUrl || !accountUrl">
            {{ openingAccountUrl ? '正在打开…' : '打开' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="webLoginDetails" class="modal-mask" @click.self="webLoginDetails = null" @keydown.esc.window.stop="webLoginDetails = null">
      <section class="modal web-login-dialog" role="dialog" aria-modal="true" aria-labelledby="web-login-dialog-title">
        <h3 id="web-login-dialog-title">{{ webLoginDetails.platform === 'baiying' ? '百应' : '千川主体' }}网页登录 · {{ webLoginDetails.name }}</h3>
        <p class="web-login-inline" aria-live="polite">
          <span class="web-login-badge" :data-state="webLoginState(webLoginDetails.platform, webLoginDetails.id)">
            {{ webLoginLabels[webLoginState(webLoginDetails.platform, webLoginDetails.id)] }}
          </span>
          <small v-if="webLoginDetailsResult">最近检测 {{ webLoginTime(webLoginDetails.platform, webLoginDetails.id, true) }}</small>
        </p>
        <p v-if="webLoginCheckingKey === webLoginKey(webLoginDetails.platform, webLoginDetails.id)">正在读取该账号专属 Chrome 的网页状态。</p>
        <p v-else>{{ webLoginDetailsResult?.message || '暂无检测记录。点击「检测登录」读取网页登录状态。' }}</p>
        <div class="modal-ops">
          <button type="button" class="btn" @click="webLoginDetails = null">关闭</button>
          <button type="button" class="btn primary" :disabled="busy || !!webLoginCheckingKey" @click="checkWebLoginFromDetails">检测登录</button>
        </div>
      </section>
    </div>

    <!-- ==================== 弹层：账号表单 ==================== -->
    <div v-if="showAccountForm" class="modal-mask" @click.self="showAccountForm = false">
      <div class="modal">
        <h3>{{ accountForm.id === 0 ? '新建账号' : '编辑账号' }}</h3>
        <p v-if="accountForm.id === 0" class="muted">保存后会在该账号专属 Chrome profile 分别打开百应和创作者中心。请在两个页面扫码/登录；登录态会保留在本机该账号的浏览器资料中。抖音主站登录不代表这两个入口都已登录。</p>
        <div class="form-grid">
          <label>名称 *<input v-model="accountForm.name" placeholder="账号名（也是素材目录名）" /></label>
          <label>抖音号<input v-model="accountForm.douyin_id" placeholder="抖音号 / sec_uid" /></label>
          <label>千川广告主 ID<input v-model="accountForm.qianchuan_id" inputmode="numeric" maxlength="20" placeholder="8–20 位数字" /></label>
          <label>主体千川账号
            <select v-model="accountForm.qianchuan_principal_id">
              <option value="0">暂不绑定</option>
              <option v-for="principal in principals" :key="principal.id" :value="String(principal.id)">{{ principal.name }}（{{ principal.bind_count }} 个账号共用）</option>
            </select>
          </label>
          <p class="full qc-login-guide">主体登录态独立保存。一个主体可以供多个百应账号使用；每个百应账号仍需填写自己的广告主 ID。</p>
          <label>运营分类<input v-model="accountForm.category" placeholder="如：美妆、食品" /></label>
          <label>绑定手机号<input v-model="accountForm.phone" /></label>
          <label>状态
            <select v-model="accountForm.status">
              <option value="active">启用</option>
              <option value="disabled">停用</option>
            </select>
          </label>
          <label class="full">备注<input v-model="accountForm.remark" /></label>
        </div>
        <div class="modal-ops">
          <button type="button" class="btn" @click="showAccountForm = false">取消</button>
          <button type="button" class="btn primary" :disabled="busy || !accountForm.name" @click="saveAccount">保存</button>
        </div>
      </div>
    </div>

    <!-- ==================== 弹层：百应账号千川绑定 ==================== -->
    <div v-if="showQianchuanBindingForm" class="modal-mask" @click.self="showQianchuanBindingForm = false">
      <div class="modal">
        <h3>绑定千川 · {{ qianchuanBindingForm.accountName }}</h3>
        <p class="muted">每个百应账号填写自己的广告主 ID，并选择登录用的主体千川账号。</p>
        <div class="form-grid">
          <label class="full">千川广告主 ID
            <input v-model="qianchuanBindingForm.advertiserId" inputmode="numeric" maxlength="20" placeholder="8–20 位数字" />
          </label>
          <label class="full">主体千川账号
            <select v-model="qianchuanBindingForm.principalId">
              <option value="0">暂不绑定主体</option>
              <option v-for="principal in principals" :key="principal.id" :value="String(principal.id)">{{ principal.name }}（{{ principal.bind_count }} 个百应账号共用）</option>
            </select>
          </label>
        </div>
        <p v-if="!principals.length" class="qc-login-guide">还没有主体登录身份。请先新增主体账号，再回来绑定。</p>
        <div class="modal-ops">
          <button v-if="!principals.length" type="button" class="btn" :disabled="busy" @click="addPrincipalForBinding">新增主体账号</button>
          <button type="button" class="btn" @click="showQianchuanBindingForm = false">取消</button>
          <button type="button" class="btn primary" :disabled="busy" @click="saveQianchuanBinding">保存绑定</button>
        </div>
      </div>
    </div>

    <!-- ==================== 弹层：分组表单 ==================== -->
    <div v-if="showGroupForm" class="modal-mask" @click.self="showGroupForm = false">
      <div class="modal">
        <h3>{{ groupForm.id === 0 ? '新建分组' : '重命名分组' }}</h3>
        <div class="form-grid">
          <label>分组名 *<input v-model="groupForm.name" /></label>
          <label>备注<input v-model="groupForm.remark" /></label>
        </div>
        <div class="modal-ops">
          <button type="button" class="btn" @click="showGroupForm = false">取消</button>
          <button type="button" class="btn primary" :disabled="busy || !groupForm.name" @click="saveGroup">保存</button>
        </div>
      </div>
    </div>

    <!-- ==================== 弹层：千川表单 ==================== -->
    <div v-if="showQcForm" class="modal-mask" @click.self="showQcForm = false">
      <div class="modal">
        <h3>{{ qcForm.id === 0 ? '新增千川账户' : '编辑千川账户' }}</h3>
        <div class="form-grid">
          <label>千川账户名<input v-model="qcForm.qc_name" /></label>
          <label>千川广告主 ID<input v-model="qcForm.qc_id" inputmode="numeric" maxlength="20" placeholder="8–20 位数字，计划页使用此 ID" /></label>
          <label>所属主体<input v-model="qcForm.subject" /></label>
          <label>备注<input v-model="qcForm.remark" /></label>
        </div>
        <p class="qc-login-guide">此处是旧计划配置使用的广告主档案。新账号绑定请在百应账号编辑表单填写广告主 ID 和主体千川账号。</p>
        <div class="modal-ops">
          <button type="button" class="btn" @click="showQcForm = false">取消</button>
          <button type="button" class="btn primary" :disabled="busy" @click="saveQc">保存</button>
        </div>
      </div>
    </div>

    <!-- ==================== 弹层：主体千川账号 ==================== -->
    <div v-if="showPrincipalForm" class="modal-mask" @click.self="showPrincipalForm = false">
      <div class="modal">
        <h3>{{ principalForm.id === 0 ? '新增主体千川账号' : '编辑主体千川账号' }}</h3>
        <div class="form-grid">
          <label>主体账号名称 *<input v-model="principalForm.name" placeholder="例如：公司主体千川账号" /></label>
          <label>主体说明<input v-model="principalForm.subject" placeholder="可选，便于识别登录身份" /></label>
          <label class="full">备注<input v-model="principalForm.remark" /></label>
        </div>
        <p class="qc-login-guide">此处只维护登录身份。请先保存，再到各百应账号编辑页分别填写广告主 ID 并选择此主体。</p>
        <div class="modal-ops">
          <button type="button" class="btn" @click="showPrincipalForm = false">取消</button>
          <button type="button" class="btn primary" :disabled="busy || !principalForm.name.trim()" @click="savePrincipal">保存</button>
        </div>
      </div>
    </div>

    <SelectionSettingsView
      v-if="selectionSettingsAccountId !== null"
      :key="selectionSettingsAccountId"
      :initial-account-id="selectionSettingsAccountId"
      dialog-only
      @close="selectionSettingsAccountId = null"
      @saved="onSelectionSettingsSaved"
    />
  </div>
</template>

<style scoped>
.acct-view {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px;
  background: var(--bg-app);
  /* 页面整体可滚动（修复「不能下滑」）；横向防溢出。
     浏览器视图打开时滚动会触发 onScroll 重报 bounds，覆盖层跟随不错位 */
  overflow-y: auto;
  overflow-x: hidden;
}

.stats {
  display: grid;
  grid-template-columns: repeat(5, 1fr);
  gap: 10px;
  flex-shrink: 0; /* 内容超高时不被压缩，交给 .acct-view 溢出滚动 */
}

.stat-card {
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 12px 14px;
  box-shadow: var(--shadow-card);
}
.stat-card:first-child { background: linear-gradient(135deg, #ffffff, var(--brand-soft)); border-color: #d4e3fb; }

.stat-card .num {
  font-size: 24px;
  font-weight: 600;
  color: var(--brand);
}

.stat-card .num.warn {
  color: #e67e22;
}

.stat-card .label {
  font-size: 12px;
  color: var(--text-muted);
  margin-top: 2px;
}

.toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  flex-wrap: wrap;
}

.tabs {
  display: flex;
  gap: 2px;
}

.tab {
  padding: 6px 14px;
  border-radius: var(--radius);
  color: var(--text-muted);
}

.tab.active {
  background: var(--brand-soft);
  color: var(--brand);
  font-weight: 600;
}

.spacer {
  flex: 1;
}

.batch-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  flex-shrink: 0;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 8px;
  box-shadow: var(--shadow-card);
}

.account-tab-content {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  min-height: 0;
  gap: 8px;
}

.account-filter-bar,
.account-filter-bar label {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.account-filter-bar {
  justify-content: space-between;
  font-size: 12px;
  flex-shrink: 0;
}

.account-filter-bar select { max-width: min(280px, 100%); }

.account-list-viewport {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 160px;
  overflow: auto;
  overscroll-behavior: contain;
  border-radius: var(--radius);
}

.qc-login-guide {
  flex-shrink: 0;
  margin: 0;
  padding: 9px 11px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--brand-soft);
  color: var(--text);
  font-size: 12px;
  line-height: 1.5;
}

.empty-state, .unlinked-qc-list {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  flex-shrink: 0;
  padding: 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--bg-panel);
  font-size: 13px;
}

.empty-state p { margin: 0; color: var(--text-muted); }
.unlinked-qc-list span { color: var(--text-muted); overflow-wrap: anywhere; }

.check-all {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-right: 4px;
  font-size: 13px;
}

.batch-info {
  margin-left: auto;
  font-size: 12px;
  color: var(--text-muted);
}

.mini-select {
  padding: 3px 6px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: #fff;
}

.table-wrap {
  /* 纵向滚动交给页面整体（.acct-view），这里只处理表格横向溢出 */
  flex: none;
  overflow-x: auto;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: var(--radius);
}

.grid {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.grid th,
.grid td {
  padding: 7px 8px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  white-space: nowrap;
}

.grid th {
  position: sticky;
  top: 0;
  background: var(--bg-app);
  color: var(--text-muted);
  font-weight: 500;
  z-index: 1;
}

.grid tr:hover td {
  background: #fafbfc;
}

.account-table-wrap {
  width: 100%;
  min-width: 940px;
  overflow: visible;
}

.account-grid { table-layout: fixed; }
.account-grid th, .account-grid td { padding: 4px 6px; line-height: 1.2; }
.account-col-select { width: 3%; }
.account-col-identity { width: 17%; }
.account-col-qianchuan { width: 19%; }
.account-col-status { width: 7%; }
.account-col-material { width: 5%; }
.account-col-pending { width: 6%; }
.account-col-douyin { width: 9%; }
.account-col-plan { width: 10%; }
.account-col-actions { width: 24%; }
.account-identity-cell { max-width: 270px; }
.account-identity-name { display: flex; align-items: center; gap: 6px; }
.account-identity-name .tag { font-size: 11px; max-width: 90px; margin-right: 0; }
.account-text { display: block; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.account-qc-cell { min-width: 0; font-variant-numeric: tabular-nums; }
.account-qc-meta { display: flex; min-width: 0; align-items: center; gap: 4px; }
.account-qc-id { flex: 1 1 auto; white-space: nowrap; font-size: 12px; }
.account-binding-state { flex: 0 0 auto; margin: 0; padding: 1px 5px; font-size: 10px; }
.account-qc-principal { white-space: nowrap; font-size: 11px; line-height: 1.15; }
.web-login-inline { display: flex; flex-wrap: wrap; align-items: center; gap: 3px 6px; margin-top: 3px; }
.web-login-inline small { font-size: 10px; color: var(--text-muted); font-variant-numeric: tabular-nums; }
.web-login-badge {
  display: inline-flex; align-items: center; padding: 1px 5px; border: 1px solid var(--border);
  border-radius: var(--radius-control); background: var(--bg-app); color: var(--text-muted);
  font: inherit; font-size: 10px; white-space: nowrap;
}
button.web-login-badge { cursor: pointer; }
button.web-login-badge:hover { border-color: currentColor; }
.web-login-badge[data-state="checking"] { background: var(--brand-soft); color: var(--brand); }
.web-login-badge[data-state="logged_in"] { background: var(--bg-panel); color: var(--success); }
.web-login-badge[data-state="login_required"] { background: var(--bg-panel); color: var(--danger); }
.web-login-badge[data-state="verification_required"] { background: var(--bg-panel); color: var(--warning); }
.web-login-check { padding: 0; border: 0; background: transparent; color: var(--brand); cursor: pointer; white-space: nowrap; font: inherit; font-size: 10px; }
.web-login-check:disabled { opacity: .5; cursor: not-allowed; }
.web-login-dialog > p { margin: 8px 0; line-height: 1.5; }
.account-unbound { display: block; }
.account-status-switch {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-height: 22px;
  padding: 0;
  color: var(--text-muted);
  font-size: 11px;
  font-weight: 600;
  vertical-align: middle;
}
.account-status-switch[aria-checked='true'] { color: var(--brand); }
.account-status-track {
  position: relative;
  width: 22px;
  height: 13px;
  border-radius: 999px;
  background: var(--text-muted);
  transition: background-color .16s ease;
}
.account-status-track::after {
  content: '';
  position: absolute;
  top: 2px;
  left: 2px;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--bg-panel);
  transition: transform .16s ease;
}
.account-status-switch[aria-checked='true'] .account-status-track { background: var(--brand); }
.account-status-switch[aria-checked='true'] .account-status-track::after { transform: translateX(9px); }
.account-status-switch[aria-busy='true'] .account-status-track,
.account-status-switch[aria-busy='true'] .account-status-label { visibility: hidden; }
.account-status-saving { position: absolute; left: 0; color: var(--text-muted); }
@media (prefers-reduced-motion: reduce) {
  .account-status-track, .account-status-track::after { transition: none; }
}
.account-grid .account-count { text-align: right; font-variant-numeric: tabular-nums; }
.account-grid .account-plan-count { background: var(--brand-soft); }
.account-grid .account-positive { color: var(--success); font-weight: 600; }
.account-row-actions { display: flex; align-items: center; justify-content: flex-start; gap: 4px; flex-wrap: nowrap; white-space: nowrap; }
.account-row-actions .btn { flex: 0 0 auto; padding: 2px 5px; font-size: 11px; }
.account-grid .account-detail-row td { padding: 10px 14px; white-space: normal; background: var(--bg-app); }
.account-detail-row .compact-fields { grid-template-columns: repeat(auto-fit, minmax(195px, 1fr)); margin-top: 0; }
.account-qc-actions { margin-bottom: 7px; font-size: 12px; }

.cell-main {
  font-weight: 600;
}

.cell-sub {
  font-size: 12px;
  color: var(--text-muted);
}

.tag {
  display: inline-block;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 12px;
  background: var(--bg-placeholder);
  color: var(--text-muted);
  margin-right: 3px;
}

.tag.ok {
  background: var(--brand-soft);
  color: var(--brand);
}

.tag.muted {
  background: var(--bg-placeholder);
  color: var(--text-muted);
}

.muted {
  color: var(--text-muted);
}

.ops {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.pagination-bar {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
  flex-wrap: wrap;
  flex-shrink: 0;
  padding: 10px 2px;
  color: var(--text-muted);
  font-size: 12px;
}

.pagination-bar label { display: flex; align-items: center; gap: 5px; }
.pagination-bar select { min-width: 64px; padding: 4px 6px; border: 1px solid var(--border); border-radius: 4px; background: var(--bg-panel); color: var(--text); }

.empty {
  text-align: center;
  color: var(--text-muted);
  padding: 30px 0;
}

.btn {
  padding: 5px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: #fff;
  color: var(--text);
  font-size: 13px;
  cursor: pointer;
}

.btn:hover:not(:disabled) {
  border-color: var(--brand);
  color: var(--brand);
  background: var(--brand-soft);
}

.btn.primary {
  background: var(--brand);
  border-color: var(--brand);
  color: #fff;
}
.btn.primary:hover:not(:disabled) { background: var(--brand); color: #fff; }

.btn.mini {
  padding: 2px 7px;
  font-size: 12px;
}

.btn.danger {
  color: #d64545;
  border-color: #efd0d0;
}

.btn.danger:hover {
  border-color: #d64545;
}

.btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.compact-list { display: none; }
.compact-card { min-width: 0; padding: 13px 14px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); box-shadow: var(--shadow-card); }
.compact-card:hover { border-color: #bacced; }
.compact-head, .compact-summary, .compact-actions { display: flex; align-items: center; gap: 8px; }
.compact-head { justify-content: space-between; }
.compact-head strong { font-size: 14px; color: var(--text); }
.compact-summary { flex-wrap: wrap; margin: 8px 0; color: var(--text-muted); font-size: 12px; }
.compact-summary span + span::before { content: '·'; margin-right: 8px; }
.compact-actions { flex-wrap: wrap; }
.compact-details { margin-top: 9px; border-top: 1px solid var(--border); padding-top: 8px; }
.compact-details summary { color: var(--brand); cursor: pointer; font-size: 12px; }
.compact-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px 12px; margin: 9px 0; color: var(--text-muted); font-size: 12px; overflow-wrap: anywhere; }
.compact-category-paths { max-height: 120px; margin: 0 0 9px; padding-left: 20px; overflow: auto; color: var(--text-muted); font-size: 12px; }

@media (max-width: 2400px) {
  .qc-table-wrap { display: none; }
  .compact-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 320px), 1fr)); gap: 8px; flex: none; }
}
@media (max-width: 1200px) {
  .stats { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .batch-info { margin-left: 0; }
}
@media (max-width: 520px) {
  .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

.error-bar {
  background: #fdecec;
  color: #b33939;
  border: 1px solid #f2c4c4;
  border-radius: var(--radius);
  padding: 6px 10px;
  font-size: 13px;
  flex-shrink: 0;
}

.notice-bar {
  background: #eef6ff;
  color: #1e6fd9;
  border: 1px solid #cfe5ff;
  border-radius: var(--radius);
  padding: 6px 10px;
  font-size: 13px;
  flex-shrink: 0;
}

/* 浏览器视图宿主：覆盖图层的位置上报容器 */
.browser-host {
  height: 260px;
  flex-shrink: 0;
  background: #fff;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
}

.browser-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 5px 10px;
  background: var(--bg-app);
  border-bottom: 1px solid var(--border);
}

.browser-title {
  font-size: 12px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 分组 */
.group-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 10px;
  align-content: start;
  flex: none; /* 不被压缩，内容超高时由 .acct-view 溢出滚动 */
}

.group-card {
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 10px;
}

.group-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}

.group-ops {
  display: flex;
  gap: 4px;
  margin-bottom: 8px;
}

.group-members {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.member-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
  padding: 2px 4px;
  border-radius: 4px;
}

.member-row:hover {
  background: var(--bg-app);
}

/* 弹层 */
.modal-mask {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.35);
  display: grid;
  place-items: center;
  z-index: 50;
}

.modal {
  background: #fff;
  border-radius: var(--radius);
  padding: 16px;
  width: min(560px, calc(100vw - 32px));
  min-width: 0;
  max-width: 560px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.15);
}

.modal h3 {
  margin: 0 0 12px;
  font-size: 15px;
}

.form-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}

.form-grid label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
  color: var(--text-muted);
}

.form-grid label.full {
  grid-column: 1 / -1;
}

.form-grid input,
.form-grid select {
  padding: 6px 8px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  font-size: 13px;
}

.modal-ops {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 14px;
}

.bind-list {
  max-height: 300px;
  overflow: auto;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.bind-item {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
}
.acct-view { gap: 12px; padding: 14px; }
.stats { gap: 10px; }
.stat-card { padding: 10px 12px; }
.stat-card .num { font-size: 20px; }
.stat-card:first-child { background: var(--bg-panel); border-color: var(--border); }
.btn { min-height: 32px; border-radius: var(--radius-control); }
.btn.primary { border-color: var(--brand); background: var(--brand); color: #fff; }
.modal { border-radius: 20px; box-shadow: var(--shadow-float); }
.modal-mask { background: rgb(29 29 31 / 40%); }
.table-wrap { border-radius: var(--radius-control); }
.compact-card { padding: 14px; }
</style>
