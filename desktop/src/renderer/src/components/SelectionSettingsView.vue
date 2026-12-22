<script setup lang="ts">
import ProductListPageSize, { parseProductListPageSize, useProductListPage } from './ProductListPageSize.vue'
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useAppRefresh } from '../utils/app_refresh'
import BrowserPane from './BrowserPane.vue'
import SelectionFilterEditor from './SelectionFilterEditor.vue'
import BatchFilterSummary from './BatchFilterSummary.vue'
import ProductSummary from './ProductSummary.vue'
import { createSelectionFilterSettings } from '../utils/selection_filters'
import type { CandidatePoolQuotaRule, SelectionFilterSettings } from '../utils/selection_filters'
import {
  allocateExclusiveCandidates,
  candidateLeafCategoryId,
  filterCandidatesByRegistry,
  rankByRecommendedCategories,
  rankCandidatesForBatch,
  scoreUnifiedCandidatePools,
  selectionFilterFingerprint,
  selectionPoolVisibilityFingerprint
} from '../utils/selection_candidates'
import { notifyGlobal } from '../utils/notifications'
import { toUserSelectionError, toUserSelectionMessage } from '../utils/selection_error_ux'
import {
  applyVisibleCategorySelection,
  CANDIDATE_POOL_START_PERCENT,
  hasBatchCandidatePoolReachedThreshold,
  hasPreparedBatchVideo,
  batchPublicationProgress,
  remainingBatchPublishSlots,
  buildSelectionCategoryPlan,
  canAutoResumeSelection,
  compareRecoverySettings,
  createSingleFlight,
  evaluateSelectionCooldownResume,
  filterPendingRecoveryAccounts,
  findAccountResourcePathConflicts,
  getSelectionErrorRecoveryState,
  getSelectionBatchFinalState,
  getSelectionRecoveryMode,
  MAX_SELECTION_REFILL_ROUNDS,
  selectionRefillDelayMinutes,
  isUnconfirmedLoginFalseNegative,
  resolveRecoveryCategorySelection,
  retryUnconfirmedLoginCheck,
  runSequentialSelectionBatch,
  selectCandidateIdsForAccount,
  type SelectionAccountResult,
  type SelectionBatchOutcome,
  type SelectionAccountState
} from '../utils/selection_batch'

function isSelectionAccountUnavailable(value: string | undefined): boolean {
  return value === 'ACCOUNT_SWITCH_CAPTCHA' || value === 'ACCOUNT_SWITCH_LOGIN' ||
    value === 'ACCOUNT_SWITCH_DISCONNECT' || value === 'LOGIN_OR_PAGE_STATE_UNCONFIRMED' ||
    value === 'ACCOUNT_LOGIN_STATE_UNCONFIRMED'
}

function consumer11001RetryPlan(reason: string, logs: unknown, accountId: number): {
  code: 'BAIYING_RATE_LIMIT' | 'BAIYING_NETWORK_ERROR' | 'BAIYING_11001_UNCONFIRMED'
  label: string
  cooldownSeconds: number
} {
  const classification = toUserSelectionError(reason).classification
  const code = classification === 'BAIYING_NETWORK_ERROR' || classification === 'BAIYING_11001_UNCONFIRMED'
    ? classification : 'BAIYING_RATE_LIMIT'
  const label = code === 'BAIYING_NETWORK_ERROR'
    ? (reason.includes('11001') ? '百应商品核验返回 11001，平台提示网络错误' : '百应商品核验遇到短时网络错误')
    : code === 'BAIYING_11001_UNCONFIRMED'
      ? '百应商品核验返回 11001，原因未确认'
      : (reason.includes('11001') ? '百应商品核验返回 11001，平台提示频控' : '百应商品核验遇到频控')
  const accountLogs = Array.isArray(logs) ? logs.filter((entry) => {
    const log = entry && typeof entry === 'object' ? entry as Record<string, unknown> : {}
    return Number(log.accountId) === accountId
  }) as Record<string, unknown>[] : []
  const lastConfirmedCartId = accountLogs.reduce((latest, log) =>
    String(log.code ?? '') === 'SUCCESS_PRODUCT_CART_ADDED' ? Math.max(latest, Number(log.id) || 0) : latest, 0)
  const previousCount = accountLogs.filter((log) => {
    const previousCode = String(log.code ?? '')
    return (previousCode === code ||
      (code === 'BAIYING_11001_UNCONFIRMED' && previousCode === 'BAIYING_RATE_LIMIT')) &&
      (Number(log.id) || 0) > lastConfirmedCartId
  }).length
  const baseSeconds = code === 'BAIYING_NETWORK_ERROR' ? 30 : 60
  return { code, label, cooldownSeconds: Math.min(15 * 60, baseSeconds * (2 ** Math.min(previousCount, 5))) }
}

function safeCandidateCollectorErrorDetail(input: unknown): string {
  const raw = String(input instanceof Error ? input.message : input ?? '').trim()
  if (!raw) return ''
  return raw
    .replace(/https?:\/\/[^\s)]+/gi, (value) => {
      try {
        const url = new URL(value)
        for (const key of [...url.searchParams.keys()]) {
          if (/(cookie|token|secret|auth|session|password|signature|sign)/i.test(key)) {
            url.searchParams.set(key, '[redacted]')
          }
        }
        return url.toString()
      } catch {
        return '[redacted-url]'
      }
    })
    .replace(/(cookie|token|secret|auth|session|password|signature|sign)\s*[=:]\s*[^\s,;]+/gi, '$1=[redacted]')
    .slice(0, 1_200)
}

const props = withDefaults(defineProps<{
  initialAccountId?: number | null
  dialogOnly?: boolean
  active?: boolean
  scheduledStart?: SelectionScheduleDue | null
}>(), {
  initialAccountId: null,
  dialogOnly: false,
  active: true,
  scheduledStart: null
})
const emit = defineEmits<{
  (event: 'close'): void
  (event: 'saved', accountId: number): void
  (event: 'navigate', value: string): void
  (event: 'scheduled-start-handled', date: string, outcome: string): void
}>()

interface CategoryNode {
  id: string
  name: string
  children: CategoryNode[]
}

interface AccountRow {
  id: number
  name: string
  status: string
  douyin_id?: string | null
}

type LoginCheckState = 'checking' | 'logged_in' | 'login_required' | 'verification_required' | 'unknown'

interface LoginPlatformResult {
  state: LoginCheckState
  message: string
}

interface LoginPreflightTarget {
  accountId: number
  accountName: string
  profilePath?: string
  resolvedProfilePath?: string
  contextError?: string
  publishOnly?: boolean
}

interface LoginPreflightAccount extends LoginPreflightTarget {
  baiying: LoginPlatformResult
  creatorCenter: LoginPlatformResult
  manualBaiyingConfirmed?: boolean
  manualCreatorCenterConfirmed?: boolean
}

interface LoginPreflightDialog {
  batchId: string | null
  accounts: LoginPreflightAccount[]
  checking: boolean
}

interface AccountRunContext {
  profileKey: string
  profilePath?: string
  resolvedProfilePath: string
  downloadPath: string
  settings: Record<string, unknown>
}

interface SelectionRecoveryAccount {
  batchId: string
  accountId: number
  accountName: string
  sequence: number
  state: string
  stage: string
  error: string
  legacyLoginUnconfirmed?: boolean
  candidates: SelectionCandidate[] | null
  selectedIndexes: number[] | null
  completed: Array<Record<string, unknown>> | null
  sourcePoolState?: {
    sources: Record<string, { fingerprint: string; productCount: number; readAt: string; pagePath?: string; scrollPosition?: number }>
    samePoolCount: number
    nextRetryAt?: string
    detailAttemptedIds?: string[]
    tabOffsets?: Record<string, number>
    refillRound?: number
    refillRetryAt?: string
    refillStartFailures?: number
    refillWaitingForSpeechModel?: boolean
    batchPoolAdmitted?: boolean
    firstSelectionPassFinished?: boolean
  } | null
  updatedAt?: string
}

type SelectionLogLevel = 'success' | 'info' | 'warning' | 'error'

interface SelectionRunLog {
  id: number
  batchId: string
  accountId: number
  accountName: string
  productId: string
  productTitle: string
  stage: string
  code: string
  message: string
  detail: string
  createdAt: string
  legacy?: boolean
}

interface SelectionRunLogInput {
  stage: string
  code: string
  message: string
  detail?: string
  productId?: string
  productTitle?: string
}

interface PrioritySourceReadResult {
  sourceKey: string
  label: string
  status: 'read' | 'empty' | 'skipped' | 'disabled'
  productCount: number
  candidateNodeCount?: number
  productNodeCount?: number
  parsedCandidateCount?: number
  matchedCandidateCount?: number
  passedCandidateCount?: number
  weightedHitCount?: number
  categoryFilteredCount?: number
  mutualExclusionSkippedCount?: number
  firstProductIds?: string[]
  sourceOutcome?: string
  pageListDiagnosis?: string
  detail?: string
  readError?: string
  failedCategoryPath?: string[]
  deferredCategories?: Array<{ categoryIds: string[]; reason: string }>
  categoryTabReads?: Array<{
    categoryIds: string[]
    refreshedAfterTimeout?: boolean
    categoryVerification?: { emptyReason?: string }
  }>
  dataCapturedAt?: string
  visibilityFingerprint?: string
  productIdFingerprint?: string
  readAt?: string
  pagePath?: string
  scrollPosition?: number | { top?: number; height?: number; viewport?: number }
  pageReads?: Array<{ query?: number; step: number; scrollTop?: number; newProductIds?: number }>
  categoryTabNextOffset?: number
  categoryTabTotal?: number
  categoryTabReadLimitReached?: boolean
  sourceReadLimitReached?: boolean
  scrollPositions?: Record<string, number>
  sourceFilterRejected?: number
  rankSelection?: Record<string, string>
  sourceCategoryTabs?: Array<{ name?: string; categoryId?: string; status?: string; level?: number; selected?: boolean }>
}

function visibleSourceNoCandidateMessage(
  results: PrioritySourceReadResult[],
  fallback: string
): string {
  if (!results.length) return '当前没有启用的百应来源，本轮未检查商品。'
  const failed = results.filter((source) => source.status === 'skipped')
  if (failed.length) {
    const labels = failed.map((source) => source.label || source.sourceKey).join('、')
    return `${labels}读取未成功，本轮货源检查不完整，不能据此判断百应没有商品。请查看来源日志详情，确认页面和登录状态后恢复批次。`
  }
  if (results.every((source) => source.status === 'empty')) {
    return '已成功检查本轮启用的百应来源，但当前可见列表均显示为空。'
  }
  const unparsed = results.filter((source) =>
    source.status === 'read' && source.productCount > 0 && source.parsedCandidateCount === 0
  )
  if (unparsed.length) {
    return `${unparsed.map((source) => source.label || source.sourceKey).join('、')}读到了商品 ID，但没有解析出可评分商品行；本次不能判断是否有符合条件的商品，请查看来源日志详情。`
  }
  return fallback
}

interface SelectionRecoveryBatch {
  batchId: string
  state: string
  payload: Record<string, unknown>
  accounts: SelectionRecoveryAccount[]
  runLogs?: SelectionRunLog[]
  /** 兼容旧版恢复引擎的返回字段。 */
  failureLogs?: SelectionRunLog[]
  updatedAt?: string
}

interface SelectionRecoveryHooks {
  batchId: string
  state: SelectionRecoveryAccount
  persist: (patch: Record<string, unknown>) => Promise<void>
  /** 旧失败分支兼容名称；新成功/提示事件统一使用 logEvent。 */
  logFailure: (value: SelectionRunLogInput) => Promise<void>
  logEvent: (value: SelectionRunLogInput) => Promise<void>
  logEvents: (values: SelectionRunLogInput[]) => Promise<void>
}

interface AccountCandidatePlan {
  candidates: SelectionCandidate[]
  remainingCapacity?: number
  /** 完成本机/配额/发布锁过滤后的唯一三源候选池；只留在预览缓存，不写入批次 payload。 */
  candidatePool?: SelectionCandidate[]
  /** 来源统一筛选后的原始候选池；允许同条件账号复用，账号登记/配额不包含在内。 */
  sharedCandidatePool?: SelectionCandidate[]
  candidatePoolMeta?: {
    createdByAccountId: number
    filterFingerprint: string
    visibilityFingerprint: string
    dataCapturedAt: string
    reuseStatus: 'created' | 'reused' | 'not_reused'
    reuseReason?: string
  }
  registryExcluded: Array<{ candidate: SelectionCandidate; reason: string }>
  mutualExclusionSkipped: SelectionCandidate[]
  rejectedCandidates: SelectionCandidate[]
  prioritySourceResults: PrioritySourceReadResult[]
  warnings: string[]
  recommendedCategories: Array<{ categoryId: string; highScoreCount: number; averageScore: number }>
  categoryEnrichment?: { summary?: string; detailUnresolvedProductIds?: string[]; deferredCount?: number }
}

interface PendingListRow {
  productId: string
  title: string
  collectedByAccountId: number
  capturedAt: string
  missingReasons: string[]
}

interface BatchCandidatePool {
  pendingListRows?: PendingListRow[]
  target: number
  mode?: 'total' | 'quota'
  quotaRules?: CandidatePoolQuotaRule[]
  quotaProgress?: Array<{ ruleId: string; collected: number; target: number; effectiveTarget?: number; transferredIn?: number; transferredOut?: number; deficit: number }>
  quotaTransfers?: Array<{ fromRuleId: string; toRuleId: string; count: number; transferredAt: string }>
  excludedProductIds?: string[]
  collectorAccountIds: number[]
  filterFingerprint: string
  rows: SelectionCandidate[]
  revalidationRows?: SelectionCandidate[]
  sourceState: { autoResumeAllowed?: boolean; collectors: Record<string, { tabOffsets: Record<string, number>; samePoolCount: number; rateLimitCount?: number; nextRetryAt?: string; nextQuotaRuleIndex?: number; scrollSteps?: number; rawLimit?: number; scrollPositions?: Record<string, number>; detailAttemptedIds?: string[]; listVerificationSeenIds?: Record<string, string[]>; ruleStates?: Record<string, { samePoolCount: number; nextRetryAt?: string; exhausted?: boolean; scrollSteps?: number; rawLimit?: number; scrollPosition?: number; categoryTabOffset?: number; unconfirmedHotSpotCategoryIds?: string[]; detailAttemptedIds?: string[]; listVerificationSeenIds?: string[] }> }> }
  status: 'collecting' | 'ready'
  capturedAt: string
}

interface SavedLocalCandidatePool {
  batchId: string
  duplicateBatches: Array<{ batchId: string; capturedAt: string; updatedAt: string }>
  status: 'collecting' | 'ready'
  count: number
  recentCount: number
  pendingRevalidationCount: number
  target: number
  mode: 'total' | 'quota'
  capturedAt: string
  updatedAt: string
  collectorAccountIds: number[]
  sourceCounts: Record<string, number>
  minimumCommissionRate: number | null
  maximumCommissionRate: number | null
  excludedCategoryCount: number
  preview: Array<{ productId: string; title: string; sourceKey: string }>
}

interface FilterField {
  label: string
  options: string[]
  multiple: boolean
}

interface SelectionCandidate {
  collectedByAccountId?: number
  fillsCollectorAccountId?: number
  capturedAt?: string
  cardIndex: number
  productId: string
  cartAdded?: boolean
  publicationLock?: {
    productId: string
    productName?: string
    taskIds: number[]
    queueStatuses: string[]
    platformStatuses: string[]
  }
  cartAttempted?: boolean
  commodityId: string
  title: string
  price: number | null
  coverUrl?: string
  monthSales: number | null
  saleAmount: number | null
  conversionRate: number | null
  views: number | null
  commissionRate: number | null
  shopScore: number | null
  trendRising: boolean
  trendKnown?: boolean
  trendStatus?: string
  trendSlope?: number | null
  trendPoints?: number
  poolRank: number
  sources?: CandidateSource[]
  dataMetrics?: Record<string, number | null>
  batchRandomKey?: number
  metricSources?: Record<string, string>
  analysisScore?: number | null
  unifiedScore?: number | null
  hotOrRankBoost?: number
  businessPriorityBoost?: number
  analysisRawScore?: number | null
  analysisCoverage?: number
  analysisMetricCount?: number
  detailCapturedAt?: string
  analysisMissingMetrics?: string[]
  estimatedSalesAmount?: number | null
  analysisReasons?: string[]
  analysisStatus?: string
  analysisError?: string
  analysisRejected?: boolean
  thresholdReasons?: string[]
  titleBannedWord?: string
  titleFilterExcluded?: boolean
  status?: string
  selected: boolean
  sourceCategorySelection?: { level1: string[]; level2: string[]; level3: string[] }
  sourceCategoryId?: string
  sourceCategoryIds?: string[]
  sourceCategoryName?: string
  sourceRecords?: Array<{ sourceKey: string; categoryPath?: string[]; rankBoard?: string; sourceCategoryId?: string; sourceCategoryName?: string }>
  categoryIds?: string[]
  leafCategoryId?: string
  sourceKey?: string
  quotaRuleId?: string
  sourceUrl?: string
  selectionMode?: 'general' | 'category'
  categoryMode?: 'auto' | 'manual'
  categoryStatus?: string
  categorySource?: string
  categoryError?: string
  mutualExclusionReason?: string
  mutualExclusionWinnerAccountId?: number
  reusedFromBatchId?: string
}

interface CandidateDetail extends Partial<SelectionCandidate> {
  productId: string
  title: string
  sourceCategoryIds?: string[]
  revalidationPending?: boolean
}

type CategoryLevel = 'level1' | 'level2' | 'level3'
type CandidateSource = 'hotSpot' | 'allianceRank' | 'selectionSquare'
const DB_PATH = 'D:\\software\\投广客户端\\data\\ad_client.db'
const COMPLIANCE_DEFAULT_BANNED_WORDS = [
  '高仿', '仿牌', '假货', '假冒', '伪劣', '三无产品', '无中文标签', '无生产日期', '无保质期', '无生产厂家',
  '盗版', '侵权', '山寨', '套牌', '假证', '假检测报告', '虚假宣传', '夸大宣传', '包治', '根治',
  '特效药', '处方药', '禁售', '违禁品', '毒品', '枪支', '弹药', '管制刀具', '赌博', '博彩',
  '六合彩', '色情', '成人用品', '成人视频', '裸聊', '刷单', '刷粉', '刷量', '代考', '代写',
  '作弊器', '窃听器', '针孔摄像', '破解软件', '盗号', '外挂', '个人信息', '银行卡信息', '假币', '人民币'
]
const PROTOTYPE_BANNED_WORDS = [
  '罗永浩', '郝劭文', '正能量小明', '小明', '贾乃亮', '木森', '森弟', '大漠叔叔', '别叫我马大哈', '查文娟',
  '娟砸的废话bot', '笑笑姐', '小蝴蝶', '心动方程式', '与辉', '董与辉', 'K总', '达乐', '老罗', '大舞台',
  '朱朱', '乡妹朱朱', '朱婷', '农村涛涛励志百货', '小熊励志百货', '励志娃聪聪百货', '乐观励志阿文百货', '励志阿文百货', '农村励志小聪百货', '周周百货园',
  '毛毛和爷爷的小店', '小勇在努力', '黄家敏', '匡赐有好物', '与辉同行', '汉森', '罗总', '郝邵文', '交个朋友', '博学罗交个朋友',
  '亮哥', '罗罗', '亮亮', '安安', '唐梦琪', '三公主', '唐三妹', '一路向前', '一颗小小草'
]
const SUPERSTITION_BANNED_WORDS = [
  '封建迷信', '迷信用品', '算命', '算卦', '占卜', '占星', '看相', '看手相', '手相', '面相',
  '命理', '星座运势', '生肖运势', '风水', '玄学', '运势预测', '改命', '改运', '转运', '开运',
  '招财', '旺财', '旺运', '催财', '聚财', '招桃花', '催姻缘', '旺姻缘', '辟邪', '驱邪',
  '镇宅', '化煞', '消灾', '消灾解难', '符咒', '灵符', '护身符', '平安符', '招财符', '太岁符',
  '五帝钱', '八卦镜', '转运珠', '本命佛', '佛牌', '开光', '法器', '开运摆件', '招财摆件', '风水摆件'
]
const OPTIONAL_MALL_TITLE_BANNED_WORDS = ['编码', '过号', '集合', '随机', '测试', '勿拍', '链接', '补差价']
const DEFAULT_BANNED_WORDS = Array.from(new Set([
  ...COMPLIANCE_DEFAULT_BANNED_WORDS, ...PROTOTYPE_BANNED_WORDS, ...SUPERSTITION_BANNED_WORDS
]))

function matchedSelectionTitleBannedWord(title: unknown, settings: Record<string, unknown>): string {
  const configured = Array.isArray(settings.bannedWords) ? settings.bannedWords : []
  const words = Array.from(new Set([
    ...configured.map((word) => String(word).trim()).filter(Boolean),
    ...SUPERSTITION_BANNED_WORDS
  ]))
  const normalizedTitle = String(title ?? '').toLocaleLowerCase()
  return words.find((word) => normalizedTitle.includes(word.toLocaleLowerCase())) ?? ''
}

const DEFAULTS = {
  candidateLimit: 5,
  candidatePoolTarget: 300,
  candidatePoolMode: 'total' as 'total' | 'quota',
  candidatePoolQuotas: [] as CandidatePoolQuotaRule[],
  candidateCollectorAccountIds: [] as number[],
  candidateCollectorShareLimit: 60,
  commissionRateRule: 'minimum' as const,
  selectionMode: 'general' as 'general' | 'category',
  categoryMode: 'auto' as 'auto' | 'manual',
  categorySelection: { level1: [] as string[], level2: [] as string[], level3: [] as string[] },
  excludedCategorySelection: { level1: [] as string[], level2: [] as string[], level3: [] as string[] },
  filters: { delivery: {} as Record<string, unknown>, product: {} as Record<string, unknown>, features: [] as string[] },
  poolPriority: ['流量扶持', '小二严选', '低价好货', '福袋奖品'],
  poolFallback: true,
  sources: { hotSpotEnabled: true, allianceRankEnabled: true, selectionSquareEnabled: true, rankBoard: '爆款榜' as SelectionFilterSettings['sources']['rankBoard'], rankPeriod: '昨日' as SelectionFilterSettings['sources']['rankPeriod'], rankCarrier: '不限载体' as SelectionFilterSettings['sources']['rankCarrier'], rankPriceRange: '不限' as SelectionFilterSettings['sources']['rankPriceRange'], rankCategoryPath: [] as string[], hotSpotMinExposure: null as number | null, hotSpotMinRelatedProducts: null as number | null, priority: ['hotSpot', 'allianceRank'] as Array<'hotSpot' | 'allianceRank'> },
  thresholds: { salesAmount: null as number | null, salesCount: null as number | null, conversionRate: null as number | null, views: null as number | null, commissionRate: null as number | null, commissionRateMax: null as number | null, experienceScore: null as number | null },
  trendPreference: '上升优先',
  bannedWords: [...DEFAULT_BANNED_WORDS],
  bannedWordsSeedVersion: 2,
  execution: { publishMode: '自动', pinTime: '', randomIntervalMin: 1, randomIntervalMax: 5 },
  quota: { perProductVideos: 10, perAccountVideos: 50 }
}

const busy = ref(false)
const commissionRuleMigrationRequired = ref(false)
const error = ref('')
const notice = ref('')
const selectionInitialized = ref(false)
const selectionUiDataReady = ref(false)
let selectionUiDataPromise: Promise<void> | null = null
const dailySelectionSchedule = reactive({
  enabled: false,
  time: '09:00',
  launchAtLogin: false,
  canLaunchAtLogin: false,
  saving: false
})
let savedDailySelectionScheduleEnabled = false
const handledScheduledStartDates = new Set<string>()
const scheduledRetryWaiting = ref(false)
let automaticScheduledStartActive = false
let activeScheduledStartDate: string | null = null
let queuedScheduledStart: SelectionScheduleDue | null = null
const SCHEDULED_RETRY_BASE_DELAY_MS = 30_000
const SCHEDULED_RETRY_MAX_DELAY_MS = 5 * 60_000
const runLogWarning = ref('')
const selectionErrorPresentation = computed(() => toUserSelectionError(error.value))
const selectionNoticePresentation = computed(() => toUserSelectionError(notice.value))
const selectionProgressPresentation = computed(() =>
  toUserSelectionError(selectionProgress.value?.message ?? '')
)
const selectionCooldownArmed = ref(false)
const selectionCooldownRemaining = ref(0)
let selectionCooldownTimer: number | null = null
let selectionCooldownDeadline: number | null = null
let selectionAutoResumeTimer: number | null = null
let selectionProgressFlushTimer: number | null = null
let pendingSelectionProgressUpdate: (() => void) | null = null
let selectionViewUnmounted = false
let stopSelectionCooldownExpired: (() => void) | undefined
let sessionSelectionBatchId: string | null = null
let automaticResumeBatchId: string | null = null
let automaticResumeAccountId: number | null = null
let candidatePoolResumeTimer: number | null = null
let automaticPoolResumeBatchId: string | null = null
let selectionRefillTimer: number | null = null
let automaticRefillBatchId: string | null = null
let automaticRefillAccountId: number | null = null
const autoResumeAccountId = ref<number | null>(null)
interface CooldownAutoResumeIntent {
  batchId: string
  accountId: number
  deadline: number
  retryAt?: number
  awaitingExpiryAck?: boolean
  attempts: number
  phase: 'pending' | 'starting' | 'blocked'
}
const cooldownAutoResumeIntent = ref<CooldownAutoResumeIntent | null>(null)
let completedCooldownAutoResume: { batchId: string; accountId: number; deadline: number } | null = null
const MAX_COOLDOWN_AUTO_RESUME_START_RETRIES = 3
interface SelectionProgressState {
  state: 'running' | 'finished' | 'failed'
  mode: 'batch' | 'preview'
  accountId: number | null
  accountName: string
  accountIndex: number
  accountTotal: number
  completedAccounts: number
  stage: string
  message: string
  stepIndex?: number | null
  stepTotal?: number | null
  stepUnit?: string
  itemIndex: number | null
  itemTotal: number | null
  percent: number | null
  indeterminate?: boolean
  resultSummary?: string
}
const selectionProgress = ref<SelectionProgressState | null>(null)
interface CandidatePoolProgressState {
  pendingListRows?: PendingListRow[]
  batchId: string
  count: number | null
  target: number
  status: 'collecting' | 'ready'
  mode: 'total' | 'quota'
  sourceCounts: Record<string, number>
  sourceEnabled?: Record<string, boolean>
  quotaRules: CandidatePoolQuotaRule[]
  quotaProgress: NonNullable<BatchCandidatePool['quotaProgress']>
  quotaTransfers: NonNullable<BatchCandidatePool['quotaTransfers']>
}
const candidatePoolProgress = ref<CandidatePoolProgressState | null>(null)
const batchProgressPhase = ref<'pool' | 'account'>('pool')
const selectionWorkflowMode = ref<'pool' | 'selection'>('selection')
const candidatePoolNextReadAt = ref<number | null>(null)
const candidatePoolResumeStatus = ref('')
const CANDIDATE_POOL_READ_INTERVAL_MS = 10_000
let candidatePoolLastReadFinishedAt = 0
const liveAccountCheckpoints = ref<Record<number, ReturnType<typeof summarizeAccountCheckpoint>>>({})
// 仅用于本轮即时展示，不写回业务检查点；按批次、账号、商品去重。
const liveCartReceipts = ref<Record<string, string[]>>({})

function recordLiveCartReceipt(event: { accountId: number; stage: string; productId?: string }): void {
  const current = selectionProgress.value
  const batchId = activeSelectionRunBatchId.value
  if (event.stage !== '加车回读已确认' || !/^\d{8,20}$/.test(event.productId ?? '') ||
      !batchId || recoveryBatch.value?.batchId !== batchId || current?.state !== 'running' ||
      current.mode !== 'batch' || current.accountId !== event.accountId) return
  const key = `${batchId}:${event.accountId}`
  liveCartReceipts.value[key] = [...new Set([...(liveCartReceipts.value[key] ?? []), event.productId!])]
}

function liveConsumerStage(stage: string): string {
  if (selectionProgress.value?.mode !== 'batch' || batchProgressPhase.value !== 'account' ||
      !candidatePoolProgress.value) return stage
  if (stage === '应用当前类目及商品筛选' || stage === '核对当前账号来源列表') {
    return '定位候选池商品，核对当前账号条件并准备加车'
  }
  return stage
}
const livePublicationBatchId = ref<string | null>(null)
const manualPauseRequested = ref(false)
const manualPauseSaving = ref(false)
const activeSelectionRunBatchId = ref<string | null>(null)
let manualPauseWritePromise: Promise<void> | null = null
let stopSelectionProgress: (() => void) | undefined
let stopAutoPublishProgress: (() => void) | undefined
let activeAutoPublishQueueId: number | null = null

interface SelectionWorkflowStep {
  key: string
  label: string
  weight: number
}

const LEGACY_BATCH_SELECTION_WORKFLOW: SelectionWorkflowStep[] = [
  { key: 'preflight', label: '检查账号、浏览器与登录状态', weight: 8 },
  { key: 'collect', label: '采集百应当前可见商品', weight: 20 },
  { key: 'quota_check', label: '检查账号剩余商品配额', weight: 5 },
  { key: 'filter', label: '统一筛选、评分、类目推荐与 ID 去重', weight: 12 },
  { key: 'cart', label: '逐个核验候选并加入选品车', weight: 20 },
  { key: 'quota_record', label: '登记商品配额', weight: 3 },
  { key: 'video', label: '处理详情图并生成视频', weight: 20 },
  { key: 'queue', label: '写入发布队列（全自动时继续发布）', weight: 12 }
]

const SHARED_POOL_ACCOUNT_WORKFLOW: SelectionWorkflowStep[] = [
  { key: 'account_check', label: '检查当前账号与商品配额', weight: 10 },
  { key: 'allocate', label: '从共享候选池分配商品 ID', weight: 10 },
  { key: 'cart', label: '按精确商品 ID 核验并加车', weight: 40 },
  { key: 'quota_record', label: '登记商品配额', weight: 5 },
  { key: 'video', label: '处理详情图并生成视频', weight: 20 },
  { key: 'queue', label: '写入队列或自动发布并读取回执', weight: 15 }
]

const BATCH_FALLBACK_CANDIDATE_LIMIT = 50

const PREVIEW_SELECTION_WORKFLOW: SelectionWorkflowStep[] = [
  { key: 'preflight', label: '检查账号设置与本机目录', weight: 15 },
  { key: 'collect', label: '采集百应当前可见商品', weight: 60 },
  { key: 'filter', label: '统一筛选、商品 ID 去重与类目推荐', weight: 20 },
  { key: 'result', label: '整理并显示候选预览', weight: 5 }
]

function poolSourceCounts(rows: SelectionCandidate[]): Record<string, number> {
  const counts: Record<string, number> = {}
  for (const row of rows) {
    const source = row.sourceKey || 'unknown'
    counts[source] = (counts[source] ?? 0) + 1
  }
  return counts
}

function hasStartedSelectionConsumer(batch: SelectionRecoveryBatch): boolean {
  return batch.accounts.some((account) => account.sourcePoolState?.batchPoolAdmitted === true ||
    account.state === 'completed' ||
    (account.completed ?? []).some((item) =>
      item.cartAttempted === true || item.cartAdded === true || Boolean(item.publishQueueTaskId)))
}

// 两种画幅各有 300 秒的单次上限和一次重试，另留 1 分钟给引擎启动和收尾。
const DETAIL_VIDEO_ENGINE_TIMEOUT_MS = 21 * 60_000
const RETRYABLE_DETAIL_VIDEO_TIMEOUT = /；图转视频失败：(Command '\[[^\r\n]*ffmpeg(?:\.exe)?['"][^\r\n]* timed out after 300 seconds|(?:9:16|1:1) 视频第 2 次转码超过 300 秒，已用完一次重试。[\s\S]*)$/i

function hasRetryableDetailVideoTimeout(item: Record<string, unknown>): boolean {
  return item.cartAdded === true && item.skipped !== true && item.videoProcessingFailed === true &&
    /^\d{8,20}$/.test(String(item.productId ?? '')) &&
    typeof item.video9x16 !== 'string' && !item.publishQueueTaskId &&
    item.publishQueueStatus !== 'published' && item.publishQueueUnknown !== true && !item.publishQueueError &&
    typeof item.outputDir === 'string' && Boolean(item.outputDir.trim()) &&
    Array.isArray(item.imagePaths) && item.imagePaths.some((path) => typeof path === 'string' && path.trim()) &&
    RETRYABLE_DETAIL_VIDEO_TIMEOUT.test(String(item.status ?? ''))
}

function hasBatchVideoToPrepare(item: Record<string, unknown>): boolean {
  return hasRetryableDetailVideoTimeout(item) ||
    (item.cartAdded === true && item.skipped !== true && !item.publishQueueTaskId &&
      item.publishQueueUnknown !== true && item.publishPermanentFailure !== true &&
      item.publishQueueStatus !== 'published' && item.videoProcessingFailed !== true)
}

function summarizeAccountCheckpoint(account: SelectionRecoveryAccount) {
  const cartProducts = new Set<string>()
  const preparedProducts = new Set<string>()
  const publishedProducts = new Set<string>()
  for (const item of account.completed ?? []) {
    const productId = String(item.productId ?? '').trim()
    if (!productId || item.cartAdded !== true) continue
    cartProducts.add(productId)
    if (item.skipped === true) continue
    if (item.videoProcessingFailed !== true && typeof item.video9x16 === 'string' && item.video9x16.trim()) {
      preparedProducts.add(productId)
    }
    if (item.publishQueueStatus === 'published') publishedProducts.add(productId)
  }
  return {
    batchId: account.batchId,
    updatedAt: account.updatedAt ?? '',
    state: account.state,
    admitted: account.sourcePoolState?.batchPoolAdmitted === true,
    firstPassFinished: account.state === 'completed' || account.sourcePoolState?.firstSelectionPassFinished === true,
    cart: cartProducts.size,
    prepared: preparedProducts.size,
    published: publishedProducts.size
  }
}

const batchStageProgress = computed(() => {
  const batch = recoveryBatch.value
  if (!batch || selectionProgress.value?.mode === 'preview' ||
      (selectionProgress.value?.state === 'running' && activeSelectionRunBatchId.value !== batch.batchId)) return null
  const settings = batch.payload.settingsSnapshot as Record<string, unknown> | undefined
  const contexts = batch.payload.accountContexts as Record<string, AccountRunContext> | undefined
  const enabledAccountIds = new Set(accounts.value.filter((account) => account.status === 'active').map((account) => account.id))
  const tasks = batch.accounts.map((account) => {
    const live = liveAccountCheckpoints.value[account.accountId]
    const latestAcknowledgment = live?.batchId === batch.batchId &&
      (activeSelectionRunBatchId.value === batch.batchId || live.updatedAt > (account.updatedAt ?? ''))
    const checkpoint = latestAcknowledgment ? live : summarizeAccountCheckpoint(account)
    const savedLimit = Number(contexts?.[String(account.accountId)]?.settings?.candidateLimit ?? settings?.candidateLimit)
    const target = Number.isFinite(savedLimit) ? Math.max(1, Math.min(10, savedLimit)) : DEFAULTS.candidateLimit
    return {
      id: account.accountId,
      name: account.accountName,
      target,
      ...checkpoint,
      liveStage: selectionProgress.value?.state === 'running' && activeSelectionRunBatchId.value === batch.batchId &&
        selectionProgress.value.accountId === account.accountId ? selectionProgress.value.stage : '',
      cart: Math.max(checkpoint.cart, new Set([
        ...(account.completed ?? []).filter((item) => item.cartAdded === true).map((item) => String(item.productId)),
        ...(liveCartReceipts.value[`${batch.batchId}:${account.accountId}`] ?? [])
      ]).size)
    }
  })
  if (!tasks.length) return null
  const admitted = tasks.some((task) => task.admitted)
  const usesPool = Array.isArray(settings?.candidateCollectorAccountIds) && settings.candidateCollectorAccountIds.length > 0
  const started = !usesPool || admitted || hasStartedSelectionConsumer(batch)
  const finished = tasks.filter((task) => task.firstPassFinished).length
  const enabledTasks = tasks.filter((task) => enabledAccountIds.has(task.id))
  const firstPassFinished = enabledTasks.length > 0 && enabledTasks.every((task) => task.firstPassFinished)
  const paused = batchIsManuallyPaused(batch)
  const running = selectionProgress.value?.state === 'running' && activeSelectionRunBatchId.value === batch.batchId
  const publishing = livePublicationBatchId.value === batch.batchId && running
  const done = !['in_progress', 'needs_retry'].includes(batch.state)
  const published = tasks.reduce((total, task) => total + task.published, 0)
  const target = tasks.reduce((total, task) => total + task.target, 0)
  const publicationStatus = publishing ? '发布中' : published >= target ? '已达发布目标' :
    done ? '本批已结束' : paused ? '已暂停' : firstPassFinished ? '首轮结束，发布待推进' : '等待全批首轮选品结束'
  return { tasks, admitted, started, finished, paused, running, publishing, done, published, target, publicationStatus }
})

function showSavedPoolCheckpoint(batch: SelectionRecoveryBatch): void {
  const settings = batch.payload.settingsSnapshot as Record<string, unknown> | undefined
  const collectors = settings?.candidateCollectorAccountIds
  if (!Array.isArray(collectors) || !collectors.length) {
    candidatePoolProgress.value = null
    return
  }
  const target = Number(settings?.candidatePoolTarget)
  const pool = batch.payload.candidatePool as BatchCandidatePool | undefined
  const validPool = pool && Array.isArray(pool.rows) && pool.target === target &&
    pool.filterFingerprint === batchCandidatePoolFingerprint(settings ?? {}) &&
    pool.collectorAccountIds?.join(',') === collectors.map(Number).join(',') ? pool : undefined
  const sourceSettings = settings?.sources && typeof settings.sources === 'object'
    ? settings.sources as Record<string, unknown> : {}
  const validRows = validPool ? eligibleBatchPoolRows(validPool) : []
  candidatePoolProgress.value = {
    batchId: batch.batchId,
    count: validPool ? validRows.length : null,
    pendingListRows: validPool?.pendingListRows,
    target: Number.isInteger(target) && target > 0 ? target : 0,
    status: validPool?.status ?? 'collecting',
    mode: settings?.candidatePoolMode === 'quota' ? 'quota' : 'total',
    sourceCounts: validPool ? poolSourceCounts(validRows) : {},
    sourceEnabled: Object.fromEntries(['hotSpot', 'allianceRank', 'selectionSquare'].map((key) => [
      key, sourceSettings[`${key}Enabled`] !== false
    ])),
    quotaRules: validPool?.quotaRules ?? [],
    quotaProgress: (validPool?.quotaProgress ?? []).map((item) => {
      const collected = validRows.filter((row) => row.quotaRuleId === item.ruleId).length
      return { ...item, collected, deficit: Math.max(0, (item.effectiveTarget ?? item.target) - collected) }
    }),
    quotaTransfers: validPool?.quotaTransfers ?? []
  }
}

function showConfirmedPoolSave(batchId: string, target: number, mode: 'total' | 'quota',
                               status: 'collecting' | 'ready', rows: SelectionCandidate[],
                               rules: CandidatePoolQuotaRule[] = [],
                               transfers: NonNullable<BatchCandidatePool['quotaTransfers']> = [],
                               pendingListRows: PendingListRow[] = []): void {
  const effectiveTargets = new Map(rules.map((rule) => [rule.id, rule.target]))
  for (const transfer of transfers) {
    effectiveTargets.set(transfer.fromRuleId, (effectiveTargets.get(transfer.fromRuleId) ?? 0) - transfer.count)
    effectiveTargets.set(transfer.toRuleId, (effectiveTargets.get(transfer.toRuleId) ?? 0) + transfer.count)
  }
  const counts = new Map(rules.map((rule) => [rule.id, 0]))
  for (const row of rows) if (row.quotaRuleId && counts.has(row.quotaRuleId)) {
    counts.set(row.quotaRuleId, (counts.get(row.quotaRuleId) ?? 0) + 1)
  }
  candidatePoolProgress.value = {
    batchId, count: rows.length, target, status, mode, pendingListRows,
    sourceCounts: poolSourceCounts(rows), quotaRules: rules,
    quotaProgress: rules.map((rule) => {
      const effectiveTarget = effectiveTargets.get(rule.id) ?? rule.target
      const collected = counts.get(rule.id) ?? 0
      return {
        ruleId: rule.id, collected, target: rule.target, effectiveTarget,
        transferredIn: transfers.filter((item) => item.toRuleId === rule.id).reduce((sum, item) => sum + item.count, 0),
        transferredOut: transfers.filter((item) => item.fromRuleId === rule.id).reduce((sum, item) => sum + item.count, 0),
        deficit: Math.max(0, effectiveTarget - collected)
      }
    }),
    quotaTransfers: transfers
  }
}

const showCandidatePoolProgress = computed(() => {
  const progress = selectionProgress.value
  if (progress?.mode === 'preview') return false
  if (progress?.mode === 'batch') return batchProgressPhase.value === 'pool' || candidatePoolProgress.value !== null
  return candidatePoolProgress.value !== null && candidatePoolProgress.value.batchId === recoveryBatch.value?.batchId
})
const candidatePoolProgressPercent = computed(() => {
  const pool = candidatePoolProgress.value
  return pool?.count !== null && pool?.count !== undefined && pool.target > 0
    ? Math.max(0, Math.min(100, Math.floor(pool.count * 100 / pool.target))) : null
})
const candidatePoolStartGate = computed(() => {
  const pool = candidatePoolProgress.value
  if (!pool || pool.target <= 0) return null
  const threshold = Math.ceil(pool.target * CANDIDATE_POOL_START_PERCENT / 100)
  return { threshold, remaining: pool.count === null ? null : Math.max(0, threshold - pool.count) }
})
const candidatePoolSourceProgress = computed(() => {
  const pool = candidatePoolProgress.value
  if (!pool) return []
  const sources = ['hotSpot', 'allianceRank', 'selectionSquare']
  return sources.map((key) => ({
    key, label: localPoolSourceLabels[key] ?? key,
    collected: pool.sourceCounts[key] ?? 0,
    enabled: pool.sourceEnabled?.[key] !== false,
    target: pool.mode === 'quota'
      ? pool.quotaProgress.filter((item) => pool.quotaRules.find((rule) => rule.id === item.ruleId)?.sourceKey === key)
        .reduce((sum, item) => sum + (item.effectiveTarget ?? item.target), 0) : null
  }))
})
function candidatePoolProgressRuleLabel(ruleId: string): string {
  const rule = candidatePoolProgress.value?.quotaRules.find((item) => item.id === ruleId)
  return rule ? formatQuotaRule(rule) : ruleId
}

function workflowIndexForStage(stageValue: string, mode: SelectionProgressState['mode'], sharedPool: boolean): number {
  const stage = stageValue.replace(/^(失败于：|账号处理失败：)/, '').trim()
  if (mode === 'preview') {
    if (/candidate_fetch/.test(stage)) return 1
    if (/候选预览完成|预览结果/.test(stage)) return 3
    if (/评分|去重|筛选与互斥|类目推荐|推荐类目|统一分配/.test(stage)) return 2
    if (/准备候选预览|准备账号选品任务|检查账号设置|读取账号设置/.test(stage)) return 0
    if (/采集|候选|百应筛选|热点|联盟|榜单|来源|列表/.test(stage)) return 1
    return 0
  }
  if (sharedPool) {
    if (/video_pending|详情图|图转视频|生成视频|视频生成|恢复详情图/.test(stage)) return 4
    if (/发布|投稿|队列|上传视频|创作者中心|封面|关联百应|发布选项/.test(stage)) return 5
    if (/quota_cart|登记加车配额|记录(?:加车|商品|选品车)?配额|配额记录/.test(stage)) return 3
    if (/cart_pending|加车|核验并处理|处理选中商品|选中商品处理结果|商品数据分析|选品车|候选商品处理/.test(stage)) return 2
    if (/quota_check|账号配额预检|每日配额|剩余配额|账号配额|登录|账号资源校验/.test(stage)) return 0
    if (/candidate_fetch|candidate_refilling|评分|筛选|类目推荐|互斥|候选|准备账号选品任务|账号选品执行中|开始顺序处理账号|等待账号执行/.test(stage)) return 1
    if (/完成|处理结束/.test(stage)) return SHARED_POOL_ACCOUNT_WORKFLOW.length - 1
    return 0
  }
  if (/video_pending/.test(stage)) return 6
  if (/cart_pending/.test(stage)) return 4
  if (/quota_cart/.test(stage)) return 5
  if (/quota_check/.test(stage)) return 2
  if (/candidate_fetch/.test(stage)) return 1
  if (/准备选品批次|读取启用账号|检查百应与创作者中心登录态|复核登录状态|账号资源校验|登录状态预检/.test(stage)) return 0
  if (/详情图|图转视频|生成视频|视频生成|恢复详情图/.test(stage)) return 6
  if (/发布|投稿|队列|上传视频|创作者中心|封面|关联百应|发布选项/.test(stage)) return 7
  if (/登记加车配额|记录(?:加车|商品|选品车)?配额|配额记录/.test(stage)) return 5
  if (/加车|核验并处理|处理选中商品|商品数据分析|选品车|候选商品处理/.test(stage)) return 4
  if (/评分|筛选与互斥|类目推荐|推荐类目|互斥分配|候选分配|ID 去重|ID去重|选品登记|保存选品批次|候选计划已就绪|候选统一/.test(stage)) return 3
  if (/统一采集|百应筛选|获取候选|候选预览|查询百应候选|应用选品条件|material_list|来源|热点|联盟|榜单|商品列表/.test(stage)) return 1
  if (/账号配额预检/.test(stage)) return 0
  if (/每日配额|剩余配额|账号配额|quota_check/.test(stage)) return 2
  // 批次候选计划已在账号执行前统一采集；账号执行入口的准备/配额检查属于候选整理阶段。
  if (/准备账号选品任务|账号选品执行中|开始顺序处理账号|等待账号执行/.test(stage)) return 3
  if (/完成|处理结束/.test(stage)) return LEGACY_BATCH_SELECTION_WORKFLOW.length - 1
  return 0
}

const selectionWorkflowSteps = computed(() => {
  const progress = selectionProgress.value
  return progress?.mode === 'preview' ? PREVIEW_SELECTION_WORKFLOW
    : candidatePoolProgress.value ? SHARED_POOL_ACCOUNT_WORKFLOW : LEGACY_BATCH_SELECTION_WORKFLOW
})

const selectionWorkflowStageIndex = computed(() => {
  const progress = selectionProgress.value
  if (!progress) return 0
  return workflowIndexForStage(progress.stage, progress.mode, candidatePoolProgress.value !== null)
})

const selectionWorkflowStagePercent = computed(() => {
  const progress = selectionProgress.value
  if (!progress) return null
  if (typeof progress.percent === 'number' && Number.isFinite(progress.percent)) {
    return Math.max(0, Math.min(100, Math.round(progress.percent)))
  }
  if (progress.itemTotal !== null && progress.itemTotal > 0 && progress.itemIndex !== null) {
    const completedItems = Math.max(0, Math.min(progress.itemTotal, progress.itemIndex - 1))
    return Math.floor(completedItems * 100 / progress.itemTotal)
  }
  if (typeof progress.stepTotal === 'number' && progress.stepTotal > 0 && typeof progress.stepIndex === 'number') {
    return Math.floor(Math.max(0, Math.min(progress.stepTotal, progress.stepIndex)) * 100 / progress.stepTotal)
  }
  return null
})

const selectionWorkflowPercent = computed(() => {
  const progress = selectionProgress.value
  if (!progress) return 0
  if (progress.state === 'finished' && progress.percent === 100) return 100
  if (progress.mode === 'batch' && candidatePoolProgress.value && progress.accountId === null) return null
  const steps = selectionWorkflowSteps.value
  const stageIndex = Math.max(0, Math.min(steps.length - 1, selectionWorkflowStageIndex.value))
  const priorWeight = steps.slice(0, stageIndex).reduce((sum, step) => sum + step.weight, 0)
  const stageWeight = steps[stageIndex]?.weight ?? 0
  const stagePercent = selectionWorkflowStagePercent.value ?? 0

  const videoIndex = candidatePoolProgress.value ? 4 : 6
  if (progress.mode === 'batch' && stageIndex >= videoIndex) {
    // 视频与队列按商品串行处理；商品序号参与计算，避免每处理下一个商品时总进度倒退。
    const itemTotal = Math.max(1, progress.itemTotal ?? 1)
    const itemIndex = Math.max(1, Math.min(itemTotal, progress.itemIndex ?? 1))
    const itemPhase = stageIndex === videoIndex
      ? 0.7 * stagePercent / 100
      : 0.7 + 0.3 * stagePercent / 100
    const completedBeforeProducts = steps.slice(0, videoIndex).reduce((sum, step) => sum + step.weight, 0)
    const productPhaseWeight = 100 - completedBeforeProducts
    return Math.max(0, Math.min(100, Math.round(
      completedBeforeProducts + productPhaseWeight * ((itemIndex - 1 + itemPhase) / itemTotal)
    )))
  }
  return Math.max(0, Math.min(100, Math.round(priorWeight + stageWeight * stagePercent / 100)))
})

const selectionWorkflowStepStates = computed(() => selectionWorkflowSteps.value.map((step, index) => {
  const progress = selectionProgress.value
  const currentIndex = selectionWorkflowStageIndex.value
  const isFullyFinished = progress?.state === 'finished' && progress.percent === 100
  const status = isFullyFinished || index < currentIndex
    ? 'completed'
    : index === currentIndex
      ? progress?.state === 'failed' || /失败/.test(progress?.stage ?? '') ? 'failed' : progress?.state === 'finished' ? 'ended' : 'running'
      : 'pending'
  const statusText = status === 'completed' ? '已完成'
    : status === 'running' ? '进行中'
      : status === 'failed' ? '失败'
        : status === 'ended' ? '本轮结束'
          : '待开始'
  return { ...step, status, statusText }
}))

function armSelectionCooldown(seconds: number, deadlineOverride?: number): void {
  selectionCooldownArmed.value = true
  selectionCooldownRemaining.value = Math.max(0, Math.ceil(seconds))
  if (selectionCooldownTimer !== null) window.clearInterval(selectionCooldownTimer)
  selectionCooldownTimer = null
  selectionCooldownDeadline = deadlineOverride ?? Date.now() + selectionCooldownRemaining.value * 1000
  const deadline = selectionCooldownDeadline
  const batchId = recoveryBatch.value?.batchId
  if (batchId && batchId === sessionSelectionBatchId && !props.dialogOnly) {
    void window.api.selectionCooldown.schedule({ batchId, deadline }).then((result) => {
      void window.api.selectionCooldown.trace({
        batchId,
        stage: 'renderer_deadline_schedule_result',
        details: { ok: result.ok, deadline }
      }).catch(() => undefined)
      if (!result.ok) notifyGlobal(result.error ?? '冷却自动续选计时未能启动。', 'error')
    }).catch((cause) => {
      notifyGlobal('冷却自动续选计时服务暂不可用：' + String(cause instanceof Error ? cause.message : cause), 'error')
    })
  }
  selectionCooldownRemaining.value = Math.max(0, Math.ceil((deadline - Date.now()) / 1000))
  if (selectionCooldownRemaining.value <= 0) {
    selectionCooldownRemaining.value = 0
    return
  }
  syncSelectionCooldownTicker()
}

function refreshCooldownFromDeadline(): void {
  if (!selectionCooldownArmed.value || selectionCooldownDeadline === null) return
  const remaining = Math.max(0, Math.ceil((selectionCooldownDeadline - Date.now()) / 1000))
  if (selectionCooldownRemaining.value !== remaining) selectionCooldownRemaining.value = remaining
  if (selectionCooldownRemaining.value === 0 && selectionCooldownTimer !== null) {
    window.clearInterval(selectionCooldownTimer)
    selectionCooldownTimer = null
  }
}

function stopSelectionCooldownTicker(): void {
  if (selectionCooldownTimer !== null) window.clearInterval(selectionCooldownTimer)
  selectionCooldownTimer = null
}

function syncSelectionCooldownTicker(): void {
  stopSelectionCooldownTicker()
  refreshCooldownFromDeadline()
  if (!props.active || document.visibilityState === 'hidden' || !selectionCooldownArmed.value ||
      selectionCooldownDeadline === null || selectionCooldownRemaining.value <= 0) return
  // 倒计时只用于展示；主进程负责到期续选。降低无关页面的 Vue 重渲染频率，避免长设置页滚动掉帧。
  selectionCooldownTimer = window.setInterval(refreshCooldownFromDeadline, 5000)
}

function handleSelectionViewVisibilityChange(): void {
  if (document.visibilityState === 'visible' && props.active) {
    syncSelectionCooldownTicker()
    flushSelectionProgressUpdate()
  } else {
    stopSelectionCooldownTicker()
    if (selectionProgressFlushTimer !== null) window.clearTimeout(selectionProgressFlushTimer)
    selectionProgressFlushTimer = null
  }
}

watch(() => props.active, handleSelectionViewVisibilityChange)

function traceSelectionCooldown(
  stage: string,
  batchId: string,
  details: Record<string, unknown> = {}
): void {
  void window.api.selectionCooldown.trace({ batchId, stage, details }).catch(() => undefined)
}

function acknowledgeSelectionCooldownEvent(
  event: { batchId: string; deadline: number },
  resumeQueued = false
): void {
  void window.api.selectionCooldown.acknowledge({
    batchId: event.batchId, deadline: event.deadline, resumeQueued
  }).catch(() => undefined)
}

function onSelectionCooldownExpired(event: { batchId: string; deadline: number; sendCount: number }): void {
  if (props.dialogOnly || event.batchId !== sessionSelectionBatchId || manualPausePending()) {
    acknowledgeSelectionCooldownEvent(event)
    return
  }
  if (event.batchId !== recoveryBatch.value?.batchId) {
    traceSelectionCooldown('renderer_expiry_event_ignored', event.batchId, {
      reason: 'batch_id_mismatch', currentBatchId: recoveryBatch.value?.batchId ?? null,
      deadline: event.deadline, sendCount: event.sendCount
    })
    acknowledgeSelectionCooldownEvent(event)
    return
  }
  const refillAccount = recoveryBatch.value?.accounts.find((account) =>
    account.state === 'needs_retry' &&
    Date.parse(account.sourcePoolState?.refillRetryAt ?? '') === event.deadline)
  if (refillAccount) {
    scheduleSelectionRefill(recoveryBatch.value)
    acknowledgeSelectionCooldownEvent(event, true)
    return
  }
  if (completedCooldownAutoResume?.batchId === event.batchId &&
    completedCooldownAutoResume.deadline === event.deadline) {
    traceSelectionCooldown('renderer_expiry_after_resume', event.batchId, {
      accountId: completedCooldownAutoResume.accountId, deadline: event.deadline,
      sendCount: event.sendCount, resumeAlreadyStarted: true
    })
    acknowledgeSelectionCooldownEvent(event)
    return
  }
  const expectedDeadline = selectionCooldownDeadline ?? cooldownAutoResumeIntent.value?.deadline ?? null
  if (expectedDeadline !== null && event.deadline !== expectedDeadline) {
    traceSelectionCooldown('renderer_expiry_event_ignored', event.batchId, {
      reason: 'deadline_mismatch', expectedDeadline,
      receivedDeadline: event.deadline, sendCount: event.sendCount
    })
    acknowledgeSelectionCooldownEvent(event)
    return
  }
  refreshCooldownFromDeadline()
  selectionCooldownRemaining.value = Math.max(0, Math.ceil((event.deadline - Date.now()) / 1000))
  if (selectionCooldownRemaining.value > 0) {
    // 系统时钟若在排程期间向前回拨，以原 deadline 重新交给主进程等待。
    traceSelectionCooldown('renderer_expiry_before_local_deadline', event.batchId, {
      deadline: event.deadline, localDeadline: selectionCooldownDeadline,
      remainingSeconds: selectionCooldownRemaining.value
    })
    void window.api.selectionCooldown.schedule({ batchId: event.batchId, deadline: event.deadline }).catch((cause) => {
      notifyGlobal('冷却自动续选计时服务暂不可用：' + String(cause instanceof Error ? cause.message : cause), 'error')
    })
    return
  }
  selectionCooldownRemaining.value = 0
  const state = currentAutoResumeState()
  let intent = cooldownAutoResumeIntent.value
  if (!intent && state.batchState === 'needs_retry' && state.rateLimitedAccountId !== null &&
    state.pendingAccountIds.includes(state.rateLimitedAccountId)) {
    const limitedAccount = recoveryBatch.value?.accounts.find((account) =>
      account.accountId === state.rateLimitedAccountId && account.state === 'needs_retry' &&
      isBaiyingCooldownClassification(toUserSelectionError(account.error).classification)
    )
    if (limitedAccount) {
      intent = {
        batchId: event.batchId, accountId: limitedAccount.accountId,
        deadline: event.deadline, attempts: 0, phase: 'pending'
      }
      cooldownAutoResumeIntent.value = intent
    }
  }
  const decision = intent
    ? evaluateSelectionCooldownResume({
      intent, batchId: recoveryBatch.value?.batchId,
      pendingAccountIds: state.pendingAccountIds,
      busy: state.busy, now: Date.now()
    })
    : null
  if (event.sendCount === 1) {
    traceSelectionCooldown('renderer_expiry_event_received', event.batchId, {
      deadline: event.deadline, sendCount: event.sendCount,
      cooldownArmed: state.cooldownArmed, cooldownRemaining: state.cooldownRemaining,
      busy: state.busy, batchState: state.batchState ?? null,
      rateLimitedAccountId: state.rateLimitedAccountId,
      pendingAccountIds: [...state.pendingAccountIds], eligible: decision === 'start',
      resumeIntentDecision: decision
    })
  }
  if (decision === 'already_starting') {
    traceSelectionCooldown('renderer_auto_resume_already_starting', event.batchId, {
      accountId: intent?.accountId ?? null, pendingAccountIds: [...state.pendingAccountIds]
    })
    acknowledgeSelectionCooldownEvent(event, true)
    return
  }
  if (decision === 'waiting_for_busy_task') {
    if (intent) cooldownAutoResumeIntent.value = { ...intent, awaitingExpiryAck: true }
    if (event.sendCount === 1) traceSelectionCooldown('renderer_expiry_waiting_for_busy_task', event.batchId, {
      batchState: state.batchState ?? null, rateLimitedAccountId: state.rateLimitedAccountId,
      accountId: intent?.accountId ?? null, intentPreserved: Boolean(intent)
    })
    return
  }
  if (decision === 'waiting_for_deadline') {
    traceSelectionCooldown('renderer_expiry_waiting_for_retry_deadline', event.batchId, {
      accountId: intent?.accountId ?? null, deadline: intent?.deadline ?? event.deadline,
      retryAt: intent?.retryAt ?? null
    })
    void window.api.selectionCooldown.schedule({
      batchId: event.batchId, deadline: Math.max(intent?.deadline ?? event.deadline, intent?.retryAt ?? 0)
    }).catch((cause) => {
      notifyGlobal('冷却自动续选计时服务暂不可用：' + String(cause instanceof Error ? cause.message : cause), 'error')
    })
    return
  }
  if (decision === 'start') {
    const queued = scheduleCooldownAutoResume()
    traceSelectionCooldown('renderer_auto_resume_enqueued', event.batchId, {
      queued, rateLimitedAccountId: intent?.accountId ?? null, pendingAccountIds: [...state.pendingAccountIds],
      resumeIntentDecision: decision
    })
    if (queued) acknowledgeSelectionCooldownEvent(event, true)
    return
  }
  if (decision === 'blocked') {
    traceSelectionCooldown('renderer_auto_resume_blocked', event.batchId, {
      accountId: intent?.accountId ?? null, reason: 'login_or_manual_gate'
    })
    acknowledgeSelectionCooldownEvent(event)
    return
  }
  if (decision === 'stale_batch' || decision === 'stale_account') {
    traceSelectionCooldown('renderer_auto_resume_intent_stale', event.batchId, {
      decision, intentBatchId: intent?.batchId ?? null, intentAccountId: intent?.accountId ?? null,
      currentBatchId: recoveryBatch.value?.batchId ?? null, pendingAccountIds: [...state.pendingAccountIds]
    })
    cooldownAutoResumeIntent.value = null
    acknowledgeSelectionCooldownEvent(event)
    return
  }
  traceSelectionCooldown('renderer_auto_resume_ineligible', event.batchId, {
    cooldownArmed: state.cooldownArmed, cooldownRemaining: state.cooldownRemaining,
    batchState: state.batchState ?? null, rateLimitedAccountId: state.rateLimitedAccountId,
    pendingAccountIds: [...state.pendingAccountIds], resumeIntentDecision: decision
  })
  acknowledgeSelectionCooldownEvent(event)
}

function restoreSelectionCooldown(batch: SelectionRecoveryBatch | null): boolean {
  if (manualPauseRequested.value || batchIsManuallyPaused(batch) || freshPublishRecoveryBlock(batch)) {
    stopManualPauseAutoResume()
    return false
  }
  const limitedAccount = batch?.accounts.find((account) =>
    account.state === 'needs_retry' &&
    !account.sourcePoolState?.refillRound &&
    isBaiyingCooldownClassification(toUserSelectionError(account.error).classification)
  )
  if (!limitedAccount) {
    if (batch?.accounts.some((account) => Number(account.sourcePoolState?.refillRound ?? 0) > 0)) {
      clearAutoResumeTimer()
      if (selectionCooldownTimer !== null) window.clearInterval(selectionCooldownTimer)
      selectionCooldownTimer = null
      selectionCooldownArmed.value = false
      selectionCooldownRemaining.value = 0
      selectionCooldownDeadline = null
      void window.api.selectionCooldown.cancel().catch(() => undefined)
    }
    const intent = cooldownAutoResumeIntent.value
    const stillPending = Boolean(intent && intent.batchId === batch?.batchId &&
      batch?.accounts.some((account) => account.accountId === intent.accountId && account.state !== 'completed'))
    if (stillPending && intent) {
      autoResumeAccountId.value = intent.accountId
      return false
    }
    if (intent?.batchId !== batch?.batchId || intent?.phase !== 'starting') cooldownAutoResumeIntent.value = null
    autoResumeAccountId.value = null
    return false
  }
  const duration = toUserSelectionError(limitedAccount.error).cooldownSeconds ?? 60
  const updatedAt = limitedAccount.updatedAt ? Date.parse(limitedAccount.updatedAt) : Number.NaN
  const deadline = Number.isFinite(updatedAt) ? updatedAt + duration * 1000 : Date.now() + duration * 1000
  if (batch?.batchId !== sessionSelectionBatchId) {
    if (deadline > Date.now()) armSelectionCooldown(Math.ceil((deadline - Date.now()) / 1000), deadline)
    return true
  }
  autoResumeAccountId.value = limitedAccount.accountId
  const currentIntent = cooldownAutoResumeIntent.value
  const sameIntent = Boolean(currentIntent && batch && currentIntent.batchId === batch.batchId &&
    currentIntent.accountId === limitedAccount.accountId)
  const deadlineExtended = sameIntent && deadline > (currentIntent?.deadline ?? 0)
  if (!sameIntent || deadlineExtended) {
    clearAutoResumeTimer()
    cooldownAutoResumeIntent.value = {
      batchId: batch?.batchId ?? '', accountId: limitedAccount.accountId,
      deadline, attempts: 0, phase: 'pending'
    }
    completedCooldownAutoResume = null
    if (deadlineExtended && batch) traceSelectionCooldown('renderer_cooldown_deadline_extended', batch.batchId, {
      accountId: limitedAccount.accountId, previousDeadline: currentIntent?.deadline ?? null, deadline
    })
  }
  if (sameIntent && currentIntent?.phase === 'starting' && !deadlineExtended) return true
  const activeDeadline = sameIntent && !deadlineExtended
    ? Math.max(deadline, currentIntent?.deadline ?? deadline, currentIntent?.retryAt ?? 0) : deadline
  if (!selectionCooldownArmed.value || selectionCooldownDeadline !== activeDeadline) {
    armSelectionCooldown(Math.max(0, Math.ceil((activeDeadline - Date.now()) / 1000)), activeDeadline)
  } else {
    refreshCooldownFromDeadline()
  }
  return true
}

watch(notice, (message) => {
  if (!message) return
  const presentation = toUserSelectionError(message)
  if (isBaiyingCooldownClassification(presentation.classification) && !manualPausePending() &&
      !recoveryBatch.value?.accounts.some((account) => Number(account.sourcePoolState?.refillRound ?? 0) > 0)) {
    if (!restoreSelectionCooldown(recoveryBatch.value)) armSelectionCooldown(presentation.cooldownSeconds ?? 60)
  }
  if (selectionProgress.value?.state !== 'running') notifyGlobal(presentation.userMessage)
})
watch(error, (message) => {
  if (!message) return
  const presentation = toUserSelectionError(message)
  if (isBaiyingCooldownClassification(presentation.classification) && !manualPausePending() &&
      !recoveryBatch.value?.accounts.some((account) => Number(account.sourcePoolState?.refillRound ?? 0) > 0)) {
    if (!restoreSelectionCooldown(recoveryBatch.value)) armSelectionCooldown(presentation.cooldownSeconds ?? 60)
  }
  notifyGlobal(presentation.userMessage, 'error')
})

const recoveryBatch = ref<SelectionRecoveryBatch | null>(null)

interface AccountSelectionLogSummary {
  accountId: number
  accountName: string
  selectionTarget?: number | null
  progress?: { cartCount: number } | null
}

interface AccountSelectionProduct {
  productId: string
  title: string
  origin?: '首轮' | '补位'
  status: '候选待核验' | '已跳过' | '未确认加车' | '已确认加车'
  reason: string
}

const accountSelectionDialog = ref<HTMLDialogElement | null>(null)
const accountSelectionReport = ref<{
  accounts: AccountSelectionLogSummary[]
  logs: SelectionRunLog[]
} | null>(null)
const accountSelectionExpandedId = ref<number | null>(null)
const accountSelectionBatchId = ref('')
const accountSelectionLoading = ref(false)
const accountSelectionError = ref('')
let accountSelectionRequest = 0

const accountSelectionRows = computed(() => {
  const batch = recoveryBatch.value?.batchId === accountSelectionBatchId.value ? recoveryBatch.value : null
  const report = accountSelectionReport.value
  const logs = new Map(report?.logs.map((log) => [log.id, log]))
  for (const log of batch?.runLogs ?? batch?.failureLogs ?? []) logs.set(log.id, log)
  const logsByAccount = new Map<number, SelectionRunLog[]>()
  for (const log of [...logs.values()].sort((left, right) => left.id - right.id)) {
    const items = logsByAccount.get(log.accountId) ?? []
    items.push(log)
    logsByAccount.set(log.accountId, items)
  }
  const summaries = new Map(report?.accounts.map((account) => [account.accountId, account]))
  const snapshots = new Map(batch?.accounts.map((account) => [account.accountId, account]))
  const settings = batch?.payload.settingsSnapshot as Record<string, unknown> | undefined
  const contexts = batch?.payload.accountContexts as Record<string, AccountRunContext> | undefined

  return (batch?.accounts ?? report?.accounts ?? []).map((account) => {
    const summary = summaries.get(account.accountId)
    const snapshot = snapshots.get(account.accountId)
    const savedLimit = contexts?.[String(account.accountId)]?.settings.candidateLimit ?? settings?.candidateLimit
    const target = savedLimit != null && Number.isFinite(Number(savedLimit))
      ? Math.max(1, Math.min(10, Number(savedLimit))) : summary?.selectionTarget ?? null
    const products = new Map<string, AccountSelectionProduct>()
    function product(value: unknown, title: unknown): AccountSelectionProduct | undefined {
      const productId = String(value ?? '').trim()
      if (!/^\d+$/.test(productId)) return undefined
      const row: AccountSelectionProduct = products.get(productId) ?? {
        productId, title: '', status: '候选待核验', reason: ''
      }
      row.title ||= String(title ?? '').trim()
      products.set(productId, row)
      return row
    }

    const selected = new Set(snapshot?.selectedIndexes ?? [])
    for (const candidate of snapshot?.candidates ?? []) {
      if (selected.has(candidate.cardIndex)) product(candidate.productId, candidate.title)
    }
    for (const item of snapshot?.completed ?? []) {
      const row = product(item.productId, item.title)
      if (!row) continue
      row.status = item.cartAdded === true ? '已确认加车' : item.skipped === true ? '已跳过' : '未确认加车'
      row.reason = conciseFailureMessage(item.status || item.error)
    }

    let lastReplacementNotice = ''
    let lastRefillSchedule = ''
    for (const log of logsByAccount.get(account.accountId) ?? []) {
      switch (log.code) {
        case 'INFO_REGISTRY_CANDIDATE_REPLACED':
          lastReplacementNotice = log.message
          break
        case 'INFO_ACCOUNT_REFILL_SCHEDULED':
          lastRefillSchedule = log.message
          break
        case 'INFO_SELECTION_FIRST_PASS_PRODUCT':
        case 'INFO_SELECTION_REFILL_PRODUCT': {
          const row = product(log.productId, log.productTitle)
          if (row) {
            row.origin ??= log.code === 'INFO_SELECTION_REFILL_PRODUCT' ? '补位' : '首轮'
            if (!row.reason) row.reason = log.message
          }
          break
        }
        case 'SUCCESS_PRODUCT_CART_ADDED':
        case 'SUCCESS_HISTORICAL_CART_CONFIRMED': {
          const row = product(log.productId, log.productTitle)
          if (row) {
            row.status = '已确认加车'
            row.reason = log.message
          }
          break
        }
        case 'WARNING_TITLE_BANNED_WORD':
        case 'WARNING_PRODUCT_ANALYSIS_FILTERED':
        case 'WARNING_PRODUCT_SKIPPED':
        case 'WARNING_REGISTRY_CONFLICT':
        case 'INFO_CROSS_ACCOUNT_PRODUCT_SKIPPED':
        case 'CART_NOT_CONFIRMED':
        case 'WARNING_HISTORICAL_CART_PENDING': {
          const row = product(log.productId, log.productTitle)
          if (row && row.status !== '已确认加车') {
            row.status = log.code.startsWith('WARNING_HISTORICAL_CART') || log.code === 'CART_NOT_CONFIRMED'
              ? '未确认加车' : '已跳过'
            row.reason = log.message
          }
          break
        }
      }
    }
    const items = [...products.values()]
    const refill = items.filter((row) => row.origin === '补位')
    const confirmed = items.filter((row) => row.status === '已确认加车').length
    const cartCount = Math.max(summary?.progress?.cartCount ?? 0, confirmed)
    return {
      id: account.accountId, name: account.accountName, target, cartCount,
      missing: target === null ? null : Math.max(0, target - cartCount),
      refillCount: refill.length, refillConfirmed: refill.filter((row) => row.status === '已确认加车').length,
      lastReplacementNotice, lastRefillSchedule, unlistedCartCount: cartCount - confirmed,
      items: items.sort((left, right) => Number(right.origin === '补位') - Number(left.origin === '补位') ||
        Number(right.status === '已确认加车') - Number(left.status === '已确认加车'))
    }
  })
})
const expandedAccountSelection = computed(() =>
  accountSelectionRows.value.find((account) => account.id === accountSelectionExpandedId.value))
const accountSelectionPage = useProductListPage(computed(() => expandedAccountSelection.value?.items ?? []))
const { items: accountSelectionPageItems, bind: accountSelectionPager } = accountSelectionPage

function toggleAccountSelection(accountId: number): void {
  accountSelectionExpandedId.value = accountSelectionExpandedId.value === accountId ? null : accountId
  accountSelectionPage.setPage(1)
}

async function readAccountSelectionReport(): Promise<void> {
  const request = ++accountSelectionRequest
  accountSelectionLoading.value = true
  accountSelectionError.value = ''
  try {
    let batchId = accountSelectionBatchId.value
    if (!batchId) {
      const result = await runRecovery(['batch', 'recent'])
      if (request !== accountSelectionRequest) return
      batchId = (result.batch as SelectionRecoveryBatch | null)?.batchId ?? ''
      accountSelectionBatchId.value = batchId
    }
    if (!batchId) return
    const result = await runRecovery(['batch', 'logs', '--batch-id', batchId, '--account-summary'])
    if (request !== accountSelectionRequest) return
    accountSelectionReport.value = {
      accounts: Array.isArray(result.accounts) ? result.accounts as AccountSelectionLogSummary[] : [],
      logs: Array.isArray(result.runLogs) ? result.runLogs as SelectionRunLog[] : []
    }
  } catch (cause) {
    if (request === accountSelectionRequest) accountSelectionError.value = '读取账号选品明细失败：' + conciseFailureMessage(cause)
  } finally {
    if (request === accountSelectionRequest) accountSelectionLoading.value = false
  }
}

function openAccountSelection(batchId = recoveryBatch.value?.batchId ?? ''): void {
  const dialog = accountSelectionDialog.value
  if (!dialog || dialog.open) return
  accountSelectionBatchId.value = batchId
  accountSelectionReport.value = null
  accountSelectionExpandedId.value = null
  accountSelectionPage.setPage(1)
  dialog.showModal()
  void readAccountSelectionReport()
}

function closeAccountSelection(): void {
  accountSelectionRequest += 1
  accountSelectionLoading.value = false
  accountSelectionReport.value = null
  accountSelectionBatchId.value = ''
}

const selectionProgressNeedsRecovery = computed(() =>
  selectionProgress.value?.mode === 'batch' &&
  selectionProgress.value.state === 'finished' &&
  selectionProgress.value.percent !== 100 &&
  recoveryBatch.value?.state === 'needs_retry'
)
function batchIsManuallyPaused(batch: SelectionRecoveryBatch | null): boolean {
  const value = batch?.payload.manualPause
  return Boolean(batch && ['in_progress', 'needs_retry'].includes(batch.state) &&
    value && typeof value === 'object' && (value as Record<string, unknown>).active === true)
}
function manualPausePending(): boolean {
  return manualPauseRequested.value || batchIsManuallyPaused(recoveryBatch.value)
}
async function persistManualPause(batchId: string): Promise<void> {
  const previousWrite = manualPauseWritePromise
  manualPauseSaving.value = true
  const write = (async () => {
    if (previousWrite) await previousWrite.catch(() => undefined)
    const result = await runRecovery(['batch', 'manual-pause', '--batch-id', batchId, '--state', 'request'])
    const saved = result.batch as SelectionRecoveryBatch | undefined
    if (!saved || saved.batchId !== batchId || !batchIsManuallyPaused(saved)) {
      throw new Error('手动暂停标记未能从批次检查点回读')
    }
    recoveryBatch.value = saved
  })()
  manualPauseWritePromise = write
  try {
    await write
  } finally {
    if (manualPauseWritePromise === write) {
      manualPauseWritePromise = null
      manualPauseSaving.value = false
    }
  }
}
function stopManualPauseAutoResume(): void {
  clearCandidatePoolResumeTimer()
  clearSelectionRefillTimer()
  clearAutoResumeTimer()
  cooldownAutoResumeIntent.value = null
  autoResumeAccountId.value = null
  automaticResumeBatchId = null
  automaticResumeAccountId = null
  automaticPoolResumeBatchId = null
  automaticRefillBatchId = null
  automaticRefillAccountId = null
  void window.api.selectionCooldown.cancel().catch(() => undefined)
}
async function requestManualSelectionPause(): Promise<void> {
  if (manualPausePending() || manualPauseSaving.value) return
  if (busy.value && (selectionProgress.value?.mode !== 'batch' || selectionProgress.value?.state !== 'running')) return
  if (!busy.value && recoveryBatch.value?.state !== 'needs_retry') return
  manualPauseRequested.value = true
  stopManualPauseAutoResume()
  notice.value = busy.value
    ? '已请求安全暂停；当前平台操作完成并保存检查点后停止后续步骤。'
    : '已请求暂停自动续选；正在保存本批次暂停标记。'
  const batchId = activeSelectionRunBatchId.value ?? (!busy.value ? recoveryBatch.value?.batchId : null)
  if (!batchId) return
  try {
    await persistManualPause(batchId)
    if (!busy.value) notice.value = '本批次已手动暂停；重启和冷却到期不会自动续做，请点击“继续选品”恢复。'
  } catch (cause) {
    error.value = '当前会话已停止后续选品，但暂停标记未能落盘；重启前请核对批次状态：' + conciseFailureMessage(cause)
  }
}
async function clearManualSelectionPause(): Promise<boolean> {
  const batch = recoveryBatch.value
  if (!batch || !batchIsManuallyPaused(batch)) {
    manualPauseRequested.value = false
    return true
  }
  manualPauseSaving.value = true
  try {
    const result = await runRecovery(['batch', 'manual-pause', '--batch-id', batch.batchId, '--state', 'clear'])
    const saved = result.batch as SelectionRecoveryBatch | undefined
    if (!saved || saved.batchId !== batch.batchId || batchIsManuallyPaused(saved)) {
      throw new Error('手动暂停解除结果未能回读')
    }
    recoveryBatch.value = saved
    manualPauseRequested.value = false
    restoreSelectionCooldown(saved)
    return true
  } catch (cause) {
    error.value = '解除手动暂停失败，未开始新平台操作：' + conciseFailureMessage(cause)
    return false
  } finally {
    manualPauseSaving.value = false
  }
}
async function pauseBatchAtSafeBoundary(batchId: string, stage: string): Promise<boolean> {
  if (!manualPausePending()) return false
  stopManualPauseAutoResume()
  let persisted = false
  try {
    await persistManualPause(batchId)
    persisted = true
  } catch (cause) {
    error.value = '当前轮次已停止，但手动暂停标记未能落盘，重启前须核对批次：' + conciseFailureMessage(cause)
  }
  const updated = await runRecovery(['batch', 'update', '--batch-id', batchId, '--state', 'needs_retry'])
  const savedBatch = updated.batch as SelectionRecoveryBatch
  recoveryBatch.value = savedBatch
  showSavedPoolCheckpoint(savedBatch)
  const message = persisted
    ? '已在安全边界手动暂停；检查点保留，重启和冷却到期不会自动续做。点击“继续选品”恢复。'
    : '本轮已在安全边界停止；暂停标记落盘失败，请先核对批次，避免重启后自动续做。'
  notice.value = message
  if (selectionProgress.value) selectionProgress.value = {
    ...selectionProgress.value, state: 'finished', stage, message, percent: null
  }
  try {
    await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', '0'], {
      stage: '手动暂停', code: persisted ? 'INFO_MANUAL_PAUSE' : 'WARNING_MANUAL_PAUSE_NOT_SAVED', message
    })
  } catch { /* 暂停结果已在批次检查点和页面提示中保留。 */ }
  return true
}
const activeQuotaPool = computed(() => recoveryBatch.value?.payload.candidatePool as BatchCandidatePool | undefined)
const activePoolSearch = ref('')
const activePoolPage = ref(1)
const activePoolPageSizeKey = 'touguang.activeCandidatePoolPageSize'
const activePoolPageSize = ref(readActivePoolPageSize() ?? 20)
const activePoolList = ref<HTMLUListElement | null>(null)
const activePoolFirstVisibleRow = ref(0)
const activePoolRowHeight = 136
const activePoolViewportRows = ref(1)
const activePoolOverscanRows = 5
const activePoolFilteredItems = computed(() => {
  const keyword = activePoolSearch.value.trim().toLocaleLowerCase('zh-CN')
  const rows = activeQuotaPool.value?.rows ?? []
  return keyword ? rows.filter((item) => item.productId.includes(keyword) || item.title.toLocaleLowerCase('zh-CN').includes(keyword)) : rows
})
const activePoolPageCount = computed(() => Math.max(1, Math.ceil(activePoolFilteredItems.value.length / activePoolPageSize.value)))
const activePoolPageStart = computed(() => (activePoolPage.value - 1) * activePoolPageSize.value)
const activePoolPageItems = computed(() => activePoolFilteredItems.value.slice(
  activePoolPageStart.value, activePoolPageStart.value + activePoolPageSize.value))
const activePoolWindow = computed(() => {
  const count = activePoolPageItems.value.length
  const firstVisible = Math.min(activePoolFirstVisibleRow.value, Math.max(0, count - activePoolViewportRows.value + 1))
  const start = Math.max(0, firstVisible - activePoolOverscanRows)
  const end = Math.min(count, firstVisible + activePoolViewportRows.value + activePoolOverscanRows)
  return { start, items: activePoolPageItems.value.slice(start, end), trailingRows: count - end }
})

function readActivePoolPageSize(): number | null {
  try { return parseProductListPageSize(window.localStorage.getItem(activePoolPageSizeKey) ?? '') }
  catch { return null }
}

function applyActivePoolPageSize(count: number): void {
  activePoolPageSize.value = count
  activePoolPage.value = 1
  resetActivePoolScroll()
  try { window.localStorage.setItem(activePoolPageSizeKey, String(count)) }
  catch { /* 本次设置仍然生效。 */ }
}

function resetActivePoolScroll(): void {
  activePoolFirstVisibleRow.value = 0
  if (activePoolList.value) activePoolList.value.scrollTop = 0
}

function onActivePoolScroll(event: Event): void {
  const list = event.currentTarget as HTMLUListElement
  activePoolFirstVisibleRow.value = Math.floor(Math.max(0, list.scrollTop) / activePoolRowHeight)
}

watch([activePoolSearch, () => recoveryBatch.value?.batchId], () => {
  activePoolPage.value = 1
  resetActivePoolScroll()
})
watch(activePoolPageCount, (pages) => { activePoolPage.value = Math.min(activePoolPage.value, pages) })
watch([activePoolPage, activePoolList], resetActivePoolScroll)
watch(activePoolList, (list, _previous, onCleanup) => {
  if (!list) return
  const update = (): void => {
    activePoolViewportRows.value = Math.ceil(list.clientHeight / activePoolRowHeight) + 1
  }
  const observer = new ResizeObserver(update)
  observer.observe(list)
  update()
  onCleanup(() => observer.disconnect())
}, { flush: 'post' })
const savedLocalPools = ref<SavedLocalCandidatePool[]>([])
const savedLocalPoolLoading = ref(false)
const savedPoolBrowserBatchId = ref<string | null>(null)
const savedPoolSearch = ref('')
const savedPoolAppliedSearch = ref('')
const savedPoolItems = ref<CandidateDetail[]>([])
const savedPoolItemsLoading = ref(false)
const savedPoolItemsError = ref('')
const savedPoolPage = ref(1)
const savedPoolTotal = ref(0)
const savedPoolPageSize = ref(20)
let savedPoolItemsRequest = 0
const candidateDetails = ref<CandidateDetail | null>(null)
const candidateDetailsCloseButton = ref<HTMLButtonElement | null>(null)
let candidateDetailsReturnFocus: HTMLElement | null = null
const selectedLocalPoolBatchId = ref<string | null>(null)
const selectedLocalPoolCategoryTree = ref<CategoryNode[] | null>(null)
const selectedLocalPoolUsesSourceFilters = ref(false)
const localPoolSourceLabels: Record<string, string> = {
  hotSpot: '热点趋势', allianceRank: '联盟榜单', selectionSquare: '选品广场'
}
const candidateMetricLabels: Record<string, string> = {
  salesAmount: '销售额', salesCount: '销量', conversionRate: '转化率',
  views: '浏览量', commissionRate: '佣金率', experienceScore: '体验分'
}
const candidateCategoryLevelLabels: Record<CategoryLevel, string> = {
  level1: '一级', level2: '二级', level3: '三级'
}
const savedPoolPageCount = computed(() => Math.max(1, Math.ceil(savedPoolTotal.value / savedPoolPageSize.value)))

function candidateDetailValue(value: unknown, suffix = ''): string {
  if (value === null || value === undefined || value === '') return '未采集'
  if (typeof value === 'number') return Number.isFinite(value) ? `${value.toLocaleString('zh-CN')}${suffix}` : '未采集'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (Array.isArray(value)) return value.length ? value.map(String).join('、') : '未采集'
  return `${String(value)}${suffix}`
}

function candidateSummaryMetrics(item: CandidateDetail) {
  return [
    { label: '价格', value: item.price, format: 'price' as const },
    { label: '佣金', value: item.commissionRate, format: 'percent' as const },
    { label: '月销', value: item.monthSales },
    { label: '体验分', value: item.dataMetrics?.experienceScore ?? item.shopScore }
  ]
}

function candidateDetailDate(value: string | undefined): string {
  if (!value) return '未采集'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '未采集' : date.toLocaleString('zh-CN')
}

const candidateDetailGroups = computed(() => {
  const item = candidateDetails.value
  if (!item) return []
  const sourceKeys = new Set<string>([item.sourceKey ?? '', ...(item.sources ?? []),
    ...(item.sourceRecords ?? []).map((record) => record.sourceKey)].filter(Boolean))
  const sources = [...sourceKeys].map((source) => localPoolSourceLabels[source] ?? source).join('、')
  const sourceRecords = (item.sourceRecords ?? []).map((record) => {
    const source = localPoolSourceLabels[record.sourceKey] ?? record.sourceKey
    const parts = [source, record.rankBoard, record.sourceCategoryName,
      record.categoryPath?.length ? record.categoryPath.join(' / ') : ''].filter(Boolean)
    return parts.join(' · ')
  }).join('；')
  const experienceScore = item.dataMetrics?.experienceScore ?? item.shopScore
  const trend = item.trendRising === undefined ? '未采集' : item.trendRising ? '走势上升' : '未确认上升'
  const selectedCategories = item.sourceCategorySelection
    ? ['level1', 'level2', 'level3'].flatMap((level) => {
      const ids = item.sourceCategorySelection?.[level as CategoryLevel] ?? []
      const label = candidateCategoryLevelLabels[level as CategoryLevel]
      return ids.length ? [`${label}: ${ids.join('、')}`] : []
    }).join('；') : ''
  const groups = [
    { title: '基本信息', fields: [
      { label: '商品名称', value: candidateDetailValue(item.title) },
      { label: '商品 ID', value: candidateDetailValue(item.productId) },
      { label: '推广 ID', value: candidateDetailValue(item.commodityId) },
      { label: '候选状态', value: candidateDetailValue(item.status) }
    ] },
    { title: '经营指标', fields: [
      { label: '价格', value: candidateDetailValue(item.price, ' 元') },
      { label: '月销量', value: candidateDetailValue(item.monthSales) },
      { label: '销售额', value: candidateDetailValue(item.saleAmount, ' 元') },
      { label: '预估销售额', value: candidateDetailValue(item.estimatedSalesAmount, ' 元') },
      { label: '佣金率', value: candidateDetailValue(item.commissionRate, '%') },
      { label: '转化率', value: candidateDetailValue(item.conversionRate) },
      { label: '浏览量', value: candidateDetailValue(item.views) },
      { label: '体验分', value: candidateDetailValue(experienceScore) },
      { label: '走势', value: trend },
      { label: '走势数据已确认', value: candidateDetailValue(item.trendKnown) },
      { label: '走势状态', value: candidateDetailValue(item.trendStatus) },
      { label: '走势斜率', value: candidateDetailValue(item.trendSlope) },
      { label: '走势数据点', value: candidateDetailValue(item.trendPoints) }
    ] },
    { title: '来源与类目', fields: [
      { label: '来源', value: candidateDetailValue(sources) },
      { label: '来源记录', value: candidateDetailValue(sourceRecords) },
      { label: '页面类目', value: candidateDetailValue(item.sourceCategoryName ?? item.sourceCategoryId) },
      { label: '页面类目 ID 路径', value: candidateDetailValue(item.sourceCategoryIds) },
      { label: '商品类目 ID 路径', value: candidateDetailValue(item.categoryIds) },
      { label: '末级类目 ID', value: candidateDetailValue(item.leafCategoryId) },
      { label: '类目状态', value: candidateDetailValue(item.categoryStatus) },
      { label: '类目依据', value: candidateDetailValue(item.categorySource) },
      { label: '页面选定类目', value: candidateDetailValue(selectedCategories) },
      { label: '配额规则 ID', value: candidateDetailValue(item.quotaRuleId) }
    ] },
    { title: '采集与分析', fields: [
      { label: '采集时间', value: candidateDetailDate(item.capturedAt) },
      { label: '采集账号 ID', value: candidateDetailValue(item.collectedByAccountId) },
      ...(item.fillsCollectorAccountId ? [{ label: '补位账号 ID', value: String(item.fillsCollectorAccountId) }] : []),
      { label: '详情读取时间', value: candidateDetailDate(item.detailCapturedAt) },
      { label: '池内顺序', value: candidateDetailValue(item.poolRank) },
      { label: '统一分', value: candidateDetailValue(item.unifiedScore ?? item.analysisScore) },
      { label: '分析状态', value: candidateDetailValue(item.analysisStatus) },
      { label: '数据覆盖', value: item.analysisCoverage === undefined ? '未采集' : `${item.analysisCoverage}/${item.analysisMetricCount ?? '?'}` },
      { label: '分析依据', value: candidateDetailValue(item.analysisReasons) },
      { label: '原候选池批次', value: candidateDetailValue(item.reusedFromBatchId) }
    ] }
  ]
  if (item.dataMetrics && Object.keys(item.dataMetrics).length) {
    groups[3].fields.push(...Object.entries(item.dataMetrics).map(([label, value]) => ({
      label: `已存指标 · ${candidateMetricLabels[label] ?? label}`, value: candidateDetailValue(value)
    })))
  }
  if (item.metricSources && Object.keys(item.metricSources).length) {
    groups[3].fields.push(...Object.entries(item.metricSources).map(([label, source]) => ({
      label: `指标来源 · ${candidateMetricLabels[label] ?? label}`, value: candidateDetailValue(source)
    })))
  }
  return groups
})

function openCandidateDetails(item: CandidateDetail, event: MouseEvent): void {
  candidateDetailsReturnFocus = event.currentTarget instanceof HTMLElement ? event.currentTarget : null
  candidateDetails.value = item
  void nextTick(() => candidateDetailsCloseButton.value?.focus())
}

function closeCandidateDetails(): void {
  candidateDetails.value = null
  const returnFocus = candidateDetailsReturnFocus
  candidateDetailsReturnFocus = null
  void nextTick(() => returnFocus?.focus())
}

async function loadSavedPoolItems(page = 1): Promise<void> {
  const batchId = savedPoolBrowserBatchId.value
  if (!batchId) return
  const request = ++savedPoolItemsRequest
  const nextPage = Math.max(1, page)
  if (nextPage === 1) savedPoolAppliedSearch.value = savedPoolSearch.value.trim()
  savedPoolItemsLoading.value = true
  savedPoolItemsError.value = ''
  try {
    const result = await runRecovery(['batch', 'pool-items', '--batch-id', batchId,
      '--query', savedPoolAppliedSearch.value, '--limit', String(savedPoolPageSize.value),
      '--offset', String((nextPage - 1) * savedPoolPageSize.value)])
    if (request !== savedPoolItemsRequest || savedPoolBrowserBatchId.value !== batchId) return
    savedPoolItems.value = (Array.isArray(result.rows) ? result.rows : []).filter((item): item is CandidateDetail =>
      Boolean(item && typeof item === 'object' && typeof item.productId === 'string' && typeof item.title === 'string'))
    savedPoolTotal.value = Math.max(0, Number(result.total) || 0)
    savedPoolPage.value = nextPage
  } catch (cause) {
    if (request !== savedPoolItemsRequest || savedPoolBrowserBatchId.value !== batchId) return
    savedPoolItems.value = []
    savedPoolTotal.value = 0
    savedPoolItemsError.value = `读取候选池商品失败：${String(cause instanceof Error ? cause.message : cause)}`
  } finally {
    if (request === savedPoolItemsRequest) savedPoolItemsLoading.value = false
  }
}

function closeSavedPoolBrowser(): void {
  savedPoolBrowserBatchId.value = null
  savedPoolItemsRequest += 1
  savedPoolItemsLoading.value = false
}

function openSavedPoolBrowser(pool: SavedLocalCandidatePool): void {
  savedPoolBrowserBatchId.value = pool.batchId
  savedPoolSearch.value = ''
  savedPoolAppliedSearch.value = ''
  savedPoolItems.value = []
  savedPoolTotal.value = 0
  savedPoolPage.value = 1
  void loadSavedPoolItems(1)
}

async function loadSavedLocalPools(): Promise<void> {
  if (savedLocalPoolLoading.value) return
  savedLocalPoolLoading.value = true
  try {
    const result = await runRecovery(['batch', 'pool-list', '--limit', '10'])
    savedLocalPools.value = Array.isArray(result.pools) ? result.pools as SavedLocalCandidatePool[] : []
    if (savedLocalPools.value.some((pool) => pool.count + pool.pendingRevalidationCount > 0) &&
        error.value.includes('请先设置候选池目标数量')) {
      error.value = ''
      notice.value = '本机已有已存候选商品，可在下方查看并选择“使用此池继续选品”；旧商品按当前规则重核。'
    }
  } catch (cause) {
    savedLocalPools.value = []
    runLogWarning.value = `读取本机历史候选池失败：${String(cause instanceof Error ? cause.message : cause)}`
  } finally {
    savedLocalPoolLoading.value = false
  }
}
async function ensureSelectionUiData(): Promise<void> {
  if (selectionUiDataReady.value) return
  if (!selectionUiDataPromise) {
    selectionUiDataPromise = (async () => {
      const failures: string[] = []
      try {
        await loadAccountSettings()
      } catch (cause) {
        failures.push(String(cause instanceof Error ? cause.message : cause))
      }
      try {
        const results = await Promise.allSettled([reloadCatalog(), loadCachedFilterCatalog()])
        for (const result of results) {
          if (result.status === 'rejected') {
            failures.push(String(result.reason instanceof Error ? result.reason.message : result.reason))
          }
        }
        if (!props.dialogOnly) await loadSavedLocalPools()
      } finally {
        if (failures.length) error.value = failures.join('；')
        selectionUiDataReady.value = true
        selectionUiDataPromise = null
      }
    })()
  }
  await selectionUiDataPromise
}
function localPoolSourcePercent(pool: SavedLocalCandidatePool, count: number): number {
  const savedCount = pool.count + pool.pendingRevalidationCount
  return savedCount > 0 ? Math.max(0, Math.min(100, Math.round(count / savedCount * 100))) : 0
}
async function useSavedLocalPool(pool: SavedLocalCandidatePool): Promise<void> {
  if (busy.value || savedLocalPoolLoading.value) return
  if (recoveryBatch.value && ['in_progress', 'needs_retry'].includes(recoveryBatch.value.state)) {
    error.value = '当前仍有待恢复批次，请先处理该批次；本机历史池不会删除。'
    return
  }
  savedLocalPoolLoading.value = true
  error.value = ''
  try {
    await loadAccounts()
    const enabled = accounts.value.filter((account) => account.status === 'active' && isSelectionAccountInScope(account.id))
    if (!enabled.length) throw new Error('当前没有启用的消费账号，不能从候选池开始选品。')
    const result = await runRecovery(['batch', 'pool-settings', '--batch-id', pool.batchId])
    const currentPool = result.pool as SavedLocalCandidatePool | undefined
    const savedSettings = result.settingsSnapshot as Record<string, unknown> | undefined
    if (!currentPool || currentPool.count + currentPool.pendingRevalidationCount < 1 || !savedSettings || !Array.isArray(savedSettings.categoryTree)) {
      throw new Error('所选候选池没有已保存的商品 ID，请重新采集。')
    }
    const poolSettingKeys = [
      'candidatePoolTarget', 'candidatePoolMode', 'candidatePoolQuotas', 'commissionRateRule',
      'selectionMode', 'categoryMode', 'categorySelection', 'excludedCategorySelection',
      'filters', 'poolPriority', 'poolFallback', 'sources', 'thresholds', 'trendPreference',
      'bannedWords', 'bannedWordsSeedVersion'
    ]
    const editable = global as unknown as Record<string, unknown>
    for (const key of poolSettingKeys) {
      if (key in savedSettings) editable[key] = JSON.parse(JSON.stringify(savedSettings[key]))
    }
    const enabledIds = new Set(enabled.map((account) => account.id))
    const selectedCollectors = global.candidateCollectorAccountIds.filter((id) => enabledIds.has(id))
    global.candidateCollectorAccountIds = selectedCollectors.length ? selectedCollectors : [enabled[0].id]
    bannedWordsText.value = global.bannedWords.join('\n')
    commissionRuleMigrationRequired.value = false
    if (!(await saveGlobal())) return
    const sourceScopedFilters = savedSettings.sourceScopedFilters === true
    const fingerprint = batchCandidatePoolFingerprint({ ...global, sourceScopedFilters })
    if (result.filterFingerprint !== fingerprint && result.filterFingerprint !== fingerprint.slice(POOL_FILTER_VERSION.length)) {
      throw new Error('保存后的筛选条件与历史候选池不一致，已停止启动；请检查设置后重新选择候选池。')
    }
    selectedLocalPoolBatchId.value = pool.batchId
    selectedLocalPoolUsesSourceFilters.value = sourceScopedFilters
    selectedLocalPoolCategoryTree.value = savedSettings.categoryTree as CategoryNode[]
    selectionSettingsDialogOpen.value = false
    notice.value = `已选择本机候选池，已存 ${currentPool.count + currentPool.pendingRevalidationCount} 个商品 ID。可用候选直接导入，选品时逐件核对详情，缺额再补采。`
    void startSelectionFromButton().catch((cause) => {
      error.value = String(cause instanceof Error ? cause.message : cause)
    })
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
  } finally {
    savedLocalPoolLoading.value = false
  }
}
function formatQuotaRule(rule: CandidatePoolQuotaRule): string {
  const source = rule.sourceKey === 'allianceRank' ? `联盟榜单·${rule.rankBoard}` :
    rule.sourceKey === 'hotSpot' ? '选品热点' : '选品广场'
  if (!rule.categoryPath.length) return `${source} · 全部允许类目`
  const category = quotaCategoryOptions.value.find((item) => item.path.join('|') === rule.categoryPath.join('|'))
  return `${source} · ${category?.label ?? rule.categoryId}`
}
function quotaProgressLabel(ruleId: string): string {
  const rule = activeQuotaPool.value?.quotaRules?.find((item) => item.id === ruleId)
  return rule ? formatQuotaRule(rule) : ruleId
}
const recoverySelectionBatchId = ref<string | null>(null)
const recoverySelectedAccountIds = ref<number[]>([])
const pendingRecoveryAccounts = computed(() =>
  recoveryBatch.value?.accounts.filter((account) => account.state !== 'completed') ?? []
)
const completedRecoveryAccounts = computed(() =>
  recoveryBatch.value?.accounts.filter((account) => account.state === 'completed') ?? []
)
const selectedRecoveryAccounts = computed(() => filterPendingRecoveryAccounts(
  recoveryBatch.value?.accounts ?? [],
  new Set(recoverySelectedAccountIds.value)
))
watch(() => recoveryBatch.value?.batchId, (batchId) => {
  recoverySelectionBatchId.value = batchId ?? null
  recoverySelectedAccountIds.value = batchId
    ? recoveryBatch.value?.accounts.filter((account) => account.state !== 'completed').map((account) => account.accountId) ?? []
    : []
}, { flush: 'sync' })
function selectionLogLevel(entry: SelectionRunLog): SelectionLogLevel {
  const code = String(entry.code ?? '')
  if (code.startsWith('SUCCESS_')) return 'success'
  if (code.startsWith('INFO_')) return 'info'
  if (code.startsWith('WARNING_') || [
    'PRODUCT_ANALYSIS_FILTERED', 'PRODUCT_SKIPPED', 'CATEGORY_QUERY_SKIPPED',
    'PRIORITY_SOURCE_READ_SKIPPED', 'DOUYIN_PRODUCT_ALREADY_QUEUED'
  ].includes(code)) return 'warning'
  return 'error'
}

const visibleRunLogs = computed<SelectionRunLog[]>(() => {
  const batch = recoveryBatch.value
  if (!batch) return []
  const savedLogs = batch.runLogs?.length ? batch.runLogs : batch.failureLogs ?? batch.runLogs ?? []
  const legacyLogs = batch.accounts.flatMap((account) => {
    const productFailures = (account.completed ?? []).filter((item) => {
      const status = String(item.status ?? '')
      return item.cartAdded !== true || Boolean(item.error) || Boolean(item.manualAction) ||
        /失败|无法打开|未能|超时|未确认|不匹配|缺少|没有返回|未捕获|尚未/.test(status)
    })
    if (productFailures.length) {
      return productFailures.map((item, index) => {
        const status = String(item.status ?? item.error ?? '商品处理未完成')
        return {
          id: -(account.accountId * 10000 + index + 1),
          batchId: batch.batchId,
          accountId: account.accountId,
          accountName: account.accountName,
          productId: String(item.productId ?? ''),
          productTitle: String(item.title ?? ''),
          stage: item.analysisRejected === true ? '商品数据分析' : item.cartAdded === true ? '历史商品处理' : '历史加车状态',
          code: item.analysisRejected === true ? 'WARNING_PRODUCT_ANALYSIS_FILTERED' : item.skipped === true ? 'WARNING_PRODUCT_SKIPPED' : 'SAVED_CHECKPOINT',
          message: conciseFailureMessage(status),
          detail: String(item.error ?? status).slice(0, 8000),
          createdAt: account.updatedAt ?? batch.updatedAt ?? '',
          legacy: true
        }
      })
    }
    if (!account.error) return []
    return [{
      id: -(account.accountId * 10000),
      batchId: batch.batchId,
      accountId: account.accountId,
      accountName: account.accountName,
      productId: '',
      productTitle: '',
      stage: account.stage || '账号任务',
      code: 'SAVED_CHECKPOINT',
      message: '此账号检查点已保存错误；新格式日志将在后续失败时追加。',
      detail: account.error.slice(0, 8000),
      createdAt: account.updatedAt ?? batch.updatedAt ?? '',
      legacy: true
    }]
  })
  const unmatchedLegacyLogs = legacyLogs.filter((legacy) => !savedLogs.some((saved) =>
    saved.accountId === legacy.accountId && (!legacy.productId || saved.productId === legacy.productId)
  ))
  return [...savedLogs, ...unmatchedLegacyLogs].sort((left, right) => {
    const timeOrder = left.createdAt.localeCompare(right.createdAt)
    return timeOrder || left.id - right.id
  })
})

const visibleRunLogCounts = computed(() => {
  const counts: Record<SelectionLogLevel, number> = { success: 0, info: 0, warning: 0, error: 0 }
  for (const entry of visibleRunLogs.value) counts[selectionLogLevel(entry)] += 1
  return counts
})
const accounts = ref<AccountRow[]>([])
const selectionScopeAccounts = computed(() => accounts.value)
const accountStatuses = reactive<Record<number, string>>({})
const loginLostCollectorIds = reactive(new Set<number>())
const loginLostCollectorBatchId = ref<string | null>(null)
let candidatePoolLoginWaitBatchId: string | null = null
let nextCollectorLoginProbe = 0
const loginPreflight = ref<LoginPreflightDialog | null>(null)
const openingLoginTarget = ref<string | null>(null)
let verifiedLoginPreflight: { fingerprint: string; expiresAt: number } | null = null

function currentAutoResumeState() {
  const batch = recoveryBatch.value
  return {
    cooldownArmed: selectionCooldownArmed.value && !props.dialogOnly,
    cooldownRemaining: selectionCooldownRemaining.value,
    busy: busy.value || loginPreflight.value !== null,
    batchState: batch?.state,
    rateLimitedAccountId: cooldownAutoResumeIntent.value?.accountId ?? autoResumeAccountId.value,
    pendingAccountIds: batch?.accounts.filter((account) => account.state !== 'completed').map((account) => account.accountId) ?? []
  }
}

function clearAutoResumeTimer(): void {
  if (selectionAutoResumeTimer !== null) window.clearTimeout(selectionAutoResumeTimer)
  selectionAutoResumeTimer = null
}

function clearCandidatePoolResumeTimer(): void {
  if (candidatePoolResumeTimer !== null) window.clearTimeout(candidatePoolResumeTimer)
  candidatePoolResumeTimer = null
  candidatePoolResumeStatus.value = ''
}

function clearSelectionRefillTimer(): void {
  if (selectionRefillTimer !== null) window.clearTimeout(selectionRefillTimer)
  selectionRefillTimer = null
}

/** 已落盘的单条投稿待核对不阻塞批次恢复。 */
function freshPublishRecoveryBlock(batch: Pick<SelectionRecoveryBatch, 'accounts'> | null): string {
  return batch?.accounts.find((account) => {
    if (account.stage !== 'video_pending' || account.state === 'completed') return false
    const error = String(account.error ?? '')
    return error.startsWith('CREATOR_FRESH_CHECKPOINT_FAILED：') || error.includes('账号浏览器关闭失败：')
  })?.error ?? ''
}

const resourceRecoveryQueues = new Map<number, { batchId: string; accountId: number; ready: boolean }>()

async function resumeResourceWaitingSelection(): Promise<void> {
  if (busy.value || selectionViewUnmounted || props.dialogOnly || manualPausePending() || loginPreflight.value) return
  const pending = [...resourceRecoveryQueues.entries()].find(([, value]) => value.ready)
  if (!pending) return
  const [queueId, waiting] = pending
  const loaded = await runRecovery(['batch', 'latest'])
  const batch = loaded.batch as SelectionRecoveryBatch | null
  if (busy.value || selectionViewUnmounted || manualPausePending() || loginPreflight.value ||
      resourceRecoveryQueues.get(queueId) !== waiting) return
  if (!batch || batch.batchId !== waiting.batchId || sessionSelectionBatchId !== waiting.batchId ||
      recoveryBatch.value?.batchId !== waiting.batchId) { resourceRecoveryQueues.delete(queueId); return }
  const account = batch.accounts.find((item) => item.accountId === waiting.accountId)
  if (batch.state !== 'needs_retry' || batchIsManuallyPaused(batch) || freshPublishRecoveryBlock(batch) ||
      !account || account.state !== 'needs_retry' || !account.error.startsWith('BROWSER_PAGE_LIMIT：') ||
      !account.completed?.some((item) => item.publishQueueTaskId === queueId)) return
  resourceRecoveryQueues.delete(queueId)
  recoveryBatch.value = batch
  recoverySelectionBatchId.value = batch.batchId
  recoverySelectedAccountIds.value = [account.accountId]
  automaticRefillBatchId = batch.batchId
  automaticRefillAccountId = account.accountId
  notice.value = '原发布任务已恢复成功，正在从原账号检查点继续。'
  await startSelection()
}

function scheduleSelectionRefill(batch: SelectionRecoveryBatch | null): void {
  clearSelectionRefillTimer()
  if (selectionWorkflowMode.value === 'pool') return
  if (!batch || batch.batchId !== sessionSelectionBatchId || props.dialogOnly ||
      manualPausePending() || batch.state !== 'needs_retry') return
  if (freshPublishRecoveryBlock(batch) || batch.accounts.some((account) => {
    const error = String(account.error ?? '')
    const savedSubmissionReview = account.stage === 'video_pending' && error.startsWith('CREATOR_FRESH_SUBMISSION_UNCERTAIN：')
    return error.includes('账号浏览器关闭失败') ||
      (account.state === 'failed' && !savedSubmissionReview && !requiresManualAccountRecovery(account))
  })) return
  const pending = batch.accounts.filter((account) => account.state === 'needs_retry' &&
    !requiresManualAccountRecovery(account) &&
    !String(account.error ?? '').startsWith(COLLECTOR_WAIT_NOTICE) &&
    (account.sourcePoolState?.refillWaitingForSpeechModel === true ||
      (Number(account.sourcePoolState?.refillRound ?? 0) >= 1 &&
        Number(account.sourcePoolState?.refillRound ?? 0) <= MAX_SELECTION_REFILL_ROUNDS)) &&
    Number.isFinite(Date.parse(account.sourcePoolState?.refillRetryAt ?? '')))
    .sort((left, right) => Date.parse(left.sourcePoolState!.refillRetryAt!) -
      Date.parse(right.sourcePoolState!.refillRetryAt!) || left.accountId - right.accountId)
  const next = pending[0]
  if (!next) return
  const retryAt = Date.parse(next.sourcePoolState!.refillRetryAt!)
  if (retryAt > Date.now()) {
    void window.api.selectionCooldown.schedule({ batchId: batch.batchId, deadline: retryAt })
      .catch((cause) => { runLogWarning.value = '自动补齐计时服务暂不可用：' + conciseFailureMessage(cause) })
  }
  selectionRefillTimer = window.setTimeout(() => {
    selectionRefillTimer = null
    if (selectionViewUnmounted || manualPausePending()) return
    if (busy.value || loginPreflight.value) {
      selectionRefillTimer = window.setTimeout(() => scheduleSelectionRefill(batch), 5_000)
      return
    }
    void (async () => {
      const latest = (await runRecovery(['batch', 'latest'])).batch as SelectionRecoveryBatch | null
      const current = latest?.accounts.find((account) => account.accountId === next.accountId)
      if (!latest || latest.batchId !== batch.batchId || latest.state !== 'needs_retry' ||
          batchIsManuallyPaused(latest) || current?.state !== 'needs_retry' || requiresManualAccountRecovery(current) ||
          current.sourcePoolState?.refillRetryAt !== next.sourcePoolState?.refillRetryAt) {
        scheduleSelectionRefill(latest)
        return
      }
      if (Date.now() < retryAt) {
        scheduleSelectionRefill(latest)
        return
      }
      recoveryBatch.value = latest
      recoverySelectionBatchId.value = latest.batchId
      recoverySelectedAccountIds.value = [current.accountId]
      automaticRefillBatchId = latest.batchId
      automaticRefillAccountId = current.accountId
      void startSelection()
    })().catch((cause) => {
      error.value = '补齐轮自动启动失败：' + conciseFailureMessage(cause)
    })
  }, Math.min(2_147_483_647, Math.max(1_000, retryAt - Date.now())))
}

async function finishUnchangedSelectionRefill(
  batchId: string, accountId: number, deadline: string, failure: string, accountStarted: boolean
): Promise<SelectionRecoveryBatch | null> {
  const loaded = await runRecovery(['batch', 'latest'])
  if (!('batch' in loaded)) throw new Error(String(loaded.error || '未读取到补齐批次检查点。'))
  const latest = loaded.batch as SelectionRecoveryBatch | null
  if (!latest || latest.batchId !== batchId || latest.state !== 'needs_retry' ||
      manualPausePending() || batchIsManuallyPaused(latest) || freshPublishRecoveryBlock(latest)) return latest
  const account = latest.accounts.find((item) => item.accountId === accountId)
  const checkpoint = account?.sourcePoolState
  if (account?.state !== 'needs_retry' || !checkpoint || checkpoint.refillRetryAt !== deadline ||
      requiresManualAccountRecovery(account) ||
      latest.accounts.some((item) => String(item.error ?? '').includes('账号浏览器关闭失败'))) return latest

  const reason = failure || account.error || '本轮退出时补齐计时未推进'
  const temporary = !accountStarted && Boolean(failure) && (
    /SQLITE_BUSY|SQLITE_LOCKED|database is (?:locked|busy)|\bE(?:TIMEDOUT|CONNRESET|AGAIN)\b|引擎执行超时|网络(?:不稳定|错误|异常|故障|超时)/i.test(failure) ||
    toUserSelectionError(failure).classification === 'BAIYING_NETWORK_ERROR'
  )
  const round = Number(checkpoint.refillRound ?? 0)
  const ordinaryFailure = !requiresManualAccountRecovery(account) && (
    /DIRECT_DECISION_PAGE_UNAVAILABLE|商品决策页|选品车.*(?:回读|待核|搜索框|查询控件)|INVALID_DETAIL_IMAGE|BAIYING_NAVIGATION_BLOCKED|CREATOR_SPEECH_MODEL_REQUIRED/.test(reason + ' ' + account.error)
  )
  const modelWaitOnly = checkpoint.refillWaitingForSpeechModel === true &&
    (account.completed ?? []).some((item) => item.publishSpeechModelWaiting === true)
  const nextRound = modelWaitOnly ? round : round + 1
  const minutes = modelWaitOnly ? 1 :
    (temporary || ordinaryFailure) && nextRound <= MAX_SELECTION_REFILL_ROUNDS ? selectionRefillDelayMinutes(nextRound) : null
  const retryAt = minutes === null ? undefined : new Date(Date.now() + minutes * 60_000).toISOString()
  const saved = await runRecovery(['account', 'update', '--batch-id', batchId, '--account-id', String(accountId)], {
    sourcePoolState: {
      ...checkpoint,
      refillRound: retryAt ? nextRound : round,
      refillStartFailures: undefined,
      refillWaitingForSpeechModel: modelWaitOnly || undefined,
      refillRetryAt: retryAt
    }
  })
  const updated = saved.account as SelectionRecoveryAccount | undefined
  if (!updated || updated.batchId !== batchId || updated.accountId !== accountId ||
      (updated.sourcePoolState?.refillRetryAt || undefined) !== retryAt) {
    throw new Error('补齐计时未确认保存。')
  }
  Object.assign(account, updated)
  const message = retryAt
    ? `账号「${account.accountName}」补齐启动遇到短时错误，${minutes} 分钟后继续第 ${nextRound} 轮；其他到期账号可先处理。`
    : `账号「${account.accountName}」${nextRound > MAX_SELECTION_REFILL_ROUNDS ? '已达到自动补齐上限' : '补齐未能继续'}，已保留缺额和检查点；其他到期账号可继续。`
  notice.value = message
  try {
    await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', String(accountId)], {
      stage: '批次末尾补齐',
      code: retryAt ? 'WARNING_ACCOUNT_REFILL_START_DEFERRED' : 'WARNING_ACCOUNT_REFILL_START_SKIPPED',
      message, detail: safeCandidateCollectorErrorDetail(reason)
    })
  } catch (cause) {
    runLogWarning.value = '补齐结果日志写入失败：' + conciseFailureMessage(cause)
  }
  return latest
}

/** 账号级阻塞需由用户处理，其他账号可以继续各自的自动恢复。 */
function requiresManualAccountRecovery(account: SelectionRecoveryAccount): boolean {
  if (account.state !== 'failed' && account.state !== 'needs_retry') return false
  if (/^ACCOUNT_(?:SWITCH_(?:LOGIN|CAPTCHA)|PERMISSION)[：:]/.test(account.error)) return true
  return account.state === 'failed' && isSelectionAccountUnavailable(toUserSelectionError(account.error).classification)
}

function hasStaleReadyPoolAccount(batch: SelectionRecoveryBatch, pool: BatchCandidatePool): boolean {
  if (batch.state !== 'needs_retry' || pool.status !== 'ready') return false
  const availableIds = new Set(pool.rows.map((row) => row.productId))
  return batch.accounts.some((account) => {
    if (account.state !== 'needs_retry' || !account.candidates?.length ||
        toUserSelectionError(account.error).classification === 'BAIYING_NAVIGATION_BLOCKED') return false
    const completed = account.completed ?? []
    return !completed.some((item) => item.temporarilyDeferred === true) &&
      completed.every((item) => item.skipped === true &&
      item.cartAttempted !== true && item.cartAdded !== true) &&
      account.candidates.every((item) => !availableIds.has(item.productId))
  })
}

function candidatePoolBackoffRetryAt(count: number): string {
  const minutes = Math.min(15, 2 ** Math.min(Math.max(0, count - 1), 4))
  return new Date(Date.now() + minutes * 60_000).toISOString()
}

function scheduleCandidatePoolBackoff(
  sourceState: BatchCandidatePool['sourceState'], collectorIds: number[]
): string {
  const count = Math.min(5, Math.max(0, ...collectorIds.map((id) =>
    sourceState.collectors[String(id)]?.rateLimitCount ?? 0
  )) + 1)
  const retryAt = candidatePoolBackoffRetryAt(count)
  for (const id of collectorIds) {
    const collector: BatchCandidatePool['sourceState']['collectors'][string] =
      sourceState.collectors[String(id)] ?? { tabOffsets: {}, samePoolCount: 0 }
    collector.rateLimitCount = count
    collector.nextRetryAt = retryAt
    sourceState.collectors[String(id)] = collector
  }
  return retryAt
}

function candidatePoolRateLimitDeadline(pool?: BatchCandidatePool): number {
  return Math.max(0, ...Object.values(pool?.sourceState.collectors ?? {}).map((collector) =>
    collector.rateLimitCount ? Date.parse(collector.nextRetryAt ?? '') || 0 : 0
  ))
}

async function canResumePendingCandidatePool(batch: SelectionRecoveryBatch, pool: BatchCandidatePool): Promise<boolean> {
  if (pool.sourceState.autoResumeAllowed !== undefined) return pool.sourceState.autoResumeAllowed
  // 旧检查点没有此标记；只在最近一次采集失败属于可自动恢复的情况时接管。
  try {
    const result = await runRecovery(['batch', 'logs', '--batch-id', batch.batchId])
    const logs = Array.isArray(result.runLogs) ? result.runLogs as SelectionRunLog[] : []
    if (logs.at(-1)?.code !== 'WARNING_CANDIDATE_POOL_TARGET_UNMET') return false
    const failure = [...logs].reverse().find((entry) =>
      ['WARNING_CANDIDATE_COLLECTOR_SKIPPED', 'WARNING_CANDIDATE_POOL_QUOTA_READ'].includes(entry.code)
    )
    if (!failure) return true
    return !/验证码|安全验证|需要登录|未登录|环境危险|环境异常|DETAIL_ENVIRONMENT_RISK_REQUIRED/i.test(
      `${failure.message} ${failure.detail}`
    )
  } catch {
    return false
  }
}

function scheduleCandidatePoolResume(batch: SelectionRecoveryBatch, pool: BatchCandidatePool, allowReadyAfterCooldown = false): void {
  // 旧回调不能清掉新批次的定时器；未满池的原批次也可从“继续选品”入口接回准备阶段。
  if (selectionViewUnmounted || batch.batchId !== sessionSelectionBatchId ||
      recoveryBatch.value?.batchId !== batch.batchId || props.dialogOnly) return
  const preparingInitialPool = pool.status === 'collecting' && !hasStartedSelectionConsumer(batch)
  if (selectionWorkflowMode.value !== 'pool' && !preparingInitialPool) return
  clearCandidatePoolResumeTimer()
  if (manualPauseRequested.value || batchIsManuallyPaused(batch)) {
    candidatePoolResumeStatus.value = '已手动暂停，候选和进度已保留；不会自动续采。'
    return
  }
  if (loginPreflight.value) {
    candidatePoolResumeStatus.value = '等待登录状态确认或安全验证，候选已保留；处理完成后继续。'
    return
  }
  if (pool.sourceState.autoResumeAllowed === false || freshPublishRecoveryBlock(batch)) {
    candidatePoolResumeStatus.value = '自动续采暂未安排：采集状态或检查点需要人工处理，请查看本轮来源日志。'
    return
  }
  const readyAccountRecovery = hasStaleReadyPoolAccount(batch, pool)
  const rateLimitDeadline = candidatePoolRateLimitDeadline(pool)
  if (batch.state !== 'needs_retry' ||
      (pool.status !== 'collecting' && !readyAccountRecovery && !allowReadyAfterCooldown)) return
  if (!batch.accounts.some((item) => item.state === 'queued' ||
      (item.state === 'needs_retry' && !Number(item.sourcePoolState?.refillRound ?? 0) && !requiresManualAccountRecovery(item)))) {
    candidatePoolResumeStatus.value = '当前账号均已完成或需要人工处理，未启动自动续采。'
    return
  }
  const waitingForLogin = candidatePoolLoginWaitBatchId === batch.batchId
  const retryTimes = Object.values(pool.sourceState?.collectors ?? {}).flatMap((collector) => {
    const collectorRetry = collector.nextRetryAt ? Date.parse(collector.nextRetryAt) : NaN
    return Number.isFinite(collectorRetry) && collectorRetry > Date.now()
      ? [collector.nextRetryAt]
      : Object.values(collector.ruleStates ?? {}).map((rule) => rule.nextRetryAt)
  }).map((value) => value ? Date.parse(value) : NaN)
    .filter((value) => Number.isFinite(value) && value > Date.now())
  const retryAt = rateLimitDeadline > Date.now() ? rateLimitDeadline :
    readyAccountRecovery || allowReadyAfterCooldown ? Date.now() + 5_000 :
      retryTimes.length ? Math.min(...retryTimes) : Date.now() + (waitingForLogin ? 30_000 : CANDIDATE_POOL_READ_INTERVAL_MS)
  const delayMs = Math.max(5_000, Math.min(30 * 60_000, retryAt - Date.now()))
  candidatePoolResumeStatus.value = `已保存 ${pool.rows.length}/${pool.target} 件；下次自动续采 ${new Date(Date.now() + delayMs).toLocaleTimeString()}，无需每轮点击继续。`
  const resumeTimer = window.setTimeout(() => {
    if (candidatePoolResumeTimer !== resumeTimer) return
    candidatePoolResumeTimer = null
    candidatePoolResumeStatus.value = ''
    if (selectionViewUnmounted || recoveryBatch.value?.batchId !== batch.batchId) return
    if (loginPreflight.value) {
      scheduleCandidatePoolResume(batch, pool, allowReadyAfterCooldown)
      return
    }
    if (busy.value || selectionCooldownRemaining.value > 0) {
      scheduleCandidatePoolResume(batch, pool, allowReadyAfterCooldown)
      return
    }
    void (async () => {
      const latest = (await runRecovery(['batch', 'latest'])).batch as SelectionRecoveryBatch | null
      const latestPool = latest?.payload.candidatePool as BatchCandidatePool | undefined
      if (!latest || latest.batchId !== batch.batchId || recoveryBatch.value?.batchId !== batch.batchId ||
          latest.state !== 'needs_retry' || !latestPool ||
          (latestPool.status !== 'collecting' && !hasStaleReadyPoolAccount(latest, latestPool) &&
            !allowReadyAfterCooldown)) return
      if (batchIsManuallyPaused(latest) || manualPauseRequested.value ||
          latestPool.sourceState.autoResumeAllowed === false || loginPreflight.value || freshPublishRecoveryBlock(latest)) {
        scheduleCandidatePoolResume(latest, latestPool, allowReadyAfterCooldown)
        return
      }
      if (selectionWorkflowMode.value !== 'pool' &&
          !(latestPool.status === 'collecting' && !hasStartedSelectionConsumer(latest))) return
      if (candidatePoolRateLimitDeadline(latestPool) > Date.now()) {
        scheduleCandidatePoolResume(latest, latestPool, allowReadyAfterCooldown)
        return
      }
      if (latestPool.status === 'collecting' && !await canResumePendingCandidatePool(latest, latestPool)) {
        candidatePoolResumeStatus.value = '自动续采条件尚未确认，候选已保留；请查看本轮来源日志。'
        return
      }
      if (latestPool.status === 'collecting' && !hasStartedSelectionConsumer(latest)) selectionWorkflowMode.value = 'pool'
      if (latestPool.status === 'collecting' && loginLostCollectorBatchId.value === latest.batchId && loginLostCollectorIds.size) {
        const canProbe = () => !selectionViewUnmounted && selectionWorkflowMode.value === 'pool' &&
          recoveryBatch.value?.batchId === latest.batchId && recoveryBatch.value.state === 'needs_retry' &&
          !batchIsManuallyPaused(recoveryBatch.value) &&
          !manualPauseRequested.value && !loginPreflight.value && !busy.value &&
          selectionCooldownRemaining.value <= 0 && candidatePoolRateLimitDeadline(latestPool) <= Date.now() &&
          !freshPublishRecoveryBlock(latest)
        if (!canProbe()) { scheduleCandidatePoolResume(latest, latestPool, allowReadyAfterCooldown); return }
        const access = await loadCandidatePoolCollectorAccess(latest, latestPool.collectorAccountIds, false)
        const ids = candidateCollectorsAwaitingLogin(latest, latestPool, access.loginLostIds())
        const recovered = await recheckCandidateCollectorLogin(latest, ids, access.markReady, canProbe)
        if (!canProbe()) { scheduleCandidatePoolResume(latest, latestPool, allowReadyAfterCooldown); return }
        if (waitingForLogin && !recovered && ids.length) {
          scheduleCandidatePoolResume(latest, latestPool, allowReadyAfterCooldown)
          return
        }
      }
      const pendingIds = latest.accounts
        .filter((item) => item.state === 'queued' || (item.state === 'needs_retry' &&
          !Number(item.sourcePoolState?.refillRound ?? 0) && !requiresManualAccountRecovery(item)))
        .map((item) => item.accountId)
      if (!pendingIds.length) {
        candidatePoolResumeStatus.value = '当前账号均已完成或需要人工处理，未启动自动续采。'
        return
      }
      recoveryBatch.value = latest
      showSavedPoolCheckpoint(latest)
      recoverySelectionBatchId.value = latest.batchId
      recoverySelectedAccountIds.value = pendingIds
      automaticPoolResumeBatchId = latest.batchId
      void startSelection().then((started) => {
        if (started) return
        automaticPoolResumeBatchId = null
        if (!loginPreflight.value) scheduleCandidatePoolResume(latest, latestPool, allowReadyAfterCooldown)
      }).catch((cause) => {
        automaticPoolResumeBatchId = null
        error.value = `候选池自动续采启动失败：${safeCandidateCollectorErrorDetail(cause)}`
        if (!loginPreflight.value) scheduleCandidatePoolResume(latest, latestPool, allowReadyAfterCooldown)
      })
    })().catch((cause) => {
      error.value = `候选池自动续采准备失败：${safeCandidateCollectorErrorDetail(cause)}`
      scheduleCandidatePoolResume(batch, pool, allowReadyAfterCooldown)
    })
  }, delayMs)
  candidatePoolResumeTimer = resumeTimer
}

function cooldownAutoResumeDecision(intent: CooldownAutoResumeIntent) {
  const state = currentAutoResumeState()
  return evaluateSelectionCooldownResume({
    intent, batchId: recoveryBatch.value?.batchId,
    pendingAccountIds: state.pendingAccountIds,
    busy: state.busy,
    now: Date.now()
  })
}

function scheduleCooldownAutoResume(): boolean {
  const batchIdForSession = recoveryBatch.value?.batchId
  if (!batchIdForSession || batchIdForSession !== sessionSelectionBatchId || manualPausePending()) {
    clearAutoResumeTimer()
    return false
  }
  const state = currentAutoResumeState()
  let intent = cooldownAutoResumeIntent.value
  if (!intent && canAutoResumeSelection(state)) {
    const batchId = recoveryBatch.value?.batchId
    const accountId = state.rateLimitedAccountId
    if (batchId && accountId !== null) {
      intent = {
        batchId, accountId, deadline: selectionCooldownDeadline ?? Date.now(),
        attempts: 0, phase: 'pending'
      }
      cooldownAutoResumeIntent.value = intent
    }
  }
  if (!intent) {
    clearAutoResumeTimer()
    return false
  }
  const decision = cooldownAutoResumeDecision(intent)
  if (decision === 'waiting_for_deadline' || decision === 'waiting_for_busy_task' ||
    decision === 'already_starting' || decision === 'blocked') return false
  if (decision === 'stale_batch' || decision === 'stale_account') {
    traceSelectionCooldown('renderer_auto_resume_intent_stale', intent.batchId, {
      decision, intentAccountId: intent.accountId,
      currentBatchId: recoveryBatch.value?.batchId ?? null,
      pendingAccountIds: currentAutoResumeState().pendingAccountIds
    })
    cooldownAutoResumeIntent.value = null
    return false
  }
  if (selectionAutoResumeTimer !== null) return true
  const batchId = intent.batchId
  const resumeAccountId = intent.accountId
  selectionAutoResumeTimer = window.setTimeout(() => {
    selectionAutoResumeTimer = null
    if (selectionViewUnmounted) {
      if (batchId) traceSelectionCooldown('renderer_auto_resume_skipped', batchId, { reason: 'view_unmounted' })
      return
    }
    const latestIntent = cooldownAutoResumeIntent.value
    if (manualPausePending()) return
    const latestDecision = latestIntent ? cooldownAutoResumeDecision(latestIntent) : 'stale_account'
    if (!latestIntent || latestDecision !== 'start') {
      if (batchId) traceSelectionCooldown('renderer_auto_resume_skipped', batchId, {
        reason: 'intent_changed_before_callback', decision: latestDecision,
        intent: latestIntent ?? null, ...currentAutoResumeState()
      })
      if (latestIntent && (latestDecision === 'stale_batch' || latestDecision === 'stale_account' || latestDecision === 'blocked')) {
        cooldownAutoResumeIntent.value = null
        acknowledgeSelectionCooldownEvent({ batchId, deadline: latestIntent.deadline })
      }
      return
    }
    const batch = recoveryBatch.value
    if (!batch || batch.batchId !== batchId) {
      if (batchId) traceSelectionCooldown('renderer_auto_resume_skipped', batchId, {
        reason: 'batch_changed_before_callback', currentBatchId: batch?.batchId ?? null
      })
      return
    }
    const pendingIds = batch.accounts
      .filter((account) => account.state !== 'completed' && !requiresManualAccountRecovery(account))
      .map((account) => account.accountId)
    if (!pendingIds.includes(resumeAccountId)) {
      traceSelectionCooldown('renderer_auto_resume_skipped', batchId, {
        reason: 'rate_limited_account_not_pending', rateLimitedAccountId: resumeAccountId,
        pendingAccountIds: pendingIds
      })
      cooldownAutoResumeIntent.value = null
      acknowledgeSelectionCooldownEvent({ batchId, deadline: latestIntent.deadline })
      return
    }
    if (latestIntent.awaitingExpiryAck) {
      acknowledgeSelectionCooldownEvent({ batchId, deadline: latestIntent.deadline }, true)
    }
    cooldownAutoResumeIntent.value = { ...latestIntent, phase: 'starting' }
    autoResumeAccountId.value = resumeAccountId
    traceSelectionCooldown('renderer_auto_resume_started', batchId, {
      rateLimitedAccountId: resumeAccountId, pendingAccountIds: pendingIds,
      deadline: latestIntent.deadline, priorBatchState: batch.state,
      cooldownArmed: selectionCooldownArmed.value
    })
    automaticResumeBatchId = batch.batchId
    automaticResumeAccountId = resumeAccountId
    recoverySelectionBatchId.value = batch.batchId
    recoverySelectedAccountIds.value = pendingIds
    void startSelection()
  }, 0)
  return true
}

watch([
  selectionCooldownArmed,
  selectionCooldownRemaining,
  busy,
  autoResumeAccountId,
  cooldownAutoResumeIntent,
  loginPreflight,
  () => recoveryBatch.value?.batchId,
  () => recoveryBatch.value?.state,
  () => recoveryBatch.value?.accounts.map((account) => `${account.accountId}:${account.state}`).join('|')
], scheduleCooldownAutoResume, { flush: 'post' })

function reportSelectionProgress(
  accountId: number,
  stage: string,
  update: Partial<SelectionProgressState> = {}
): void {
  const current = selectionProgress.value
  const accountName = accounts.value.find((account) => account.id === accountId)?.name ?? `账号 ${accountId}`
  selectionProgress.value = {
    ...(current ?? {
      state: 'running' as const,
      mode: 'batch' as const,
      accountId,
      accountName,
      accountIndex: 1,
      accountTotal: 1,
      completedAccounts: 0,
      stage,
      message: '',
      stepIndex: null,
      stepTotal: null,
      stepUnit: '',
      itemIndex: null,
      itemTotal: null,
      percent: null
    }),
    ...update,
    accountId,
    accountName,
    stage,
    message: update.message ?? '',
    stepIndex: update.stepIndex ?? null,
    stepTotal: update.stepTotal ?? null,
    stepUnit: update.stepUnit ?? '',
    itemIndex: update.itemIndex ?? null,
    itemTotal: update.itemTotal ?? null,
    percent: update.percent ?? null,
    indeterminate: update.indeterminate ?? false
  }
}

function flushSelectionProgressUpdate(): void {
  if (selectionProgressFlushTimer !== null) window.clearTimeout(selectionProgressFlushTimer)
  selectionProgressFlushTimer = null
  const update = pendingSelectionProgressUpdate
  pendingSelectionProgressUpdate = null
  if (update && props.active) update()
}

function queueSelectionProgressUpdate(update: () => void): void {
  pendingSelectionProgressUpdate = update
  if (!props.active || selectionProgressFlushTimer !== null) return
  // 多个平台进度事件合并为每 250ms 最多一次 UI 更新，减少整页虚拟 DOM 比对。
  selectionProgressFlushTimer = window.setTimeout(flushSelectionProgressUpdate, 250)
}
const candidates = ref<SelectionCandidate[]>([])
const previewPage = useProductListPage(candidates)
const { items: visibleCandidates, bind: previewPager, list: previewList } = previewPage
const categoryRecommendations = ref<Array<{ categoryId: string; highScoreCount: number; averageScore: number }>>([])
const previewAccountId = ref<number | null>(null)
const candidateSelectionCustomized = ref(false)
const previewCandidatePool = ref<{
  createdByAccountId: number
  filterFingerprint: string
  visibilityFingerprint: string
  dataCapturedAt: string
  plan: AccountCandidatePlan
} | null>(null)
const previewCandidatePoolCount = ref(0)
const accountId = ref<number | null>(props.initialAccountId)
const activeTab = ref<'通用设置' | '账号个性化'>(props.initialAccountId === null ? '通用设置' : '账号个性化')
const selectionSettingsDialogOpen = ref(false)
const categories = ref<CategoryNode[]>([])
const liveCategoryRoots = ref<CategoryNode[]>([])
const filterGroups = ref<Record<string, FilterField[]>>({})
const featureOptions = ref<string[]>([])
const filterCatalogData = ref<Record<string, unknown>>({})
const filterCatalogUpdatedAt = ref('')
const defaultDownloadRoot = ref('')
const browserVisible = ref(false)
const settingsScrollRef = ref<HTMLElement | null>(null)
const settingsSections = [
  { key: 'target', label: '本批目标' },
  { key: 'pool', label: '候选池设置' },
  { key: 'filters', label: '商品筛选' },
  { key: 'advanced', label: '高级设置' }
] as const
type SelectionSettingsSection = typeof settingsSections[number]['key']
type SelectionListView = 'current' | 'history' | 'preview'
const selectionListView = ref<SelectionListView>('current')
const selectionDetailsOpen = ref(false)
const selectionManualAccounts = ref<Array<{ accountId: number; accountName: string; reasons: string[] }>>([])
const selectionManualLoadError = ref(false)
let selectionManualRequest = 0
watch([selectionDetailsOpen, () => recoveryBatch.value?.updatedAt, busy], async ([open]) => {
  const request = ++selectionManualRequest
  if (!open) return
  selectionManualLoadError.value = false
  try {
    const result = await runEngine('workflow_overview.py', ['--db', DB_PATH, '--selection-attention-only'])
    if (request !== selectionManualRequest) return
    if (result.ok !== true || !Array.isArray(result.selectionAttention)) throw new Error('账号待处理状态读取失败')
    selectionManualAccounts.value = result.selectionAttention as typeof selectionManualAccounts.value
  } catch {
    if (request === selectionManualRequest) selectionManualLoadError.value = true
  }
})
const settingsSection = ref<SelectionSettingsSection>('target')
const editingAccountPublishTargets = computed(() =>
  !props.dialogOnly && activeTab.value === '账号个性化' && settingsSection.value === 'target')

function showSelectionList(view: SelectionListView): void {
  selectionListView.value = view
  if (view === 'current') {
    const savedPageSize = readActivePoolPageSize()
    if (savedPageSize !== null && savedPageSize !== activePoolPageSize.value) {
      activePoolPageSize.value = savedPageSize
      activePoolPage.value = 1
      resetActivePoolScroll()
    }
  }
}

function showSettingsSection(section: SelectionSettingsSection): void {
  settingsSection.value = section
  settingsScrollRef.value?.scrollTo({ top: 0 })
}

function changeSettingsScope(scope: typeof activeTab.value): void {
  if (scope === activeTab.value) return
  activeTab.value = scope
  showSettingsSection('target')
}

const browserProfileKey = computed(() => accountId.value !== null ? `account-${accountId.value}` : 'general')
const global = reactive(structuredClone(DEFAULTS))
const globalFilterSettings = computed<SelectionFilterSettings>({
  get: () => ({
    candidateLimit: global.candidateLimit,
    filters: global.filters,
    poolPriority: global.poolPriority,
    poolFallback: global.poolFallback,
    sources: global.sources,
    thresholds: global.thresholds,
    trendPreference: global.trendPreference
  }),
  set: (value) => {
    const normalized = createSelectionFilterSettings(value)
    global.candidateLimit = normalized.candidateLimit
    global.filters = normalized.filters
    global.poolPriority = normalized.poolPriority
    global.poolFallback = normalized.poolFallback
    global.sources = normalized.sources
    global.thresholds = normalized.thresholds
    global.trendPreference = normalized.trendPreference
  }
})
const accountDraft = reactive({
  selectionMode: 'inherit' as 'inherit' | 'general' | 'category',
  categoryMode: 'inherit' as 'inherit' | 'auto' | 'manual',
  categorySelection: { level1: [] as string[], level2: [] as string[], level3: [] as string[] },
  excludedCategorySelection: { level1: [] as string[], level2: [] as string[], level3: [] as string[] },
  browserProfilePath: '',
  downloadPath: '',
  dailyQuotaOverride: { enabled: false, perAccountVideos: 50 }
})
const accountFilterOverridesEnabled = ref(false)
const accountFilterDraft = ref<SelectionFilterSettings>(createSelectionFilterSettings())
const accountPublishTargetOverride = ref<number | null>(null)
const savedAccountPublishTarget = ref<number | null>(null)
const loadedSettingsAccountId = ref<number | null>(null)
const readingSettingsAccountId = ref<number | null>(null)
let accountSettingsLoadVersion = 0
const accountSettingsReady = computed(() => accountId.value !== null && accountId.value === loadedSettingsAccountId.value)
interface AccountPublishTargetDraft {
  accountId: number
  savedTarget: number | null
  target: number | null
}
const accountPublishTargetDrafts = ref<AccountPublishTargetDraft[]>([])
const accountPublishTargetsLoading = ref(false)
const accountPublishTargetsError = ref('')
const accountPublishTargetRows = computed(() => {
  const drafts = new Map(accountPublishTargetDrafts.value.map((draft) => [draft.accountId, draft]))
  return selectionScopeAccounts.value.flatMap((account) => {
    const draft = drafts.get(account.id)
    return draft ? [{ account, draft }] : []
  })
})
const changedAccountPublishTargets = computed(() => accountPublishTargetRows.value
  .map(({ draft }) => draft).filter((draft) => draft.target !== draft.savedTarget))
const selectionSettingsSaveDisabled = computed(() => busy.value || (
  activeTab.value === '账号个性化' && (editingAccountPublishTargets.value
    ? accountPublishTargetsLoading.value || Boolean(accountPublishTargetsError.value) || !changedAccountPublishTargets.value.length
    : !accountSettingsReady.value)
))
const selectionSettingsSaveLabel = computed(() => busy.value ? '保存中…' : activeTab.value === '通用设置'
  ? '保存默认设置' : editingAccountPublishTargets.value ? '保存账号目标' : '保存账号设置')
const savedAccountPaths = reactive({ browserProfilePath: '', downloadPath: '' })
const accountPathsHaveUnsavedChanges = computed(() => accountSettingsReady.value && (
  accountDraft.browserProfilePath !== savedAccountPaths.browserProfilePath ||
  accountDraft.downloadPath !== savedAccountPaths.downloadPath
))
const bannedWordsText = ref(DEFAULT_BANNED_WORDS.join('\n'))
const bannedWordsDialogOpen = ref(false)

function runEngine(
  script: string,
  args: string[],
  stdinJson?: unknown,
  timeoutMs = 30_000,
  onProgress?: (event: EngineEventPayload) => void
): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    let settled = false
    let taskId: string | null = null
    let timedOut = false
    let timeoutId: number | null = null
    const pendingEvents: EngineEventPayload[] = []
    let off: () => void = () => undefined
    const finish = (callback: () => void): void => {
      if (settled) return
      settled = true
      if (timeoutId !== null) window.clearTimeout(timeoutId)
      off()
      callback()
    }
    const handleEvent = (event: EngineEventPayload): void => {
      if (event.taskId !== taskId) return
      if (event.type === 'stage') onProgress?.(event)
      if (event.type === 'result') finish(() => resolve((event.data ?? {}) as Record<string, unknown>))
      if (event.type === 'error') finish(() => reject(new Error(event.message ?? '引擎执行失败')))
    }
    off = window.api.engine.onEvent((event) => {
      if (!taskId) pendingEvents.push(event)
      else handleEvent(event)
    })
    timeoutId = window.setTimeout(() => {
      timedOut = true
      if (taskId) void window.api.engine.cancel(taskId).catch(() => undefined)
      const operation = script === 'selection_settings.py' && args.includes('quota')
        ? '读取账号剩余配额'
        : script === 'publish_queue.py' && args.includes('product-locks')
          ? '检查商品发布记录'
          : script === 'selection_recovery.py'
            ? '读写选品批次记录'
            : script
      finish(() => reject(new Error(`${operation}超时（${Math.round(timeoutMs / 1000)} 秒）；已请求停止引擎任务，请先检查选品记录再重试。`)))
    }, timeoutMs)
    // Electron IPC 使用结构化克隆；Vue 的 reactive/ref 对象不能直接跨进程传递。
    const plainStdinJson = stdinJson === undefined ? undefined : JSON.parse(JSON.stringify(stdinJson)) as unknown
    void window.api.engine.run({ script, args, stdinJson: plainStdinJson }).then((reply) => {
      if (!reply.taskId) finish(() => reject(new Error(reply.error ?? '引擎任务启动失败')))
      else {
        taskId = reply.taskId
        if (timedOut) {
          void window.api.engine.cancel(taskId).catch(() => undefined)
          return
        }
        pendingEvents.splice(0).forEach(handleEvent)
      }
    }).catch((cause) => finish(() => reject(cause)))
  })
}

interface ProductPublishLock {
  productId: string
  productName?: string
  taskIds: number[]
  queueStatuses: string[]
  platformStatuses: string[]
  scheduleTimes: string[]
  permanentFailures: boolean[]
  legacyPlatformQuota: boolean[]
  autoPublish: boolean[]
  deferredSubmissions: boolean[]
  cartRowRetryPending: boolean[]
  cartRowRetryFailed: boolean[]
  speechModelWaiting?: boolean[]
}

async function loadProductPublishLocks(accountId: number, productIds: readonly string[]): Promise<Map<string, ProductPublishLock>> {
  const uniqueProductIds = [...new Set(productIds.map(String).map((value) => value.trim()).filter(Boolean))]
  if (!uniqueProductIds.length) return new Map()
  const result = await runEngine('publish_queue.py', [
    '--db', DB_PATH, 'product-locks', '--account-id', String(accountId),
    '--product-ids-json', JSON.stringify(uniqueProductIds)
  ])
  if (result.ok !== true) throw new Error(String(result.error ?? '读取账号商品发布状态失败，已停止选品'))
  const locks = Array.isArray(result.locks) ? result.locks as ProductPublishLock[] : []
  return new Map(locks
    .filter((lock) => typeof lock.productId === 'string' && lock.productId.length > 0)
    .map((lock) => [lock.productId, lock]))
}

async function refreshBatchPublishCheckpoints(account: SelectionRecoveryAccount): Promise<boolean> {
  const items = (account.completed ?? []).filter((item) => item.cartAdded === true &&
    Number.isInteger(item.publishQueueTaskId) && ![38, 39, 42].includes(Number(item.publishQueueTaskId)))
  if (!items.length) return false
  const locks = await loadProductPublishLocks(account.accountId, items.map((item) => String(item.productId ?? '')))
  let changed = false
  for (const item of items) {
    const lock = locks.get(String(item.productId ?? ''))
    const queueId = Number(item.publishQueueTaskId)
    if (!lock) continue
    const index = lock.taskIds.indexOf(queueId)
    if (index < 0) continue
    const queueStatus = lock.queueStatuses[index]
    let platformStatus = lock.platformStatuses[index]
    let scheduleAt = lock.scheduleTimes?.[index] ?? ''
    const permanentFailure = lock.permanentFailures?.[index] === true
    if (lock.legacyPlatformQuota?.[index] && lock.autoPublish?.[index] && queueStatus === 'scheduled') {
      const restored = await runEngine('publish_queue.py', [
        '--db', DB_PATH, 'pre-submit-block', '--id', String(queueId), '--from-status', 'needs_review',
        '--result', 'platform_quota', '--error', ''
      ])
      if (restored.ok === true && restored.id === queueId && restored.platformStatus === 'not_uploaded' &&
          typeof restored.scheduleAt === 'string') {
        platformStatus = 'not_uploaded'
        scheduleAt = restored.scheduleAt
      }
    }
    const ready = queueStatus === 'scheduled' &&
      (platformStatus === 'not_uploaded' || lock.deferredSubmissions?.[index] === true) && lock.autoPublish?.[index] === true &&
      Number.isFinite(Date.parse(scheduleAt)) && Date.parse(scheduleAt) <= Date.now() &&
      typeof item.video9x16 === 'string' && Boolean(item.video9x16.trim())
    const status = platformStatus === 'not_uploaded' ? queueStatus : platformStatus
    const cartRowRetryPending = lock.cartRowRetryPending?.[index] === true
    const cartRowRetryFailed = lock.cartRowRetryFailed?.[index] === true
    if (item.publishQueueStatus !== status || item.publishScheduleAt !== scheduleAt ||
        item.publishPermanentFailure !== permanentFailure || item.batchVideoReady !== ready ||
        (item.publishCartRowRetryPending === true) !== cartRowRetryPending ||
        (item.publishCartRowRetryFailed === true) !== cartRowRetryFailed ||
        item.publishSpeechModelWaiting === true) {
      Object.assign(item, { publishQueueStatus: status, publishScheduleAt: scheduleAt,
        publishPermanentFailure: permanentFailure, batchVideoReady: ready,
        publishCartRowRetryPending: cartRowRetryPending, publishCartRowRetryFailed: cartRowRetryFailed,
        publishSpeechModelWaiting: false })
      changed = true
    }
    if ((platformStatus === 'published' || platformStatus === 'not_uploaded') && (item.publishQueueError || item.publishQueueUnknown)) {
      delete item.publishQueueError
      delete item.publishQueueUnknown
      changed = true
    }
  }
  return changed
}

function productPublishLockLabel(lock: Pick<ProductPublishLock, 'taskIds' | 'platformStatuses'>): string {
  const taskIds = Array.isArray(lock.taskIds) ? lock.taskIds : []
  const platformStatuses = Array.isArray(lock.platformStatuses) ? lock.platformStatuses : []
  const taskText = taskIds.length ? `队列任务 #${taskIds.join('、')}` : '已有发布队列任务'
  const published = platformStatuses.includes('published') ? '已发布' : '正在处理或等待发布'
  return `本账号${published}（${taskText}），本次已跳过`
}

function duplicateProductSkipItems(
  candidates: readonly SelectionCandidate[],
  locks: ReadonlyMap<string, ProductPublishLock>
): Array<Record<string, unknown>> {
  return candidates.flatMap((candidate) => {
    const lock = locks.get(candidate.productId)
    if (!lock) return []
    return [{
      productId: candidate.productId,
      title: candidate.title,
      skipped: true,
      cartAdded: false,
      status: productPublishLockLabel(lock),
      publishQueueTaskIds: lock.taskIds
    }]
  })
}

async function logDuplicateProductSkips(
  accountId: number,
  items: readonly Record<string, unknown>[],
  recovery?: SelectionRecoveryHooks
): Promise<void> {
  await recovery?.logEvents(items.map((item) => {
    const productId = String(item.productId ?? '')
    const taskIds = Array.isArray(item.publishQueueTaskIds) ? item.publishQueueTaskIds.map(String) : []
    return {
      stage: '选品去重', code: 'DOUYIN_PRODUCT_ALREADY_QUEUED',
      message: conciseFailureMessage(item.status),
      detail: `账号 ${accountId} 的商品 ${productId} 已关联发布任务：${taskIds.join(', ')}`,
      productId,
      productTitle: String(item.title ?? '')
    }
  }))
}

/** 在 Vue 渲染上下文中先去掉响应式代理，再跨 contextBridge 调用 preload。 */
function toPlainSelectionPayload<T>(value: T): T {
  const serialized = JSON.stringify(value)
  if (serialized === undefined) throw new Error('百应选品参数无法转换为普通数据。')
  return JSON.parse(serialized) as T
}

async function runRecovery(args: string[], stdinJson?: unknown): Promise<Record<string, unknown>> {
  const result = await runEngine('selection_recovery.py', ['--db', DB_PATH, ...args], stdinJson)
  if (args[0] === 'batch' && args[1] === 'pool-save' && typeof result.error === 'string' && result.error.trim()) {
    throw new Error(result.error)
  }
  return result
}

function requireRecoveryBatchResult(result: Record<string, unknown>, batchId: string): SelectionRecoveryBatch {
  if (typeof result.error === 'string' && result.error.trim()) throw new Error(result.error)
  const updated = result.batch as SelectionRecoveryBatch | undefined
  if (!updated || updated.batchId !== batchId || !updated.payload ||
      typeof updated.payload !== 'object' || Array.isArray(updated.payload) || !Array.isArray(updated.accounts)) {
    throw new Error('恢复选品时未收到当前批次的有效检查点，请查看选品记录。')
  }
  return updated
}

function conciseFailureMessage(value: unknown): string {
  if (value === null || value === undefined || (typeof value === 'string' && !value.trim())) return ''
  const normalized = toUserSelectionMessage(value).replace(/\s+/g, ' ').trim()
  return normalized.length > 260 ? normalized.slice(0, 257) + '…' : normalized
}

function cloneDefault(): typeof DEFAULTS {
  return structuredClone(DEFAULTS)
}

function normalizeCategories(value: unknown): CategoryNode[] {
  if (!Array.isArray(value)) return []
  return value.flatMap((item) => {
    if (!item || typeof item !== 'object') return []
    const record = item as Record<string, unknown>
    const id = String(record.id ?? '')
    const name = String(record.name ?? '')
    if (!id || !name) return []
    return [{ id, name, children: normalizeCategories(record.children) }]
  })
}

const CATEGORY_PATH_SEPARATOR = '__RC_CASCADER_SPLIT__'

function sameCategoryId(left: string, right: string): boolean {
  if (left === right) return true
  const leftHasPath = left.includes(CATEGORY_PATH_SEPARATOR)
  const rightHasPath = right.includes(CATEGORY_PATH_SEPARATOR)
  if (leftHasPath === rightHasPath) return false
  return leftHasPath
    ? left.endsWith(`${CATEGORY_PATH_SEPARATOR}${right}`)
    : right.endsWith(`${CATEGORY_PATH_SEPARATOR}${left}`)
}

function mergeCategoryTrees(primary: CategoryNode[], fallback: CategoryNode[]): CategoryNode[] {
  const merged: CategoryNode[] = []
  const addNode = (node: CategoryNode): void => {
    const current = merged.find((item) => sameCategoryId(item.id, node.id))
    if (!current) {
      const copy = { ...node, children: mergeCategoryTrees(node.children, []) }
      merged.push(copy)
      return
    }
    // 实时百应目录使用带父路径 ID；旧缓存可能只有短 ID，保留实时路径以便精准应用筛选。
    if (node.id.includes(CATEGORY_PATH_SEPARATOR) && !current.id.includes(CATEGORY_PATH_SEPARATOR)) {
      current.id = node.id
    }
    current.name = node.name
    current.children = mergeCategoryTrees(current.children, node.children)
  }
  primary.forEach(addNode)
  fallback.forEach(addNode)
  return merged
}

function normalizeCategorySelection(
  selection: { level1: string[]; level2: string[]; level3: string[] },
  tree: CategoryNode[]
): { level1: string[]; level2: string[]; level3: string[] } {
  const resolveIds = (ids: string[], options: CategoryNode[]): string[] => [...new Set(ids.map((id) =>
    options.find((item) => sameCategoryId(item.id, id))?.id ?? id
  ))]
  const level1 = resolveIds(selection.level1, tree)
  const selectedRoots = new Set(level1)
  const secondOptions = tree.filter((node) => selectedRoots.has(node.id)).flatMap((node) => node.children)
  const level2 = resolveIds(selection.level2, secondOptions)
  const selectedSecond = new Set(level2)
  const thirdOptions = secondOptions.filter((node) => selectedSecond.has(node.id)).flatMap((node) => node.children)
  const level3 = resolveIds(selection.level3, thirdOptions)
  return { level1, level2, level3 }
}

function normalizeExcludedCategorySelection(
  selection: { level1: string[]; level2: string[]; level3: string[] }, tree: CategoryNode[]
): { level1: string[]; level2: string[]; level3: string[] } {
  const levels = [tree, tree.flatMap((root) => root.children), tree.flatMap((root) => root.children.flatMap((second) => second.children))]
  const resolve = (id: string, options: CategoryNode[]): string => {
    const exact = options.find((item) => item.id === id)
    if (exact) return exact.id
    const matches = options.filter((item) => sameCategoryId(item.id, id))
    return matches.length === 1 ? matches[0].id : id
  }
  return {
    level1: [...new Set(selection.level1.map((id) => resolve(id, levels[0])))],
    level2: [...new Set(selection.level2.map((id) => resolve(id, levels[1])))],
    level3: [...new Set(selection.level3.map((id) => resolve(id, levels[2])))]
  }
}

function normalizeCurrentCategorySelections(): void {
  global.categorySelection = normalizeCategorySelection(global.categorySelection, categories.value)
  global.excludedCategorySelection = normalizeExcludedCategorySelection(global.excludedCategorySelection, categories.value)
  accountDraft.categorySelection = normalizeCategorySelection(accountDraft.categorySelection, categories.value)
  accountDraft.excludedCategorySelection = normalizeExcludedCategorySelection(accountDraft.excludedCategorySelection, categories.value)
}

function pruneExcludedCategorySelectionToCatalog(
  selection: { level1: string[]; level2: string[]; level3: string[] }, tree: CategoryNode[]
): { selection: { level1: string[]; level2: string[]; level3: string[] }; removed: number } {
  const normalized = normalizeExcludedCategorySelection(selection, tree)
  const levels = [tree, tree.flatMap((root) => root.children), tree.flatMap((root) => root.children.flatMap((second) => second.children))]
  const valid = (id: string, options: CategoryNode[]): boolean => options.some((item) => item.id === id)
  const next = {
    level1: normalized.level1.filter((id) => valid(id, levels[0])),
    level2: normalized.level2.filter((id) => valid(id, levels[1])),
    level3: normalized.level3.filter((id) => valid(id, levels[2]))
  }
  const before = selection.level1.length + selection.level2.length + selection.level3.length
  const after = next.level1.length + next.level2.length + next.level3.length
  return { selection: next, removed: Math.max(0, before - after) }
}

function pruneCategorySelectionToCatalog(
  selection: { level1: string[]; level2: string[]; level3: string[] },
  tree: CategoryNode[]
): { selection: { level1: string[]; level2: string[]; level3: string[] }; removed: number } {
  const resolveIds = (ids: string[], options: CategoryNode[]): string[] => [...new Set(ids
    .map((id) => options.find((item) => sameCategoryId(item.id, id))?.id)
    .filter((id): id is string => Boolean(id)))]
  const level1 = resolveIds(selection.level1, tree)
  const selectedRoots = new Set(level1)
  const secondOptions = tree.filter((node) => selectedRoots.has(node.id)).flatMap((node) => node.children)
  const level2 = resolveIds(selection.level2, secondOptions)
  const selectedSeconds = new Set(level2)
  const thirdOptions = secondOptions.filter((node) => selectedSeconds.has(node.id)).flatMap((node) => node.children)
  const level3 = resolveIds(selection.level3, thirdOptions)
  const next = { level1, level2, level3 }
  const beforeCount = selection.level1.length + selection.level2.length + selection.level3.length
  const afterCount = level1.length + level2.length + level3.length
  return { selection: next, removed: Math.max(0, beforeCount - afterCount) }
}

function pruneCurrentCategorySelections(): number {
  const globalResult = pruneCategorySelectionToCatalog(global.categorySelection, categories.value)
  const globalExcludedResult = pruneExcludedCategorySelectionToCatalog(global.excludedCategorySelection, categories.value)
  const accountResult = pruneCategorySelectionToCatalog(accountDraft.categorySelection, categories.value)
  const accountExcludedResult = pruneExcludedCategorySelectionToCatalog(accountDraft.excludedCategorySelection, categories.value)
  global.categorySelection = globalResult.selection
  global.excludedCategorySelection = globalExcludedResult.selection
  accountDraft.categorySelection = accountResult.selection
  accountDraft.excludedCategorySelection = accountExcludedResult.selection
  return globalResult.removed + globalExcludedResult.removed + accountResult.removed + accountExcludedResult.removed
}

async function loadGlobal(): Promise<void> {
  const result = await runEngine('selection_settings.py', ['--db', DB_PATH, 'get'])
  const settings = (result.settings ?? {}) as Record<string, unknown>
  const savedThresholds = (settings.thresholds ?? {}) as Record<string, unknown>
  commissionRuleMigrationRequired.value = savedThresholds.commissionRate != null && settings.commissionRateRule !== 'minimum'
  Object.assign(global, cloneDefault(), settings)
  global.commissionRateRule = 'minimum'
  global.candidatePoolTarget = Number.isInteger(Number(settings.candidatePoolTarget)) &&
    Number(settings.candidatePoolTarget) >= 1 && Number(settings.candidatePoolTarget) <= 2000
    ? Number(settings.candidatePoolTarget) : cloneDefault().candidatePoolTarget
  global.candidatePoolMode = settings.candidatePoolMode === 'quota' ? 'quota' : 'total'
  global.candidatePoolQuotas = Array.isArray(settings.candidatePoolQuotas)
    ? settings.candidatePoolQuotas.filter((item): item is CandidatePoolQuotaRule =>
      Boolean(item && typeof item === 'object' && typeof item.id === 'string' && typeof item.categoryId === 'string' && Array.isArray(item.categoryPath)))
    : []
  global.candidateCollectorAccountIds = Array.isArray(settings.candidateCollectorAccountIds)
    ? [...new Set(settings.candidateCollectorAccountIds.map(Number).filter((id) => Number.isSafeInteger(id) && id > 0))]
    : []
  {
    const shareLimit = Number(settings.candidateCollectorShareLimit)
    global.candidateCollectorShareLimit = Number.isInteger(shareLimit) && shareLimit >= 1
      ? shareLimit : cloneDefault().candidateCollectorShareLimit
  }
  global.selectionMode = settings.selectionMode === 'category' ? 'category' : 'general'
  global.categoryMode = settings.categoryMode === 'manual' ? 'manual' : 'auto'
  const cat = (settings.categorySelection ?? {}) as Record<string, string[]>
  global.categorySelection = {
    level1: [...(cat.level1 ?? [])], level2: [...(cat.level2 ?? [])], level3: [...(cat.level3 ?? [])]
  }
  const excludedCat = (settings.excludedCategorySelection ?? {}) as Record<string, string[]>
  global.excludedCategorySelection = {
    level1: [...(excludedCat.level1 ?? [])], level2: [...(excludedCat.level2 ?? [])], level3: [...(excludedCat.level3 ?? [])]
  }
  const savedProductFilters = { ...((settings.filters as Record<string, Record<string, unknown>> | undefined)?.product ?? {}) }
  const savedDeliveryFilters = { ...((settings.filters as Record<string, Record<string, unknown>> | undefined)?.delivery ?? {}) }
  delete savedDeliveryFilters['佣金区间']
  delete savedProductFilters['佣金区间']
  global.filters = {
    delivery: savedDeliveryFilters,
    product: savedProductFilters,
    features: Array.isArray((settings.filters as Record<string, unknown> | undefined)?.features)
      ? [...((settings.filters as Record<string, unknown[]>).features as string[])]
      : Object.entries(((settings.filters as Record<string, Record<string, unknown>> | undefined)?.features ?? {}))
        .filter(([, selected]) => Boolean(selected)).map(([label]) => label)
  }
  global.thresholds = { ...cloneDefault().thresholds, ...((settings.thresholds as typeof global.thresholds | undefined) ?? {}) }
  global.execution = { ...cloneDefault().execution, ...((settings.execution as typeof global.execution | undefined) ?? {}) }
  global.execution.publishMode = '自动'
  const savedQuota = (settings.quota ?? {}) as Record<string, unknown>
  const defaultQuota = cloneDefault().quota
  const positiveQuota = (value: unknown, fallback: number): number => {
    const parsed = Number(value)
    return Number.isInteger(parsed) && parsed >= 1 ? parsed : fallback
  }
  global.quota = {
    perProductVideos: positiveQuota(savedQuota.perProductVideos, defaultQuota.perProductVideos),
    perAccountVideos: positiveQuota(savedQuota.perAccountVideos, defaultQuota.perAccountVideos)
  }
  global.poolPriority = [...((settings.poolPriority as string[] | undefined) ?? cloneDefault().poolPriority)]
  global.sources = createSelectionFilterSettings(settings).sources
  global.bannedWords = Array.from(new Set([
    ...((settings.bannedWords as string[] | undefined) ?? DEFAULT_BANNED_WORDS),
    ...SUPERSTITION_BANNED_WORDS
  ]))
  bannedWordsText.value = global.bannedWords.join('\n')
  categories.value = mergeCategoryTrees(normalizeCategories(result.categories), [])
  normalizeCurrentCategorySelections()
}

async function loadAccounts(): Promise<void> {
  const result = await runEngine('account_manager.py', ['--db', DB_PATH, 'account-list'])
  accounts.value = (result.accounts ?? []) as AccountRow[]
  for (const account of accounts.value) {
    accountStatuses[account.id] = account.status === 'active' ? '待执行' : '已停用'
  }
  if (accountId.value === null || !isSelectionAccountInScope(accountId.value)) {
    const allowedAccounts = selectionScopeAccounts.value
    accountId.value = allowedAccounts.find((account) => account.status === 'active')?.id ?? allowedAccounts[0]?.id ?? null
  }
}

async function refreshSelectionAccounts(announce = true): Promise<void> {
  if (busy.value) return
  busy.value = true
  if (announce) error.value = ''
  try {
    await loadAccounts()
    if (announce) {
      notice.value = `账号列表已刷新：${accounts.value.length} 个。未保存的通用设置保持不变；新账号可继承通用设置，也可单独覆盖。`
    }
    if (editingAccountPublishTargets.value) await loadAccountPublishTargets()
  } catch (cause) {
    const message = `刷新账号列表失败：${String(cause instanceof Error ? cause.message : cause)}`
    if (announce || !error.value) error.value = message
    else notice.value = message
  } finally {
    busy.value = false
  }
}

function validAccountPublishTarget(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1 && value <= 10
}

async function loadAccountPublishTargets(): Promise<void> {
  if (accountPublishTargetsLoading.value) return
  accountPublishTargetsLoading.value = true
  accountPublishTargetsError.value = ''
  try {
    const result = await runEngine('selection_settings.py', ['--db', DB_PATH, 'publish-targets', 'list'])
    if (result.ok !== true || !Array.isArray(result.targets)) throw new Error('读取账号发布目标失败')
    const savedRows = result.targets as Array<{ accountId: number; target: number | null }>
    const previous = new Map(accountPublishTargetDrafts.value.map((draft) => [draft.accountId, draft]))
    let changedExternally = false
    accountPublishTargetDrafts.value = savedRows.map(({ accountId, target }) => {
      const draft = previous.get(accountId)
      if (draft && draft.savedTarget === target) return draft
      if (draft && draft.target !== draft.savedTarget && draft.target !== target) changedExternally = true
      return { accountId, savedTarget: target, target }
    })
    if (changedExternally) notice.value = '部分账号的发布目标已有更新，已显示最新值。请核对后再保存。'
  } catch (cause) {
    accountPublishTargetsError.value = String(cause instanceof Error ? cause.message : cause)
  } finally {
    accountPublishTargetsLoading.value = false
  }
}

async function saveAccountPublishTargets(): Promise<boolean> {
  if (selectionSettingsSaveDisabled.value) return false
  const changes = changedAccountPublishTargets.value.map(({ accountId, target, savedTarget }) => ({
    accountId, target, expectedTarget: savedTarget
  }))
  const invalid = changes.find((change) => change.target !== null && !validAccountPublishTarget(change.target))
  if (invalid) {
    const name = selectionScopeAccounts.value.find((account) => account.id === invalid.accountId)?.name ?? invalid.accountId
    error.value = name + '的发布目标须填写 1–10 的整数。'
    return false
  }
  busy.value = true
  error.value = ''
  try {
    const result = await runEngine('selection_settings.py', ['--db', DB_PATH, 'publish-targets', 'save'],
      changes)
    if (result.ok !== true || !Array.isArray(result.targets) || result.targets.length !== changes.length) {
      throw new Error('未收到完整的账号目标保存结果，请刷新后核对')
    }
    const saved = new Map((result.targets as Array<{ accountId: number; target: number | null }>)
      .map(({ accountId, target }) => [accountId, target]))
    if (changes.some((change) => !saved.has(change.accountId) || saved.get(change.accountId) !== change.target)) {
      throw new Error('账号目标保存回执与本次设置不一致，请刷新后核对')
    }
    for (const draft of accountPublishTargetDrafts.value) {
      const target = saved.get(draft.accountId)
      if (target === undefined) continue
      draft.savedTarget = target
      draft.target = target
      if (draft.accountId === accountId.value) {
        accountPublishTargetOverride.value = target
        savedAccountPublishTarget.value = target
      }
    }
    notice.value = '已保存 ' + changes.length + ' 个账号的发布目标，新建批次时生效。'
    return true
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
    return false
  } finally {
    busy.value = false
  }
}

function editAccountFiltersFromTarget(id: number): void {
  accountId.value = id
  showSettingsSection('filters')
}

async function loadAccountSettings(): Promise<void> {
  const id = accountId.value
  const version = ++accountSettingsLoadVersion
  loadedSettingsAccountId.value = null
  readingSettingsAccountId.value = id
  if (id === null) return
  const isCurrentRequest = () => accountId.value === id && version === accountSettingsLoadVersion
  let result: Record<string, unknown>
  try {
    result = await runEngine('selection_settings.py', ['--db', DB_PATH, 'get', '--account-id', String(id)])
  } catch (cause) {
    if (isCurrentRequest()) throw cause
    return
  } finally {
    if (version === accountSettingsLoadVersion) readingSettingsAccountId.value = null
  }
  if (!isCurrentRequest()) return
  const settings = result.settings as { account?: Record<string, unknown>; inherited?: boolean } | undefined
  const value = settings?.account ?? {}
  accountDraft.selectionMode = value.selectionMode === 'general' || value.selectionMode === 'category'
    ? value.selectionMode : 'inherit'
  accountDraft.categoryMode = value.categoryMode === 'auto' || value.categoryMode === 'manual'
    ? value.categoryMode
    : 'inherit'
  const selected = (value.categorySelection ?? {}) as Record<string, string[]>
  accountDraft.categorySelection = {
    level1: [...(selected.level1 ?? [])], level2: [...(selected.level2 ?? [])], level3: [...(selected.level3 ?? [])]
  }
  const excluded = (value.excludedCategorySelection ?? global.excludedCategorySelection ?? {}) as Record<string, string[]>
  accountDraft.excludedCategorySelection = {
    level1: [...(excluded.level1 ?? [])], level2: [...(excluded.level2 ?? [])], level3: [...(excluded.level3 ?? [])]
  }
  accountDraft.categorySelection = normalizeCategorySelection(accountDraft.categorySelection, categories.value)
  accountDraft.excludedCategorySelection = normalizeExcludedCategorySelection(accountDraft.excludedCategorySelection, categories.value)
  accountDraft.browserProfilePath = String(value.browserProfilePath ?? '')
  accountDraft.downloadPath = String(value.downloadPath ?? '')
  const savedDailyQuota = (value.dailyQuotaOverride ?? {}) as Record<string, unknown>
  accountDraft.dailyQuotaOverride.enabled = savedDailyQuota.enabled === true
  const savedVideos = Number(savedDailyQuota.perAccountVideos)
  accountDraft.dailyQuotaOverride.perAccountVideos = Number.isInteger(savedVideos) && savedVideos >= 1
    ? savedVideos : global.quota.perAccountVideos
  const storedOverrides = value.filterOverrides
  const savedFilterOverrides = storedOverrides && typeof storedOverrides === 'object' && !Array.isArray(storedOverrides)
    ? storedOverrides as Record<string, unknown> : {}
  const rawTarget = savedFilterOverrides.candidateLimit
  const target = typeof rawTarget === 'string' && /^\d{1,3}$/.test(rawTarget.trim()) ? Number(rawTarget) : rawTarget
  accountPublishTargetOverride.value = validAccountPublishTarget(target) ? target : null
  savedAccountPublishTarget.value = accountPublishTargetOverride.value
  accountFilterOverridesEnabled.value = Object.keys(savedFilterOverrides)
    .some((key) => key !== 'candidateLimit' && key !== 'commissionRateRule')
  accountFilterDraft.value = createSelectionFilterSettings(
    accountFilterOverridesEnabled.value ? savedFilterOverrides : globalFilterSettings.value,
    globalFilterSettings.value
  )
  savedAccountPaths.browserProfilePath = accountDraft.browserProfilePath
  savedAccountPaths.downloadPath = accountDraft.downloadPath
  loadedSettingsAccountId.value = id
  if (settings?.inherited && !['in_progress', 'needs_retry'].includes(recoveryBatch.value?.state ?? '')) {
    notice.value = `账号「${accounts.value.find((a) => a.id === id)?.name ?? id}」尚未单独配置，将继承通用筛选设置。`
  }
}

function readVisibleAccountSettings(): void {
  if (error.value.startsWith('读取账号设置失败：')) error.value = ''
  void loadAccountSettings().catch((cause) => {
    error.value = '读取账号设置失败：' + String(cause instanceof Error ? cause.message : cause)
  })
}

async function reloadCatalog(): Promise<void> {
  try {
    const result = await runEngine('selection_settings.py', ['--db', DB_PATH, 'catalog', 'get'])
    const cached = normalizeCategories(result.categories)
    // 当前托管页面刚读取出的完整动态树优先；旧缓存的 ID 可能不含父级路径，不能覆盖实时子树。
    categories.value = liveCategoryRoots.value.length
      ? mergeCategoryTrees(liveCategoryRoots.value, cached)
      : mergeCategoryTrees(cached, [])
    normalizeCurrentCategorySelections()
  } catch {
    // 目录尚未被百应页面探针捕获时保留现有状态。
  }
}

async function loadCachedFilterCatalog(): Promise<void> {
  const result = await runEngine('selection_settings.py', ['--db', DB_PATH, 'catalog', 'filters-get'])
  const cached = result.filterCatalog as Record<string, unknown> | undefined
  if (!cached || !cached.filters || !cached.filterGroups) return
  const groups = cached.filterGroups as Record<string, FilterField[]>
  if (!Object.values(groups).some((items) => Array.isArray(items) && items.length)) return
  filterCatalogData.value = cached
  filterGroups.value = groups
  featureOptions.value = Array.isArray(cached.features) ? cached.features.map(String) : []
  filterCatalogUpdatedAt.value = String(cached.updatedAt ?? '')
}

async function refreshFilterCatalog(): Promise<void> {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const cachedSecondCount = categories.value.reduce((total, root) => total + root.children.length, 0)
    const cachedThirdCount = categories.value.reduce(
      (total, root) => total + root.children.reduce((count, child) => count + child.children.length, 0),
      0
    )
    const includeCategoryTree = categories.value.length === 0 || cachedSecondCount === 0 || cachedThirdCount === 0
    const result = await window.api.browser.inspectBaiyingSelection({
      profileKey: browserProfileKey.value,
      profilePath: accountDraft.browserProfilePath || undefined,
      includeCategoryTree
    })
    if (result.ok !== true) throw new Error(String(result.error ?? '读取百应筛选项失败'))
    const freshGroups = result.filterGroups as Record<string, FilterField[]> | undefined
    if (!freshGroups || !Object.values(freshGroups).some((items) => items.length)) {
      throw new Error('百应选品广场未显示筛选控件，请在托管 Chrome 打开选品广场后刷新。')
    }
    const cachedGroups = filterCatalogData.value.filterGroups as Record<string, FilterField[]> | undefined
    const groups = Object.fromEntries(Object.entries(freshGroups).map(([groupName, fields]) => [
      groupName,
      fields.map((field) => {
        if (field.options.length) return field
        const cached = cachedGroups?.[groupName]?.find((item) => item.label === field.label)
        return cached?.options.length ? { ...field, options: [...cached.options], multiple: cached.multiple } : field
      })
    ])) as Record<string, FilterField[]>
    filterGroups.value = groups
    const freshFeatures = Array.isArray(result.features) ? (result.features as string[]) : []
    const cachedFeatures = Array.isArray(filterCatalogData.value.features) ? filterCatalogData.value.features.map(String) : []
    featureOptions.value = freshFeatures.length ? freshFeatures : cachedFeatures
    const filterSummary = `百应筛选已同步：带货情况 ${groups['带货情况']?.length ?? 0} 项、商品信息 ${groups['商品信息']?.length ?? 0} 项、特色货品 ${featureOptions.value.length} 项。`
    const rootOptions = Array.isArray(result.categoryRoots)
      ? result.categoryRoots as Array<{ id: string; name: string; children?: Array<{ id: string; name: string; children?: Array<{ id: string; name: string }> }> }>
      : []
    const secondLevelCount = rootOptions.reduce((total, root) => total + (Array.isArray(root.children) ? root.children.length : 0), 0)
    const thirdLevelCount = rootOptions.reduce(
      (total, root) => total + (root.children ?? []).reduce((count, child) => count + (child.children ?? []).length, 0), 0
    )
    const hasFullRootSnapshot = rootOptions.length > 0 && secondLevelCount > 0 && thirdLevelCount > 0
    const categoryRootsForCache = includeCategoryTree && hasFullRootSnapshot ? rootOptions : categories.value
    const freshFilters = result.filters && typeof result.filters === 'object'
      ? result.filters as Record<string, unknown>
      : {}
    const cachedFilters = filterCatalogData.value.filters && typeof filterCatalogData.value.filters === 'object'
      ? filterCatalogData.value.filters as Record<string, unknown>
      : {}
    const mergedFilters: Record<string, unknown> = { ...cachedFilters, ...freshFilters }
    for (const [label, options] of Object.entries(freshFilters)) {
      if (Array.isArray(options) && options.length === 0 && Array.isArray(cachedFilters[label]) && cachedFilters[label].length) {
        mergedFilters[label] = cachedFilters[label]
      }
    }
    const savedCatalog = await runEngine('selection_settings.py', ['--db', DB_PATH, 'catalog', 'filters-save'], {
      filters: mergedFilters,
      filterGroups: groups,
      features: featureOptions.value,
      categoryRoots: categoryRootsForCache
    })
    filterCatalogData.value = (savedCatalog.filterCatalog as Record<string, unknown> | undefined) ?? {
      filters: mergedFilters, filterGroups: groups, features: featureOptions.value, categoryRoots: categoryRootsForCache
    }
    filterCatalogUpdatedAt.value = String(filterCatalogData.value.updatedAt ?? '')
    if (!includeCategoryTree) {
      notice.value = `${filterSummary}类目沿用本机完整缓存：${categories.value.length} 个一级、${cachedSecondCount} 个二级、${cachedThirdCount} 个三级。`
    } else if (hasFullRootSnapshot) {
      liveCategoryRoots.value = rootOptions.filter((root) => root.id && root.name).map((root) => ({
        id: String(root.id),
        name: String(root.name),
        children: (Array.isArray(root.children) ? root.children : []).map((child) => ({
            id: String(child.id),
            name: String(child.name),
            children: (Array.isArray(child.children) ? child.children : []).map((third) => ({
              id: String(third.id), name: String(third.name), children: []
            }))
          }))
      }))
      categories.value = liveCategoryRoots.value
      const removedSelections = pruneCurrentCategorySelections()
      await runEngine('selection_settings.py', ['--db', DB_PATH, 'catalog', 'save', '--mode', 'root-snapshot'], {
        mode: 'root-snapshot', categories: liveCategoryRoots.value
      })
      const pruned = await runEngine('selection_settings.py', ['--db', DB_PATH, 'catalog', 'selections-prune'])
      const secondCount = liveCategoryRoots.value.reduce((total, root) => total + root.children.length, 0)
      const thirdCount = liveCategoryRoots.value.reduce((total, root) => total + root.children.reduce((count, child) => count + child.children.length, 0), 0)
      const dbRemoved = Number(pruned.removedSelections ?? 0)
      notice.value = `${filterSummary}另同步百应实时类目 ${rootOptions.length} 个一级、${secondCount} 个二级、${thirdCount} 个三级；清理失效勾选 ${Math.max(removedSelections, dbRemoved)} 项。`
    } else {
      notice.value = `${filterSummary}但百应未返回完整三级类目，本机目录未覆盖；请稍后重新同步。`
    }
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
  } finally {
    busy.value = false
  }
}

function hasSelectedPlatformFilters(value: unknown): boolean {
  if (!value || typeof value !== 'object') return false
  const filters = value as Record<string, unknown>
  return Object.entries(filters).some(([group, configured]) => {
    if (group === 'features') {
      if (Array.isArray(configured)) return configured.some((item) => String(item).trim())
      return Boolean(configured && typeof configured === 'object' && Object.values(configured as Record<string, unknown>).some(Boolean))
    }
    if (!configured || typeof configured !== 'object') return false
    return Object.values(configured as Record<string, unknown>).some((item) =>
      Array.isArray(item) ? item.some((entry) => String(entry).trim()) : Boolean(item)
    )
  })
}

const level1Options = computed(() => categories.value)
const quotaCategoryOptions = computed(() => {
  const options: Array<{ id: string; path: string[]; label: string }> = []
  const visit = (nodes: CategoryNode[], path: string[], names: string[]): void => {
    for (const node of nodes) {
      const nextPath = [...path, node.id]
      const nextNames = [...names, node.name]
      options.push({ id: node.id, path: nextPath, label: nextNames.join(' / ') })
      if (nextPath.length < 3) visit(node.children ?? [], nextPath, nextNames)
    }
  }
  visit(categories.value, [], [])
  return options
})
const quotaPoolTarget = computed(() => global.candidatePoolQuotas.reduce((sum, rule) => sum + Number(rule.target || 0), 0))
const quotaSources = [
  { key: 'hotSpot', label: '热点趋势', enabledKey: 'hotSpotEnabled' },
  { key: 'allianceRank', label: '联盟榜单', enabledKey: 'allianceRankEnabled' },
  { key: 'selectionSquare', label: '选品广场', enabledKey: 'selectionSquareEnabled' }
] as const
const quotaAddDraft = reactive<Record<CandidatePoolQuotaRule['sourceKey'], {
  categoryPath: string; target: number; rankBoard: CandidatePoolQuotaRule['rankBoard']
}>>({
  hotSpot: { categoryPath: '', target: 10, rankBoard: '爆款榜' },
  allianceRank: { categoryPath: '', target: 10, rankBoard: '爆款榜' },
  selectionSquare: { categoryPath: '', target: 10, rankBoard: '爆款榜' }
})
const quotaEditorSource = ref<CandidatePoolQuotaRule['sourceKey'] | null>(null)
const quotaEditError = ref('')
function reportQuotaEditError(cause: unknown): void {
  quotaEditError.value = cause instanceof Error ? cause.message : String(cause)
  error.value = quotaEditError.value
}
function quotaSourceLabel(sourceKey: CandidatePoolQuotaRule['sourceKey']): string {
  return quotaSources.find((source) => source.key === sourceKey)?.label ?? sourceKey
}
function quotaCategoryOptionsForSource(sourceKey: CandidatePoolQuotaRule['sourceKey']) {
  return sourceKey === 'hotSpot'
    ? quotaCategoryOptions.value.filter((category) => category.path.length === 1)
    : quotaCategoryOptions.value
}
function sourceQuotaTarget(sourceKey: CandidatePoolQuotaRule['sourceKey']): number {
  return global.candidatePoolQuotas
    .filter((rule) => rule.sourceKey === sourceKey)
    .reduce((sum, rule) => sum + Number(rule.target || 0), 0)
}
function sourceQuotaRemainder(sourceKey: CandidatePoolQuotaRule['sourceKey']): number {
  return global.candidatePoolQuotas.filter((rule) => rule.sourceKey === sourceKey && !rule.categoryPath.length)
    .reduce((sum, rule) => sum + Number(rule.target || 0), 0)
}
/** 只调整当前来源的余量；保留其他来源、已存类目规则及其顺序。 */
function withSourceQuotaTotal(
  rules: CandidatePoolQuotaRule[], sourceKey: CandidatePoolQuotaRule['sourceKey'], target: number
): CandidatePoolQuotaRule[] {
  if (!Number.isInteger(target) || target < 0 || target > 2000) {
    throw new Error('来源目标须为 0–2000 的整数。')
  }
  const categoryTarget = rules
    .filter((item) => item.sourceKey === sourceKey && item.categoryPath.length > 0)
    .reduce((sum, item) => sum + Number(item.target || 0), 0)
  if (target < categoryTarget) {
    throw new Error(`${quotaSourceLabel(sourceKey)}的指定类目合计为 ${categoryTarget} 件，超过来源目标 ${target} 件；请先增加来源目标或减少类目配额。`)
  }
  const remaining = target - categoryTarget
  const remainderRule = rules.find((item) => item.sourceKey === sourceKey && !item.categoryPath.length)
  const result = rules.filter((item) => item.sourceKey !== sourceKey || item.categoryPath.length > 0 ||
    (item === remainderRule && remaining > 0))
    .map((item) => item === remainderRule ? { ...item, target: remaining } : item)
  if (remaining > 0 && !remainderRule) {
    result.push({
      id: crypto.randomUUID(), sourceKey, rankBoard: global.sources.rankBoard,
      categoryId: '', categoryPath: [], target: remaining
    })
  }
  return result
}
function setSourceQuotaTarget(sourceKey: CandidatePoolQuotaRule['sourceKey'], input: HTMLInputElement): void {
  const previous = sourceQuotaTarget(sourceKey)
  try {
    global.candidatePoolQuotas = withSourceQuotaTotal(global.candidatePoolQuotas, sourceKey, Number(input.value))
    quotaEditError.value = ''
    error.value = ''
  } catch (cause) {
    input.value = String(previous)
    reportQuotaEditError(cause)
  }
}
function addQuotaRule(sourceKey: CandidatePoolQuotaRule['sourceKey']): void {
  const draft = quotaAddDraft[sourceKey]
  const category = quotaCategoryOptionsForSource(sourceKey).find((item) => item.path.join('|') === draft.categoryPath)
  if (!category) {
    reportQuotaEditError(quotaCategoryOptions.value.length
      ? `请先选择${quotaSourceLabel(sourceKey)}的具体类目。`
      : '本机类目目录为空，请先在选品条件中同步百应类目目录。')
    return
  }
  try {
    if (!Number.isInteger(draft.target) || draft.target < 1 || draft.target > 2000) throw new Error('类目目标须为 1–2000 的整数。')
    const target = sourceQuotaTarget(sourceKey)
    const rule: CandidatePoolQuotaRule = {
      id: crypto.randomUUID(), sourceKey, rankBoard: draft.rankBoard,
      categoryId: category.id, categoryPath: [...category.path], target: draft.target
    }
    const rules = [...global.candidatePoolQuotas]
    const remainderIndex = rules.findIndex((item) => item.sourceKey === sourceKey && !item.categoryPath.length)
    rules.splice(remainderIndex < 0 ? rules.length : remainderIndex, 0, rule)
    const next = withSourceQuotaTotal(rules, sourceKey, target)
    validateQuotaRules('quota', next, global.sources, global.excludedCategorySelection)
    global.candidatePoolQuotas = next
    draft.categoryPath = ''
    quotaEditError.value = ''
    error.value = ''
  } catch (cause) { reportQuotaEditError(cause) }
}
function setQuotaTarget(rule: CandidatePoolQuotaRule, input: HTMLInputElement): void {
  const target = Number(input.value)
  try {
    if (!Number.isInteger(target) || target < 1 || target > 2000) throw new Error('类目目标须为 1–2000 的整数。')
    const sourceTarget = sourceQuotaTarget(rule.sourceKey)
    const rules = global.candidatePoolQuotas.map((item) => item.id === rule.id ? { ...item, target } : item)
    global.candidatePoolQuotas = withSourceQuotaTotal(rules, rule.sourceKey, sourceTarget)
    quotaEditError.value = ''
    error.value = ''
  } catch (cause) {
    input.value = String(rule.target)
    reportQuotaEditError(cause)
  }
}
function removeQuotaRule(rule: CandidatePoolQuotaRule): void {
  try {
    const target = sourceQuotaTarget(rule.sourceKey)
    global.candidatePoolQuotas = withSourceQuotaTotal(
      global.candidatePoolQuotas.filter((item) => item.id !== rule.id), rule.sourceKey, target
    )
    quotaEditError.value = ''
    error.value = ''
  } catch (cause) { reportQuotaEditError(cause) }
}
function moveQuotaRule(index: number, step: number): void {
  const next = index + step
  if (next < 0 || next >= global.candidatePoolQuotas.length) return
  const [rule] = global.candidatePoolQuotas.splice(index, 1)
  global.candidatePoolQuotas.splice(next, 0, rule)
}
function setQuotaCategory(rule: CandidatePoolQuotaRule, pathKey: string): void {
  const category = quotaCategoryOptions.value.find((item) => item.path.join('|') === pathKey)
  rule.categoryId = category?.id ?? ''
  rule.categoryPath = category?.path ?? []
}
function categoryIdMatches(left: string, right: string): boolean {
  return left === right || left.split('__RC_CASCADER_SPLIT__').at(-1) === right.split('__RC_CASCADER_SPLIT__').at(-1)
}
function validateQuotaRules(
  mode: 'total' | 'quota', rules: CandidatePoolQuotaRule[],
  sourceSettings: SelectionFilterSettings['sources'], excluded: typeof DEFAULTS.excludedCategorySelection
): number {
  if (mode === 'total') return global.candidatePoolTarget
  if (!Array.isArray(rules) || !rules.length) throw new Error('按来源和品类配额模式至少需要一条规则。')
  const excludedSecondPaths = [...excluded.level2.map((id) => ({ id, level: 2 })),
    ...excluded.level3.map((id) => ({ id, level: 3 }))].map(({ id, level }) => {
    const matches = quotaCategoryOptions.value.filter((item) => item.path.length === level && categoryIdMatches(item.id, id))
    if (matches.length !== 1) throw new Error(`排除的${level}级类目 ${id} 无法唯一定位，请刷新百应类目目录。`)
    return matches[0].path.slice(0, 2)
  })
  const seen = new Set<string>()
  let total = 0
  for (const [index, rule] of rules.entries()) {
    const name = `第 ${index + 1} 条配额`
    if (!['hotSpot', 'allianceRank', 'selectionSquare'].includes(rule.sourceKey) ||
        sourceSettings[`${rule.sourceKey}Enabled` as keyof typeof sourceSettings] !== true) throw new Error(`${name}的来源未启用。`)
    if (rule.sourceKey === 'allianceRank' && !['爆款榜', '趋势榜', '带货榜', '常销榜'].includes(rule.rankBoard)) {
      throw new Error(`${name}的榜单类型无效。`)
    }
    if (!Number.isInteger(rule.target) || rule.target < 1 || rule.target > 2000) throw new Error(`${name}的目标数须为 1–2000。`)
    const sourceWide = Array.isArray(rule.categoryPath) && rule.categoryPath.length === 0 && rule.categoryId === ''
    if (rule.sourceKey === 'hotSpot' && rule.categoryPath.length > 1) {
      throw new Error(`${name}指定了热点二级或三级类目；热点页面仅能筛选一级类目。`)
    }
    const category = sourceWide ? undefined : quotaCategoryOptions.value.find((item) => item.id === rule.categoryId &&
      item.path.join('|') === rule.categoryPath?.join('|'))
    if (!sourceWide && (!category || !category.path.length)) throw new Error(`${name}缺少可核实的百应类目 ID；请刷新类目并重新选择。`)
    if (category?.path.some((id, level) => excluded[`level${level + 1}` as keyof typeof excluded]
      .some((excludedId) => categoryIdMatches(id, excludedId)))) {
      throw new Error(`${name}选择的品类已经被排除，不能计入配额。`)
    }
    if (rule.sourceKey === 'hotSpot' && category && excludedSecondPaths.some((path) =>
      categoryIdMatches(category.path[0], path[0]))) {
      throw new Error(`${name}的热点一级类目下有二级或三级排除项；热点会跳过整个一级，不能设置该配额。`)
    }
    if (category && category.path.length >= 2 && excludedSecondPaths.some((path) =>
      categoryIdMatches(category.path[0], path[0]) && categoryIdMatches(category.path[1], path[1]))) {
      throw new Error(`${name}落在已排除的二级分支，不能计入配额。`)
    }
    const key = sourceWide ? `${rule.sourceKey}|全部允许类目` :
      `${rule.sourceKey}|${rule.sourceKey === 'allianceRank' ? rule.rankBoard : ''}|${category?.path.join('|') ?? ''}`
    if (seen.has(key)) throw new Error(`${name}与前面的来源、榜单及品类重复。`)
    seen.add(key)
    total += rule.target
  }
  if (total > 2000) throw new Error('各品类目标之和不能超过 2000 件。')
  return total
}
const level2Options = computed(() => categories.value.filter((item) => global.categorySelection.level1.includes(item.id)).flatMap((item) => item.children))
const level3Options = computed(() => level2Options.value.filter((item) => global.categorySelection.level2.includes(item.id)).flatMap((item) => item.children))
const excludedBrowseRoot = reactive({ global: '', account: '' })
const excludedBrowseSecond = reactive({ global: '', account: '' })
const excludedLevel2Options = computed(() => categories.value.find((item) => item.id === excludedBrowseRoot.global)?.children ?? [])
const excludedLevel3Options = computed(() => excludedLevel2Options.value.find((item) => item.id === excludedBrowseSecond.global)?.children ?? [])
const accountLevel2Options = computed(() => categories.value.filter((item) => accountDraft.categorySelection.level1.includes(item.id)).flatMap((item) => item.children))
const accountLevel3Options = computed(() => accountLevel2Options.value.filter((item) => accountDraft.categorySelection.level2.includes(item.id)).flatMap((item) => item.children))
const accountExcludedLevel2Options = computed(() => categories.value.find((item) => item.id === excludedBrowseRoot.account)?.children ?? [])
const accountExcludedLevel3Options = computed(() => accountExcludedLevel2Options.value.find((item) => item.id === excludedBrowseSecond.account)?.children ?? [])
function showExcludedCategoryChildren(id: string, level: CategoryLevel, scope: 'global' | 'account'): void {
  if (level === 'level1') {
    excludedBrowseRoot[scope] = id
    excludedBrowseSecond[scope] = ''
  } else if (level === 'level2') {
    excludedBrowseSecond[scope] = id
  }
}
function selectedCategoryCount(selection: { level1: string[]; level2: string[]; level3: string[] }): number {
  return selection.level1.length + selection.level2.length + selection.level3.length
}

function hasSelectedCategory(selection: { level1: string[]; level2: string[]; level3: string[] }): boolean {
  return selectedCategoryCount(selection) > 0
}

function updateCategory(level: CategoryLevel, scope: 'global' | 'account'): void {
  const selected = scope === 'global' ? global.categorySelection : accountDraft.categorySelection
  const lv2 = scope === 'global' ? level2Options.value : accountLevel2Options.value
  const lv3 = scope === 'global' ? level3Options.value : accountLevel3Options.value
  if (level === 'level1') {
    const allowed = new Set(lv2.map((item) => item.id))
    selected.level2 = selected.level2.filter((id) => allowed.has(id))
  }
  if (level !== 'level3') {
    const allowed = new Set(lv3.map((item) => item.id))
    selected.level3 = selected.level3.filter((id) => allowed.has(id))
  }
}

function toggleCategory(id: string, level: CategoryLevel, scope: 'global' | 'account', checked: boolean): void {
  const selected = scope === 'global' ? global.categorySelection : accountDraft.categorySelection
  const current = selected[level]
  selected[level] = checked
    ? current.includes(id) ? current : [...current, id]
    : current.filter((item) => item !== id)
  updateCategory(level, scope)
}

function categoryAction(level: CategoryLevel, scope: 'global' | 'account', action: 'all' | 'invert' | 'clear'): void {
  const target = scope === 'global' ? global.categorySelection : accountDraft.categorySelection
  const options = scope === 'global'
    ? level === 'level1' ? level1Options.value : level === 'level2' ? level2Options.value : level3Options.value
    : level === 'level1' ? level1Options.value : level === 'level2' ? accountLevel2Options.value : accountLevel3Options.value
  const current = target[level]
  target[level] = action === 'clear' ? [] : action === 'all' ? options.map((item) => item.id) : options.map((item) => item.id).filter((id) => !current.includes(id))
  updateCategory(level, scope)
}

function toggleExcludedCategory(id: string, level: CategoryLevel, scope: 'global' | 'account', checked: boolean): void {
  const selected = scope === 'global' ? global.excludedCategorySelection : accountDraft.excludedCategorySelection
  const current = selected[level]
  selected[level] = checked
    ? current.includes(id) ? current : [...current, id]
    : current.filter((item) => item !== id)
}

function excludedCategoryAction(level: CategoryLevel, scope: 'global' | 'account', action: 'all' | 'invert' | 'clear'): void {
  const options = level === 'level1'
    ? level1Options.value
    : level === 'level2'
      ? (scope === 'global' ? excludedLevel2Options.value : accountExcludedLevel2Options.value)
      : (scope === 'global' ? excludedLevel3Options.value : accountExcludedLevel3Options.value)
  const selected = scope === 'global' ? global.excludedCategorySelection : accountDraft.excludedCategorySelection
  selected[level] = applyVisibleCategorySelection(selected[level], options.map((item) => item.id), action)
}

async function activeConsumerDemand(settings: Record<string, unknown>): Promise<{ total: number; detail: string }> {
  const enabled = accounts.value.filter((account) =>
    account.status === 'active' && isSelectionAccountInScope(account.id)
  )
  if (!enabled.length) return { total: 0, detail: '' }

  const result = await runEngine('selection_settings.py', ['--db', DB_PATH, 'publish-targets', 'for-pool'],
    enabled.map((account) => account.id))
  if (result.ok !== true || !Array.isArray(result.targets)) {
    throw new Error(String(result.error ?? '读取候选池校验所需的账号发布目标失败。'))
  }
  const targets = new Map((result.targets as Array<{ accountId: number; target: unknown }>)
    .map(({ accountId, target }) => [accountId, target]))
  if (targets.size !== enabled.length || enabled.some((account) => !targets.has(account.id))) {
    throw new Error('未读到全部启用账号的发布目标，请刷新账号后重试。')
  }

  let total = 0
  const detail: string[] = []
  for (const account of enabled) {
    const raw = Number(targets.get(account.id) ?? settings.candidateLimit ?? 5)
    const target = Number.isInteger(raw) ? Math.max(1, Math.min(10, raw)) : 5
    total += target
    detail.push(`${account.name} ${target}`)
  }
  return { total, detail: detail.join('、') }
}

async function saveGlobal(): Promise<boolean> {
  if (busy.value) return false
  busy.value = true
  error.value = ''
  try {
    global.candidatePoolTarget = validateQuotaRules(global.candidatePoolMode, global.candidatePoolQuotas, global.sources, global.excludedCategorySelection)
    if (!Number.isInteger(global.candidatePoolTarget) || global.candidatePoolTarget < 1 || global.candidatePoolTarget > 2000) {
      throw new Error('共享候选池目标数须为 1–2000 的整数。')
    }
    const demand = await activeConsumerDemand(global)
    if (global.candidatePoolTarget < demand.total) {
      throw new Error(`候选池目标 ${global.candidatePoolTarget} 件小于已启用消费账号目标合计 ${demand.total} 件（${demand.detail || '无账号'}）。请增加池目标后保存。`)
    }
    if (new Set(global.candidateCollectorAccountIds).size !== global.candidateCollectorAccountIds.length) {
      throw new Error('候选采集账号不能重复。')
    }
    const configuredShareLimit = Number(global.candidateCollectorShareLimit)
    if (!Number.isInteger(configuredShareLimit) || configuredShareLimit < 1) {
      throw new Error('每账号候选配额须为正整数。')
    }
    global.candidateCollectorShareLimit = configuredShareLimit
    validateCollectorPoolCapacity(
      global.candidatePoolTarget, global.candidateCollectorAccountIds, configuredShareLimit, true
    )
    if (global.selectionMode === 'category' && global.categoryMode === 'manual' && !hasSelectedCategory(global.categorySelection)) {
      throw new Error('已选择手动选类目，请至少勾选一个类目；或切回自动推荐。')
    }
    validateCommissionRange(global.thresholds.commissionRate, global.thresholds.commissionRateMax, '通用设置')
    validateCandidateSources(global.sources, '通用设置')
    validateExperienceScoreThreshold(global.thresholds.experienceScore, '通用设置')
    for (const [label, value] of Object.entries({
      '每品视频上限': global.quota.perProductVideos,
      '通用每账号视频上限': global.quota.perAccountVideos
    })) {
      if (!Number.isInteger(value) || value < 1) throw new Error(`${label}必须是大于 0 的整数。`)
    }
    global.execution.publishMode = '自动'
    global.commissionRateRule = 'minimum'
    global.bannedWords = Array.from(new Set([
      ...bannedWordsText.value.split(/\r?\n/).map((word) => word.trim()).filter(Boolean),
      ...SUPERSTITION_BANNED_WORDS
    ]))
    global.bannedWordsSeedVersion = 2
    bannedWordsText.value = global.bannedWords.join('\n')
    const saved = await runEngine('selection_settings.py', ['--db', DB_PATH, 'save'], JSON.parse(JSON.stringify({
      ...global, categoryTree: categories.value
    })))
    if (saved.ok !== true || saved.scope !== 'global') {
      throw new Error(String(saved.error ?? '未收到通用设置的保存回执，请重新核对。'))
    }
    selectedLocalPoolBatchId.value = null
    selectedLocalPoolCategoryTree.value = null
    commissionRuleMigrationRequired.value = false
    notice.value = '默认选品设置已保存，用于新批次；账号未单独配置的条件会继承此设置。已有批次继续使用本批保存的条件，候选商品不会重新核验。'
    return true
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
    return false
  } finally {
    busy.value = false
  }
}

function appendOptionalMallTitleBannedWords(): void {
  const currentWords = bannedWordsText.value.split(/\r?\n/).map((word) => word.trim()).filter(Boolean)
  const existingWords = new Set(currentWords.map((word) => word.toLocaleLowerCase()))
  const additions = OPTIONAL_MALL_TITLE_BANNED_WORDS.filter((word) => !existingWords.has(word.toLocaleLowerCase()))
  if (!additions.length) {
    notice.value = '这些商城标题候选词已在屏蔽词列表中。'
    return
  }
  bannedWordsText.value = [...currentWords, ...additions].join('\n')
  notice.value = `已将 ${additions.length} 个候选词加入编辑框；点击「保存默认设置」后生效。`
}

function validateCommissionRange(lower: number | null | undefined, upper: number | null | undefined, scope: string): void {
  for (const value of [lower, upper]) {
    if (value !== null && value !== undefined && (!Number.isFinite(Number(value)) || Number(value) < 0 || Number(value) > 100)) {
      throw new Error(`${scope}佣金率须为 0–100 之间的百分数。`)
    }
  }
  if (lower != null && upper != null && lower > upper) throw new Error(`${scope}最低佣金率不能超过最高佣金率。`)
}

function commissionBounds(settings: Record<string, unknown>): [number | null, number | null] {
  const thresholds = (settings.thresholds ?? {}) as Record<string, unknown>
  const normalize = (value: unknown): number | null => {
    if (value === null || value === undefined || value === '') return null
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return [normalize(thresholds.commissionRate), normalize(thresholds.commissionRateMax)]
}

function commissionBoundsEqual(left: Record<string, unknown>, right: Record<string, unknown>): boolean {
  const [leftMin, leftMax] = commissionBounds(left)
  const [rightMin, rightMax] = commissionBounds(right)
  return leftMin === rightMin && leftMax === rightMax
}

function validateCandidateSources(sources: SelectionFilterSettings['sources'], scope: string): void {
  if (!sources.hotSpotEnabled && !sources.allianceRankEnabled && !sources.selectionSquareEnabled) throw new Error(`${scope}至少启用一个候选来源。`)
  if (!['不限', '1-10', '10-50', '50-100', '100-500', '500-5000', '5000+'].includes(sources.rankPriceRange)) throw new Error(`${scope}榜单售价区间无效。`)
  if (!Array.isArray(sources.rankCategoryPath) || sources.rankCategoryPath.length > 3 ||
      (sources.rankCategoryPath.length > 0 && !quotaCategoryOptions.value.some((category) => category.path.join('|') === sources.rankCategoryPath.join('|')))) {
    throw new Error(`${scope}榜单分类 ID 无效；请同步类目后重新选择。`)
  }
  for (const value of [sources.hotSpotMinExposure, sources.hotSpotMinRelatedProducts]) {
    if (value != null && (!Number.isFinite(value) || value < 0)) throw new Error(`${scope}热点条件须为非负数。`)
  }
}

function validateExperienceScoreThreshold(value: number | null | undefined, scope: string): void {
  if (value === null || value === undefined) return
  if (!Number.isFinite(Number(value)) || Number(value) < 0 || Number(value) > 100) {
    throw new Error(`${scope}体验分阈值须为 0–100 之间的数值。`)
  }
}

async function chooseProfilePath(): Promise<void> {
  const path = await window.api.dir.chooseProfileDir()
  if (path) accountDraft.browserProfilePath = path
}

async function chooseDownloadPath(): Promise<void> {
  const path = await window.api.dir.chooseAccountDownloadDir()
  if (path) accountDraft.downloadPath = path
}

async function chooseGlobalDownloadPath(): Promise<void> {
  error.value = ''
  try {
    const path = await window.api.dir.chooseDownloadDir()
    if (!path) return
    defaultDownloadRoot.value = path
    notice.value = '通用下载根目录已保存。新选品批次将按账号建立独立子目录；账号自定义路径仍优先使用。'
  } catch (cause) {
    error.value = '保存通用下载目录失败：' + String(cause instanceof Error ? cause.message : cause)
  }
}

function ensureAccountPathsSaved(): boolean {
  if (!accountPathsHaveUnsavedChanges.value) return true
  error.value = '账号路径还没保存，选品没有启动。请打开「选品设置」的「按账号设置 → 高级设置」，点击「保存账号设置」；如果浏览器资料路径填的是视频文件夹，请先点该路径旁的“恢复默认”。'
  return false
}

async function openAccountBaiying(): Promise<void> {
  if (accountId.value === null || busy.value) return
  if (accountDraft.browserProfilePath !== savedAccountPaths.browserProfilePath) {
    error.value = '浏览器缓存路径已修改，请先保存路径，再打开百应授权入口。'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const result = await window.api.account.openJingxuan(accountId.value, accountDraft.browserProfilePath || undefined)
    if (!result.ok) throw new Error(result.error ?? '打开百应失败')
    notice.value = `已在账号「${accounts.value.find((item) => item.id === accountId.value)?.name ?? accountId.value}」的专属 profile 打开百应。请先手动登录，再刷新类目。`
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
  } finally {
    busy.value = false
  }
}

async function refreshAccountCategories(): Promise<void> {
  if (accountId.value === null || busy.value) return
  if (accountDraft.browserProfilePath !== savedAccountPaths.browserProfilePath || accountDraft.downloadPath !== savedAccountPaths.downloadPath) {
    error.value = '路径已修改，请先保存路径，再刷新类目或打开授权入口。'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const result = await window.api.browser.inspectBaiyingSelection({
      profileKey: browserProfileKey.value,
      profilePath: accountDraft.browserProfilePath || undefined,
      includeCategoryTree: true
    })
    if (result.ok !== true) throw new Error(String(result.error ?? '刷新百应类目失败'))
    const roots = normalizeCategories(result.categoryRoots)
    const secondCount = roots.reduce((total, root) => total + root.children.length, 0)
    const thirdCount = roots.reduce((total, root) => total + root.children.reduce((count, child) => count + child.children.length, 0), 0)
    if (!roots.length || !secondCount || !thirdCount) throw new Error('百应没有返回完整的三级类目；本地类目与账号设置均未改动。')
    liveCategoryRoots.value = roots
    categories.value = liveCategoryRoots.value
    const removedSelections = pruneCurrentCategorySelections()
    await runEngine('selection_settings.py', ['--db', DB_PATH, 'catalog', 'save', '--mode', 'root-snapshot'], {
      mode: 'root-snapshot', categories: liveCategoryRoots.value
    })
    const currentFilterCatalog = filterCatalogData.value as Record<string, unknown>
    const savedFilterCatalog = await runEngine('selection_settings.py', ['--db', DB_PATH, 'catalog', 'filters-save'], {
      filters: currentFilterCatalog.filters && typeof currentFilterCatalog.filters === 'object' ? currentFilterCatalog.filters : {},
      filterGroups: currentFilterCatalog.filterGroups && typeof currentFilterCatalog.filterGroups === 'object' ? currentFilterCatalog.filterGroups : {},
      features: Array.isArray(currentFilterCatalog.features) ? currentFilterCatalog.features : [],
      categoryRoots: roots
    })
    filterCatalogData.value = (savedFilterCatalog.filterCatalog as Record<string, unknown> | undefined) ?? {
      ...currentFilterCatalog, categoryRoots: roots
    }
    const pruned = await runEngine('selection_settings.py', ['--db', DB_PATH, 'catalog', 'selections-prune'])
    const dbRemoved = Number(pruned.removedSelections ?? 0)
    notice.value = `类目已按百应实时目录刷新：${roots.length} 个一级、${secondCount} 个二级、${thirdCount} 个三级；清理失效勾选 ${Math.max(removedSelections, dbRemoved)} 项。`
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
  } finally {
    busy.value = false
  }
}

async function saveAccount(): Promise<boolean> {
  if (accountId.value === null || busy.value || !accountSettingsReady.value) return false
  const targetAccountId = accountId.value
  if (!isSelectionAccountInScope(targetAccountId)) {
    error.value = '所选账号已不存在，账号设置未保存。'
    return false
  }
  busy.value = true
  error.value = ''
  try {
    if (accountDraft.browserProfilePath) {
      const directoryValidation = await window.api.dir.validateProfileDir(accountDraft.browserProfilePath)
      if (!directoryValidation.ok) {
        throw new Error(directoryValidation.error ?? '浏览器登录资料文件夹不能使用。请点“恢复默认”；视频保存位置请填写“视频保存位置”。')
      }
      const profileValidation = await window.api.browser.validateProfilePath({
        profileKey: 'account-' + targetAccountId,
        profilePath: directoryValidation.path ?? accountDraft.browserProfilePath
      })
      if (!profileValidation.ok || !profileValidation.path) {
        throw new Error(`浏览器登录资料文件夹不能使用：${profileValidation.error ?? '请点“恢复默认”后重试'}`)
      }
      accountDraft.browserProfilePath = profileValidation.path
    }

    if (accountDraft.downloadPath.trim()) {
      const downloadValidation = await window.api.dir.canonicalizePath(accountDraft.downloadPath)
      if (!downloadValidation.ok || !downloadValidation.path) {
        throw new Error(`视频保存位置不能使用：${downloadValidation.error ?? '请重新选择文件夹或点“恢复默认”'}`)
      }
      accountDraft.downloadPath = downloadValidation.path
    }
    if (props.dialogOnly && accountPublishTargetOverride.value !== null &&
        !validAccountPublishTarget(accountPublishTargetOverride.value)) {
      throw new Error('此账号本批发布目标须为 1–10 的整数。')
    }
    if (accountFilterOverridesEnabled.value) {
      validateCommissionRange(accountFilterDraft.value.thresholds.commissionRate, accountFilterDraft.value.thresholds.commissionRateMax, '账号个性化')
      validateCandidateSources(accountFilterDraft.value.sources, '账号个性化')
      validateExperienceScoreThreshold(accountFilterDraft.value.thresholds.experienceScore, '账号个性化')
    }
    if (accountDraft.dailyQuotaOverride.enabled && (
      !Number.isInteger(accountDraft.dailyQuotaOverride.perAccountVideos) || accountDraft.dailyQuotaOverride.perAccountVideos < 1
    )) {
      throw new Error('账号每日发布条数上限必须填写大于 0 的整数。')
    }
    const effectiveSelectionMode = accountDraft.selectionMode === 'inherit' ? global.selectionMode : accountDraft.selectionMode
    if (effectiveSelectionMode === 'category' && accountDraft.categoryMode === 'manual' && !hasSelectedCategory(accountDraft.categorySelection)) {
      throw new Error('该账号已选择手动选类目，请至少勾选一个类目；或改为继承通用设置/自动推荐。')
    }
    const filterOverrides: Record<string, unknown> = accountFilterOverridesEnabled.value
      ? { ...createSelectionFilterSettings(accountFilterDraft.value, globalFilterSettings.value), commissionRateRule: 'minimum' }
      : {}
    delete filterOverrides.candidateLimit
    if (validAccountPublishTarget(accountPublishTargetOverride.value)) {
      filterOverrides.candidateLimit = accountPublishTargetOverride.value
    }
    const accountSettings = {
      selectionMode: accountDraft.selectionMode,
      categoryMode: accountDraft.categoryMode,
      categorySelection: JSON.parse(JSON.stringify(accountDraft.categorySelection)),
      excludedCategorySelection: JSON.parse(JSON.stringify(accountDraft.excludedCategorySelection)),
      browserProfilePath: accountDraft.browserProfilePath,
      downloadPath: accountDraft.downloadPath,
      dailyQuotaOverride: {
        enabled: accountDraft.dailyQuotaOverride.enabled,
        perAccountVideos: accountDraft.dailyQuotaOverride.enabled
          ? accountDraft.dailyQuotaOverride.perAccountVideos : global.quota.perAccountVideos
      },
      ...(Object.keys(filterOverrides).length ? { filterOverrides } : {})
    }
    const snapshot = JSON.parse(JSON.stringify(global)) as Record<string, unknown>
    const prepared = await prepareAccountRunContexts(selectionScopeAccounts.value, snapshot, targetAccountId, accountSettings)
    const resourceError = prepared.errors.get(targetAccountId)
    if (resourceError) throw new Error('账号资源隔离校验失败：' + resourceError)
    const targetWasEdited = props.dialogOnly && accountPublishTargetOverride.value !== savedAccountPublishTarget.value
    const saved = await runEngine('selection_settings.py', [
      '--db', DB_PATH, 'save', '--account-id', String(targetAccountId),
      ...(targetWasEdited ? [] : ['--preserve-publish-target'])
    ], accountSettings)
    const savedSettings = saved.settings as { filterOverrides?: { candidateLimit?: number } } | undefined
    const savedTarget = savedSettings?.filterOverrides?.candidateLimit
    accountPublishTargetOverride.value = validAccountPublishTarget(savedTarget) ? savedTarget : null
    savedAccountPublishTarget.value = accountPublishTargetOverride.value
    savedAccountPaths.browserProfilePath = accountDraft.browserProfilePath
    savedAccountPaths.downloadPath = accountDraft.downloadPath
    notice.value = accountDraft.dailyQuotaOverride.enabled
      ? '账号选品设置已保存；每日商品数和视频数按本账号限额执行。'
      : '账号选品设置已保存；每日限额继承通用默认值。'
    emit('saved', targetAccountId)
    if (props.dialogOnly) emit('close')
    return true
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
    return false
  } finally {
    busy.value = false
  }
}

function setAccountFilterOverrides(enabled: boolean): void {
  if (enabled && !accountFilterOverridesEnabled.value) {
    accountFilterDraft.value = createSelectionFilterSettings(globalFilterSettings.value)
  }
  accountFilterOverridesEnabled.value = enabled
}

function resetAccountPaths(): void {
  accountDraft.browserProfilePath = ''
  accountDraft.downloadPath = ''
}

function closeDialog(): void {
  if (!busy.value) emit('close')
}

function openSelectionSettingsDialog(): void {
  selectionSettingsDialogOpen.value = true
  browserVisible.value = false
  showSettingsSection('target')
  void refreshSelectionAccounts(false)
}

function previewSettingsCandidates(): void {
  selectionSettingsDialogOpen.value = false
  browserVisible.value = false
  showSelectionList('preview')
  void previewCandidates()
}

function closeSelectionSettingsDialog(): void {
  if (!busy.value) selectionSettingsDialogOpen.value = false
}

async function saveVisibleSelectionSettings(): Promise<boolean> {
  if (selectionSettingsSaveDisabled.value) return false
  if (activeTab.value === '通用设置') return saveGlobal()
  return editingAccountPublishTargets.value ? saveAccountPublishTargets() : saveAccount()
}

async function saveSelectionSettingsAndClose(): Promise<void> {
  if (await saveVisibleSelectionSettings()) selectionSettingsDialogOpen.value = false
}

async function filterByLocalRegistry(
  accountKey: string,
  rows: SelectionCandidate[],
  targetCount: number,
  selectionMode: 'general' | 'category' = 'general'
): Promise<{
  candidates: SelectionCandidate[]
  excluded: Array<{ candidate: SelectionCandidate; reason: string }>
  recommendations: Array<{ categoryId: string; highScoreCount: number; averageScore: number }>
}> {
  if (!accountKey.trim()) throw new Error('账号标识无效，无法读取选品登记历史。')
  const snapshot = await window.api.browser.getSelectionRegistrySnapshot(accountKey, rows.map((candidate) => ({
    productId: candidate.productId,
    leafCategoryId: candidateLeafCategoryId(candidate)
  })))
  return filterRowsByLocalRegistry(rows, snapshot, targetCount, selectionMode)
}

function filterRowsByLocalRegistry(
  rows: SelectionCandidate[],
  snapshot: {
    usedProductIds: string[]
    accountUsedCategoryIds: string[]
    categoryUsage: Record<string, number>
    mode: 'local' | 'server'
  },
  targetCount: number,
  selectionMode: 'general' | 'category',
  deferCategoryToConsumer = false
): {
  candidates: SelectionCandidate[]
  excluded: Array<{ candidate: SelectionCandidate; reason: string }>
  recommendations: Array<{ categoryId: string; highScoreCount: number; averageScore: number }>
} {
  const categoryMode = selectionMode === 'category'
  const { eligible, excluded } = filterCandidatesByRegistry(rows, snapshot, deferCategoryToConsumer, categoryMode)
  if (!categoryMode || deferCategoryToConsumer) {
    const sorted = [...eligible].sort((left, right) =>
      Number(right.unifiedScore ?? right.analysisScore ?? 0) - Number(left.unifiedScore ?? left.analysisScore ?? 0) ||
      left.productId.localeCompare(right.productId)
    ).map((candidate) => ({ ...candidate, selected: true }))
    return { candidates: sorted, excluded, recommendations: [] }
  }
  const ranked = rankByRecommendedCategories(eligible, snapshot.categoryUsage ?? {}, targetCount)
  return { candidates: ranked.candidates, excluded, recommendations: ranked.recommendations }
}

function categoryName(categoryId: string): string {
  const visit = (nodes: CategoryNode[]): string => {
    for (const node of nodes) {
      if (node.id === categoryId) return node.name
      const child = visit(node.children)
      if (child) return child
    }
    return ''
  }
  return visit(categories.value) || categoryId
}

function candidateSourceLabels(candidate: SelectionCandidate): string {
  const labels: Record<'hotSpot' | 'allianceRank' | 'selectionSquare', string> = {
    hotSpot: '选品热点',
    allianceRank: '带货商品榜',
    selectionSquare: '选品广场'
  }
  return (candidate.sources ?? []).map((source) => labels[source]).filter(Boolean).join('、')
}

function registryAccountKey(accountId: number): string {
  const douyinId = String(accounts.value.find((account) => account.id === accountId)?.douyin_id ?? '').trim()
  return /^[-\w.]{1,96}$/.test(douyinId) ? `local:${accountId}|douyin:${douyinId}` : `local:${accountId}`
}

async function occupiedPoolProductIds(rows: SelectionCandidate[], collectorId: number, batchId?: string): Promise<Set<string>> {
  if (!rows.length) return new Set()
  const snapshot = await window.api.browser.getSelectionRegistrySnapshot(registryAccountKey(collectorId), rows.map((row) => ({
    productId: row.productId,
    leafCategoryId: candidateLeafCategoryId(row)
  })))
  if (batchId) {
    const status = snapshot as typeof snapshot & {
      warning?: unknown
      syncConflicts?: Array<{ productId?: unknown; reason?: unknown }>
    }
    if (status.warning) {
      await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', '0'], {
        stage: '选品登记同步', code: 'WARNING_REGISTRY_OFFLINE_MODE',
        message: '共享登记服务暂不可达，候选池使用本机登记结果继续。',
        detail: String(status.warning)
      })
    }
    if (status.syncConflicts?.length) {
      const conflicts = status.syncConflicts.slice(0, 50)
      await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', '0'], {
        stage: '选品登记同步', code: 'WARNING_REGISTRY_OFFLINE_CONFLICT',
        message: `服务器回读到 ${status.syncConflicts.length} 个跨客户端商品冲突，已从本批候选池剔除。`,
        detail: conflicts.map((item) => `${String(item.productId ?? '')}：${String(item.reason ?? 'SERVER_CONFLICT')}`).join('；')
      })
    }
  }
  return new Set(snapshot.usedProductIds.map(String))
}

function excludeOccupiedPoolProducts(
  occupiedIds: ReadonlySet<string>, rowsById: Map<string, SelectionCandidate>, excludedProductIds: Set<string>
): void {
  // 登记已确认占用，剔除不随本轮未保存的新增商品一起回滚。
  for (const productId of occupiedIds) {
    rowsById.delete(productId)
    excludedProductIds.add(productId)
  }
}

function resetHotSpotRootOnlyCursors(
  sourceState: BatchCandidatePool['sourceState'], hotRuleIds: Set<string>
): boolean {
  let changed = false
  for (const collector of Object.values(sourceState.collectors)) {
    collector.scrollPositions ??= {}
    if (collector.scrollPositions['hotSpot:rootOnlyPlanVersion'] === 1) continue
    changed = true
    collector.tabOffsets ??= {}
    delete collector.tabOffsets.hotSpot
    for (const key of Object.keys(collector.scrollPositions)) {
      if (key.startsWith('hotSpot:')) delete collector.scrollPositions[key]
    }
    collector.scrollPositions['hotSpot:rootOnlyPlanVersion'] = 1
    for (const ruleId of hotRuleIds) {
      const state = collector.ruleStates?.[ruleId]
      if (!state) continue
      state.categoryTabOffset = 0
      state.unconfirmedHotSpotCategoryIds = []
      state.scrollPosition = 0
      state.detailAttemptedIds = []
      state.samePoolCount = 0
      state.exhausted = false
      state.nextRetryAt = undefined
    }
  }
  return changed
}

function savedCategoryStartIndex(batch: SelectionRecoveryBatch): number | undefined {
  const index = batch.payload.categoryStartIndex
  return typeof index === 'number' && Number.isSafeInteger(index) && index >= 0 ? index : undefined
}

const POOL_FILTER_VERSION = 'v2:'

function batchCandidatePoolFingerprint(snapshot: Record<string, unknown>): string {
  const keyword = typeof snapshot.searchKeyword === 'string' && snapshot.searchKeyword.trim()
    ? { searchKeyword: snapshot.searchKeyword.trim() } : {}
  const trend = snapshot.trendPreference === '只选上升'
    ? { trendPreference: snapshot.trendPreference } : {}
  const filterScope = snapshot.sourceScopedFilters === true ? { sourceScopedFilters: true } : {}
  if (snapshot.candidatePoolMode === 'quota') {
    return POOL_FILTER_VERSION + stableJson({
      mode: 'quota', rules: snapshot.candidatePoolQuotas, sources: snapshot.sources,
      thresholds: snapshot.thresholds, filters: snapshot.filters, bannedWords: snapshot.bannedWords,
      ...keyword, ...trend, ...filterScope,
      excludedCategorySelection: snapshot.excludedCategorySelection
    })
  }
  return POOL_FILTER_VERSION + stableJson({
    sources: snapshot.sources, thresholds: snapshot.thresholds, filters: snapshot.filters,
    bannedWords: snapshot.bannedWords, ...keyword, ...trend, ...filterScope, selectionMode: snapshot.selectionMode,
    categoryMode: snapshot.categoryMode, categorySelection: snapshot.categorySelection,
    excludedCategorySelection: snapshot.excludedCategorySelection,
    candidatePoolMode: snapshot.candidatePoolMode, candidatePoolQuotas: snapshot.candidatePoolQuotas
  })
}

function staleSavedPoolIds(pool?: BatchCandidatePool): string[] {
  if (!pool) return []
  const now = Date.now()
  return pool.rows.filter((row) => {
    const captured = Date.parse(row.capturedAt ?? '')
    return !Number.isFinite(captured) || captured > now || now - captured > 24 * 60 * 60 * 1000
  }).map((row) => row.productId)
}

function eligibleBatchPoolRows(pool: BatchCandidatePool): SelectionCandidate[] {
  const excluded = new Set([...(pool.excludedProductIds ?? []), ...staleSavedPoolIds(pool)])
  return pool.rows.filter((row) => /^\d+$/.test(row.productId) && !excluded.has(row.productId) &&
    row.analysisRejected !== true && row.titleFilterExcluded !== true)
}

function preferredSavedPoolIds(batch: SelectionRecoveryBatch, pool?: BatchCandidatePool, legacyPool?: BatchCandidatePool): string[] {
  const hints = Array.isArray(batch.payload.candidatePoolReuseHints)
    ? batch.payload.candidatePoolReuseHints : []
  return [...new Set([
    ...hints.map(String), ...(legacyPool?.rows ?? []).map((row) => row.productId),
    ...(legacyPool?.revalidationRows ?? []).map((row) => row.productId),
    ...(pool?.revalidationRows ?? []).map((row) => row.productId),
    ...staleSavedPoolIds(pool)
  ].filter((id) => /^\d+$/.test(id)))].slice(0, 2000)
}

function restorePoolCollectorCheckpoint(target: object, checkpoint: object): void {
  const fields = target as Record<string, unknown>
  for (const key of Object.keys(fields)) delete fields[key]
  Object.assign(fields, structuredClone(checkpoint))
}

const COLLECTOR_PAGE_BLOCKED_LOG = 'WARNING_CANDIDATE_COLLECTOR_PAGE_BLOCKED'
const COLLECTOR_PAGE_RECOVERED_LOG = 'INFO_CANDIDATE_COLLECTOR_PAGE_RECOVERED'
const COLLECTOR_WAIT_NOTICE = '等待采集账号恢复'
const CANDIDATE_POOL_SOURCE_ORDER = ['selectionSquare', 'hotSpot', 'allianceRank'] as const
const CANDIDATE_POOL_SOURCE_CURSOR = 'selectionSquare:sourceOrderIndex'
const CANDIDATE_LIST_VERIFICATION_PERCENT = 150
const CANDIDATE_COLLECTOR_SHARE_LIMIT = 60

function collectorSourceShare(rules: CandidatePoolQuotaRule[], collectorIds: number[],
                              accountId: number, sourceKey: string): number {
  const index = collectorIds.indexOf(accountId)
  if (index < 0) return 0
  let offset = 0
  for (const key of CANDIDATE_POOL_SOURCE_ORDER) {
    const target = rules.filter((rule) => rule.sourceKey === key).reduce((sum, rule) => sum + rule.target, 0)
    if (key === sourceKey) {
      return Math.floor(target / collectorIds.length) +
        Number((index - offset + collectorIds.length) % collectorIds.length < target % collectorIds.length)
    }
    offset = (offset + target) % collectorIds.length
  }
  return 0
}

function validateCollectorPoolCapacity(
  target: number, collectorIds: number[],
  shareLimit = CANDIDATE_COLLECTOR_SHARE_LIMIT, sequential = false
): void {
  if (sequential) return
  const limit = Number.isInteger(shareLimit) && shareLimit >= 1 ? shareLimit : CANDIDATE_COLLECTOR_SHARE_LIMIT
  const capacity = collectorIds.length * limit
  if (collectorIds.length && target > capacity) {
    throw new Error(`候选池目标 ${target} 件超过 ${collectorIds.length} 个采集账号的合计上限 ${capacity} 件（每账号最多 ${limit} 件）。请降低总目标或增加采集账号。`)
  }
}

function collectorPoolShare(target: number, collectorIds: number[], accountId: number,
                            shareLimit = Number.POSITIVE_INFINITY, sequential = false): number {
  const index = collectorIds.indexOf(accountId)
  if (index < 0) return 0
  if (!sequential) {
    return Math.min(shareLimit, Math.floor(target / collectorIds.length) + Number(index < target % collectorIds.length))
  }
  const chunk = Number.isFinite(shareLimit) && shareLimit >= 1 ? Math.floor(shareLimit) : Math.max(1, target)
  let remaining = Math.max(0, Math.floor(target))
  const shares = collectorIds.map(() => 0)
  while (remaining > 0) {
    let progressed = false
    for (let i = 0; i < collectorIds.length && remaining > 0; i++) {
      const take = Math.min(chunk, remaining)
      if (take <= 0) continue
      shares[i] += take
      remaining -= take
      progressed = true
    }
    if (!progressed) break
  }
  return shares[index] ?? 0
}

function collectorPoolRemaining(
  target: number, collectorIds: number[], accountId: number, rows: Map<string, SelectionCandidate>,
  shareLimit = Number.POSITIVE_INFINITY, sequential = false
): number {
  let collected = 0
  for (const row of rows.values()) {
    if ((row.fillsCollectorAccountId ?? row.collectedByAccountId) === accountId) collected += 1
  }
  return Math.max(0, collectorPoolShare(target, collectorIds, accountId, shareLimit, sequential) - collected)
}

function collectorAttributedCount(rows: Map<string, SelectionCandidate>, accountId: number): number {
  let collected = 0
  for (const row of rows.values()) {
    if ((row.fillsCollectorAccountId ?? row.collectedByAccountId) === accountId) collected += 1
  }
  return collected
}

// 顺序配额：本轮只允许采到当前这一段配额。其他仍未采满的账号还停在更早一段时，先不进入下一段。
function collectorSequentialRoundRemaining(
  target: number, collectorIds: number[], accountId: number, rows: Map<string, SelectionCandidate>,
  shareLimit = CANDIDATE_COLLECTOR_SHARE_LIMIT
): number {
  const remaining = collectorPoolRemaining(target, collectorIds, accountId, rows, shareLimit, true)
  if (remaining <= 0) return 0
  const chunk = Number.isFinite(shareLimit) && shareLimit >= 1 ? Math.floor(shareLimit) : Math.max(1, target)
  const unfinishedRounds: number[] = []
  for (const id of collectorIds) {
    const share = collectorPoolShare(target, collectorIds, id, shareLimit, true)
    const collected = collectorAttributedCount(rows, id)
    if (collected < share) unfinishedRounds.push(Math.floor(collected / chunk))
  }
  if (!unfinishedRounds.length) return 0
  const minRound = Math.min(...unfinishedRounds)
  const collected = collectorAttributedCount(rows, accountId)
  if (Math.floor(collected / chunk) !== minRound) return 0
  const share = collectorPoolShare(target, collectorIds, accountId, shareLimit, true)
  return Math.max(0, Math.min(remaining, Math.min(share, (minRound + 1) * chunk) - collected))
}

function isConfirmedLoginLostReason(reason: string): boolean {
  const text = String(reason || '')
  if (/LOGIN_OR_PAGE_STATE_UNCONFIRMED|无法确认|未能确认|未确认|无法核[实验]|暂时无法读取|连接中断|连接失败|连接断开|连接不稳定/i.test(text)) return false
  const { classification } = toUserSelectionError(text)
  if (classification === 'ACCOUNT_SWITCH_DISCONNECT' || classification === 'ACCOUNT_SWITCH_CAPTCHA') return false
  return /\bACCOUNT_SWITCH_LOGIN\b|当前显示登录页面|(?:需要|要求)(?:重新)?登录|请先登录|登录(?:已)?失效|未登录|\blogin[ _]required\b|\bnot logged in\b|\blogged[ _-]?out\b/i.test(text)
}

function isBaiyingCooldownClassification(value: string | undefined): boolean {
  return value === 'BAIYING_RATE_LIMIT' || value === 'BAIYING_NETWORK_ERROR' ||
    value === 'BAIYING_11001_UNCONFIRMED'
}

type AccountManualAction = 'login' | 'verification' | 'permission'

function accountManualAction(reason: string, accountPermission = false): AccountManualAction | undefined {
  const classification = toUserSelectionError(reason).classification
  if (isBaiyingCooldownClassification(classification) || /HTTP\s*429\b/i.test(reason)) return undefined
  const verificationRequired = /\b(?:ACCOUNT_SWITCH_CAPTCHA|DETAIL_ENVIRONMENT_RISK_REQUIRED|CAPTCHA_REQUIRED|VERIFICATION_REQUIRED)\b|(?:需要|要求|请|必须|出现|识别到|检测到|命中).{0,18}(?:验证码|安全验证|滑块验证|人工验证)|verification required|security challenge/i
  if (verificationRequired.test(reason) &&
      !/(?:无法确认|未确认|未发现|未检测到).{0,8}(?:验证码|安全验证|滑块验证|人工验证)/.test(reason)) {
    return 'verification'
  }
  if (isConfirmedLoginLostReason(reason)) return 'login'
  if (accountPermission && classification === 'ACCOUNT_PERMISSION' &&
      !/商品.*(?:权限|授权)|单独申请类目权限/.test(reason)) return 'permission'
  return undefined
}

function candidateCollectorDonors(
  collectorIds: number[], accountId: number, capped: boolean,
  access: { isBlocked: (id: number) => boolean; skip: (id: number) => boolean }
): number[] {
  if (!capped || access.isBlocked(accountId)) return []
  return collectorIds.filter((id) => id !== accountId && access.skip(id))
}

function candidateListVerificationLimit(deficit: number): number {
  return Math.ceil(deficit * CANDIDATE_LIST_VERIFICATION_PERCENT / 100)
}

function requireListVerification(
  preview: Record<string, unknown>, limit: number
): { checkedIds: string[]; hasMore: boolean } {
  const receipt = preview.listVerification as { checkedIds?: unknown; hasMore?: unknown } | undefined
  if (!receipt || !Array.isArray(receipt.checkedIds) ||
      receipt.checkedIds.length > limit || new Set(receipt.checkedIds).size !== receipt.checkedIds.length ||
      receipt.checkedIds.some((id) => typeof id !== 'string' || !/^\d+$/.test(id)) ||
      typeof receipt.hasMore !== 'boolean') {
    throw new Error('候选列表核验未返回有效的数量回执，已保留原采集检查点。')
  }
  return { checkedIds: receipt.checkedIds as string[], hasMore: receipt.hasMore }
}
const COLLECTOR_MANUAL_REVIEW_PATTERN =
  /验证码|安全验证|环境危险|环境异常|环境存在风险|风控|DETAIL_ENVIRONMENT_RISK_REQUIRED/i

function nextPendingListRows(previous: PendingListRow[], preview: Record<string, unknown> | undefined,
                             collectorId: number, capturedAt: string, saved: Map<string, SelectionCandidate>,
                             excluded: Set<string>): PendingListRow[] {
  const pending = new Map(previous.map((item) => [item.productId, item]))
  const rejected = Array.isArray(preview?.rejectedCandidates) ? preview.rejectedCandidates : []
  for (const row of rejected) pending.delete(row.productId)
  const missing = Array.isArray(preview?.pendingListRows) ? preview.pendingListRows as PendingListRow[] : []
  for (const row of missing) {
    if (!/^\d+$/.test(row.productId) || !row.missingReasons?.length) continue
    pending.set(row.productId, { ...row, collectedByAccountId: collectorId, capturedAt: row.capturedAt ?? capturedAt })
  }
  return [...pending.values()].filter((row) => !saved.has(row.productId) && !excluded.has(row.productId) &&
    Date.parse(row.capturedAt) >= Date.now() - 86_400_000).slice(-2000)
}

class CandidatePoolCollectionStop extends Error {
  constructor(message: string, readonly keepOpenAccountId?: number) {
    super(message)
  }
}

function collectorPageBlockReason(rawError: string): string {
  if (COLLECTOR_MANUAL_REVIEW_PATTERN.test(rawError) || /HTTP\s*429\b/i.test(rawError)) return ''
  if (isConfirmedLoginLostReason(rawError)) return safeCandidateCollectorErrorDetail(rawError)
  const reason = rawError.match(/\bBAIYING_COLLECTOR_PAGE_BLOCKED[：:]\s*([^\r\n]+)/)?.[1]
  if (reason) return safeCandidateCollectorErrorDetail(reason)
  const { classification } = toUserSelectionError(rawError)
  if (classification === 'ACCOUNT_SWITCH_LOGIN' || classification === 'ACCOUNT_PERMISSION' ||
      classification === 'BAIYING_NAVIGATION_BLOCKED' || classification === 'ACCOUNT_SWITCH_DISCONNECT' ||
      (!classification && /热点类目.*页面关闭/i.test(rawError))) {
    return safeCandidateCollectorErrorDetail(rawError)
  }
  return ''
}

async function commitCandidatePoolDetailStop(
  batchId: string, collectorId: number, collectorIds: number[], sourceState: BatchCandidatePool['sourceState'],
  stopReason: string, savedCount: number, sourceLabel: string, save: () => Promise<void>
): Promise<void> {
  const coolingDown = !COLLECTOR_MANUAL_REVIEW_PATTERN.test(stopReason) &&
    (/HTTP\s*429\b/i.test(stopReason) || isBaiyingCooldownClassification(toUserSelectionError(stopReason).classification))
  if (coolingDown) scheduleCandidatePoolBackoff(sourceState, collectorIds)
  else sourceState.autoResumeAllowed = false
  await save()
  const updated = requireRecoveryBatchResult(await runRecovery(['batch', 'update', '--batch-id', batchId, '--state', 'needs_retry']), batchId)
  recoveryBatch.value = updated
  await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', '0'], {
    stage: '候选池采集', code: 'WARNING_CANDIDATE_POOL_DETAIL_STOP',
    message: `${sourceLabel}采集受限，采集账号 ${collectorId} 本轮已确认入池 ${savedCount} 件。`,
    detail: safeCandidateCollectorErrorDetail(stopReason)
  })
  if (coolingDown && !manualPausePending()) {
    scheduleCandidatePoolResume(updated, updated.payload.candidatePool as BatchCandidatePool, true)
  }
}

async function loadCandidatePoolCollectorAccess(
  batch: SelectionRecoveryBatch, collectorIds: number[], recheckBlocked: boolean
) {
  const blocked = new Map<number, string>()
  const result = await runRecovery(['batch', 'logs', '--batch-id', batch.batchId])
  if (!Array.isArray(result.runLogs)) throw new Error('无法读取本批采集账号的恢复记录，请重试。')
  const lost = new Set<number>()
  const logs = result.runLogs as SelectionRunLog[]
  for (const entry of logs) {
    if (entry.code !== COLLECTOR_PAGE_BLOCKED_LOG && entry.code !== COLLECTOR_PAGE_RECOVERED_LOG) continue
    const id = Number(entry.detail.match(/^collectorId=(\d+)\b/)?.[1])
    if (!collectorIds.includes(id)) continue
    if (entry.code === COLLECTOR_PAGE_BLOCKED_LOG) {
      blocked.set(id, entry.message)
      const recorded = entry.detail.match(/\bloginLost=([01])\b/)?.[1]
      const reason = entry.message.replace(/^采集账号「[^」]*」：/, '')
      if (recorded === '1' || (recorded === undefined && isConfirmedLoginLostReason(reason))) lost.add(id)
    } else {
      blocked.delete(id)
      lost.delete(id)
    }
  }
  const rechecks = new Set(recheckBlocked ? [...blocked.keys()].filter((id) => !lost.has(id)) : [])
  if (recoveryBatch.value?.batchId === batch.batchId) {
    if (loginLostCollectorBatchId.value !== batch.batchId) nextCollectorLoginProbe = 0
    loginLostCollectorBatchId.value = batch.batchId
    loginLostCollectorIds.clear()
    for (const id of lost) loginLostCollectorIds.add(id)
  }
  const log = (id: number, code: string, message: string, loginLost?: boolean, manual?: AccountManualAction): Promise<unknown> =>
    runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
      stage: '采集账号状态', code, message,
      detail: `collectorId=${id}${loginLost === undefined ? '' : `; loginLost=${Number(loginLost)}`}${manual ? `; manual=${manual}` : ''}`
    })
  const label = (id: number): string =>
    batch.accounts.find((account) => account.accountId === id)?.accountName || `ID ${id}`
  return {
    skip: (id: number): boolean => blocked.has(id) && !rechecks.has(id),
    isBlocked: (id: number): boolean => blocked.has(id),
    loginLostIds: (): number[] => collectorIds.filter((id) => lost.has(id)),
    canUseListCache: (id: number): boolean => !blocked.has(id),
    async markBlocked(id: number, reason: string): Promise<void> {
      const message = `采集账号「${label(id)}」：${reason}`
      const loginLost = lost.has(id) || isConfirmedLoginLostReason(reason)
      await log(id, COLLECTOR_PAGE_BLOCKED_LOG, message, loginLost, accountManualAction(reason, true))
      blocked.set(id, message)
      rechecks.delete(id)
      if (loginLost) {
        lost.add(id)
        if (loginLostCollectorBatchId.value === batch.batchId) loginLostCollectorIds.add(id)
      }
    },
    async markReady(id: number, confirmedLogin = false): Promise<void> {
      if (!blocked.has(id) || (lost.has(id) && !confirmedLogin)) return
      const message = confirmedLogin ? '百应登录已确认恢复，下轮继续采集。' : '已重新进入百应选品广场。'
      await log(id, COLLECTOR_PAGE_RECOVERED_LOG, `采集账号「${label(id)}」${message}`)
      blocked.delete(id)
      rechecks.delete(id)
      lost.delete(id)
      if (loginLostCollectorBatchId.value === batch.batchId) loginLostCollectorIds.delete(id)
    },
    blockedDetails: (): string => [...blocked.values()].join(' '),
    waitingMessage: (): string => collectorIds.every((id) => blocked.has(id))
      ? `${COLLECTOR_WAIT_NOTICE}。${collectorIds.map((id) => blocked.get(id)).join(' ')}`
      : ''
  }
}

function candidateCollectorsAwaitingLogin(batch: SelectionRecoveryBatch, pool: BatchCandidatePool, lostIds: number[]): number[] {
  const settings = batch.payload.settingsSnapshot as Record<string, unknown> | undefined
  const sequential = settings?.candidateCollectorSequentialQuota === true
  const limit = Number(settings?.candidateCollectorShareLimit)
  const capped = sequential || [60, 100].includes(limit)
  if (!capped && settings?.candidateListVerificationPercent !== CANDIDATE_LIST_VERIFICATION_PERCENT) return lostIds
  const shareLimit = capped && Number.isInteger(limit) && limit > 0 ? limit :
    (sequential ? CANDIDATE_COLLECTOR_SHARE_LIMIT : Number.POSITIVE_INFINITY)
  const rows = new Map(pool.rows.map((row) => [row.productId, row]))
  return lostIds.filter((id) => collectorPoolRemaining(pool.target, pool.collectorAccountIds, id, rows, shareLimit, sequential) > 0)
}

async function recheckCandidateCollectorLogin(
  batch: SelectionRecoveryBatch, ids: number[], markReady: (id: number, confirmedLogin: boolean) => Promise<void>,
  canProbe: () => boolean
): Promise<boolean> {
  if (!ids.length || !canProbe()) return false
  const id = ids[nextCollectorLoginProbe % ids.length]
  nextCollectorLoginProbe = (nextCollectorLoginProbe + 1) % ids.length
  const context = (batch.payload.accountContexts as Record<string, AccountRunContext> | undefined)?.[String(id)]
  if (context?.profileKey !== `account-${id}` || !context.resolvedProfilePath) return false
  const matchesProfile = async (): Promise<boolean> => {
    const saved = await runEngine('selection_settings.py', ['--db', DB_PATH, 'get', '--account-id', String(id)])
    const configuredPath = (saved.settings as { account?: { browserProfilePath?: unknown } } | undefined)?.account?.browserProfilePath
    const profile = await window.api.browser.validateProfilePath({
      profileKey: context.profileKey, profilePath: typeof configuredPath === 'string' ? configuredPath : undefined
    })
    return Boolean(profile.ok && profile.path && normalizedResourcePath(profile.path) === normalizedResourcePath(context.resolvedProfilePath))
  }
  try {
    if (!await matchesProfile() || !canProbe()) return false
    const login = await window.api.account.checkWebLogin('baiying', id)
    if (login.state !== 'logged_in' || !canProbe() || !await matchesProfile() || !canProbe()) return false
    await markReady(id, true)
    return true
  } catch {
    return false
  }
}

function isCollectorLoginLost(id: number): boolean {
  return loginLostCollectorBatchId.value === recoveryBatch.value?.batchId &&
    ['in_progress', 'needs_retry'].includes(recoveryBatch.value?.state ?? '') && loginLostCollectorIds.has(id)
}

function updateCandidateSourceScrollPositions(
  collector: BatchCandidatePool['sourceState']['collectors'][string], results: PrioritySourceReadResult[]
): void {
  collector.scrollPositions ??= {}
  for (const result of results) {
    const positions = { ...result.scrollPositions }
    const rawPosition = typeof result.scrollPosition === 'object'
      ? result.scrollPosition?.top : result.scrollPosition
    if (positions[result.sourceKey] === undefined && typeof rawPosition === 'number') {
      positions[result.sourceKey] = rawPosition
    }
    for (const [key, position] of Object.entries(positions)) {
      if (typeof position === 'number' && Number.isFinite(position) && position >= 0) {
        collector.scrollPositions[key] = position
      }
    }
  }
}

async function readBatchCandidateList(
  batchId: string, sourceKey: string, repeatCount: number,
  params: Parameters<typeof window.api.browser.runBaiyingSelection>[0],
  mayUseCache: boolean, onLiveRead: () => void
): Promise<Record<string, unknown>> {
  // 所有候选池入口统一小批量；不改变消费账号执行器，也不新增商品详情请求。
  params = { ...params, settings: { ...params.settings,
    _candidatePoolSlowCollection: true, _candidatePoolScrollSteps: 1,
    _candidateListVerificationLimit: Math.min(30, Number(params.settings._candidateListVerificationLimit) || 30)
  } }
  const args = ['batch', 'pool-list-cache', '--batch-id', batchId]
  const query = {
    accountId: params.accountId, sourceKey,
    verificationLimit: params.settings._candidateListVerificationLimit,
    key: stableJson({
      version: 1, profileKey: params.profileKey, profilePath: params.profilePath,
      settings: params.settings, repeatCount
    })
  }
  if (mayUseCache) {
    const cached = await runRecovery(args, query).catch(() => null)
    const preview = cached?.preview
    if (preview && typeof preview === 'object' && (preview as Record<string, unknown>).listCacheHit === true) {
      reportSelectionProgress(params.accountId, '复用已核验的本地候选列表', {
        message: '采用同批次、同账号和同筛选游标的有效列表缓存。'
      })
      return preview as Record<string, unknown>
    }
  }
  const retryAt = candidatePoolLastReadFinishedAt + CANDIDATE_POOL_READ_INTERVAL_MS
  candidatePoolNextReadAt.value = retryAt > Date.now() ? retryAt : null
  try {
    while (Date.now() < retryAt) {
      if (manualPausePending() || selectionViewUnmounted) throw new Error('已暂停候选池采集，检查点保留。')
      await new Promise<void>((resolve) => window.setTimeout(resolve, Math.min(500, retryAt - Date.now())))
    }
    if (manualPausePending() || selectionViewUnmounted) throw new Error('已暂停候选池采集，检查点保留。')
  } finally {
    candidatePoolNextReadAt.value = null
  }
  onLiveRead()
  let preview: Awaited<ReturnType<typeof window.api.browser.runBaiyingSelection>>
  try {
    preview = await window.api.browser.runBaiyingSelection(params)
  } finally {
    // 失败也间隔，避免连续刷新或重试加重请求负担。
    candidatePoolLastReadFinishedAt = Date.now()
  }
  if (preview.ok === true && preview.listCacheEligible === true && !preview.collectorStopReason) {
    await runRecovery(args, { ...query, preview: {
      ok: preview.ok, listCacheEligible: preview.listCacheEligible,
      collectorStopReason: preview.collectorStopReason,
      candidates: preview.candidates, prioritySourceResults: preview.prioritySourceResults,
      listVerification: preview.listVerification, pendingListRows: preview.pendingListRows,
      rejectedCandidates: preview.rejectedCandidates, categoryEnrichment: preview.categoryEnrichment
    } }).catch(() => null)
  }
  return preview
}

function candidateSourceReadSchedule<T>(items: T[], keyOf: (item: T) => string) {
  const queue = items.map((item) => ({ item, retry: false }))
  const deferred = new Set<string>()
  return {
    queue,
    shouldRead: ({ item, retry }: (typeof queue)[number]): boolean => retry || !deferred.has(keyOf(item)),
    defer(item: T): boolean {
      const key = keyOf(item)
      if (deferred.has(key)) return false
      deferred.add(key)
      queue.push({ item, retry: true })
      return true
    }
  }
}

async function collectBatchCandidatePoolByQuota(
  batch: SelectionRecoveryBatch,
  contexts: Map<number, AccountRunContext>,
  canUseSavedPool: () => Promise<boolean>,
  collectorAccess: Awaited<ReturnType<typeof loadCandidatePoolCollectorAccess>>
): Promise<{ batch: SelectionRecoveryBatch; pool: BatchCandidatePool; ready: boolean; autoResumeAllowed?: boolean; collectorWait?: string; readWarning?: string }> {
  const snapshot = batch.payload.settingsSnapshot as Record<string, unknown>
  const rules = snapshot.candidatePoolQuotas as CandidatePoolQuotaRule[]
  const categoryStartIndex = savedCategoryStartIndex(batch)
  const target = Number(snapshot.candidatePoolTarget)
  const collectorIds = (snapshot.candidateCollectorAccountIds as number[]).map(Number)
  if (!Array.isArray(rules) || !rules.length || rules.reduce((sum, rule) => sum + rule.target, 0) !== target ||
      !collectorIds.length || new Set(collectorIds).size !== collectorIds.length) {
    throw new Error('批次品类配额与采集账号快照无效，未开始消费账号选品。')
  }
  if (rules.some((rule) => rule.sourceKey === 'hotSpot' && rule.categoryPath.length > 1)) {
    throw new Error('旧批次包含热点二级或三级配额；热点页面只有一级入口，不能按旧配额继续采集。请新建符合当前设置的批次。')
  }
  const filterFingerprint = batchCandidatePoolFingerprint(snapshot)
  const oldPool = batch.payload.candidatePool as BatchCandidatePool | undefined
  const matches = oldPool?.mode === 'quota' && oldPool.target === target &&
    oldPool.collectorAccountIds?.join(',') === collectorIds.join(',') &&
    oldPool.filterFingerprint === filterFingerprint
  const staleIds = matches ? staleSavedPoolIds(oldPool) : []
  const staleIdSet = new Set(staleIds)
  const preferredIds = preferredSavedPoolIds(batch, matches ? oldPool : undefined,
    oldPool?.filterFingerprint === filterFingerprint.slice(POOL_FILTER_VERSION.length) ? oldPool : undefined)
  const quotaTransfers = matches && Array.isArray(oldPool?.quotaTransfers) ? toPlainSelectionPayload(oldPool.quotaTransfers) : []
  const effectiveTargets = new Map(rules.map((rule) => [rule.id, rule.target]))
  for (const transfer of quotaTransfers) {
    effectiveTargets.set(transfer.fromRuleId, (effectiveTargets.get(transfer.fromRuleId) ?? 0) - transfer.count)
    effectiveTargets.set(transfer.toRuleId, (effectiveTargets.get(transfer.toRuleId) ?? 0) + transfer.count)
  }
  const excludedProductIds = new Set<string>(matches && Array.isArray(oldPool?.excludedProductIds) ? oldPool.excludedProductIds : [])
  const rowsById = new Map<string, SelectionCandidate>()
  if (matches) for (const row of oldPool?.rows ?? []) {
    if (row.analysisRejected === true) { excludedProductIds.add(row.productId); continue }
    if (/^\d+$/.test(row.productId) && !excludedProductIds.has(row.productId) && !staleIdSet.has(row.productId) && rules.some((rule) => rule.id === row.quotaRuleId)) rowsById.set(row.productId, row)
  }
  const boundedCollection = snapshot?.candidateListVerificationPercent === CANDIDATE_LIST_VERIFICATION_PERCENT
  const sequentialQuota = snapshot?.candidateCollectorSequentialQuota === true
  const shareLimitRaw = Number(snapshot?.candidateCollectorShareLimit)
  const effectiveShareLimit = Number.isInteger(shareLimitRaw) && shareLimitRaw >= 1
    ? shareLimitRaw : CANDIDATE_COLLECTOR_SHARE_LIMIT
  const cappedCollectorShares = sequentialQuota || [60, 100].includes(shareLimitRaw)
  const shareLimit = sequentialQuota
    ? effectiveShareLimit
    : (cappedCollectorShares ? shareLimitRaw : Number.POSITIVE_INFINITY)
  const ownShare = (id: number): number => boundedCollection || cappedCollectorShares
    ? (sequentialQuota
      ? collectorSequentialRoundRemaining(target, collectorIds, id, rowsById, shareLimit)
      : collectorPoolRemaining(target, collectorIds, id, rowsById, shareLimit, sequentialQuota))
    : Number.POSITIVE_INFINITY
  const donorsFor = (id: number): number[] =>
    candidateCollectorDonors(collectorIds, id, cappedCollectorShares, collectorAccess)
  const remainingShare = (id: number): number => ownShare(id) +
    donorsFor(id).reduce((sum, donor) => sum + ownShare(donor), 0)
  const balancedSources = snapshot.candidateCollectorSourceShares === true && !sequentialQuota
  const ownSourceShare = (id: number, key: string): number => {
    if (!balancedSources) return ownShare(id)
    const collected = [...rowsById.values()].filter((row) =>
      (row.fillsCollectorAccountId ?? row.collectedByAccountId) === id && row.sourceKey === key).length
    return Math.min(ownShare(id), Math.max(0, collectorSourceShare(rules, collectorIds, id, key) - collected))
  }
  const remainingSourceShare = (id: number, key: string): number => ownSourceShare(id, key) +
    donorsFor(id).reduce((sum, donor) => sum + ownSourceShare(donor, key), 0)
  const occupiedOldIds = await occupiedPoolProductIds([...rowsById.values()], collectorIds[0], batch.batchId)
  excludeOccupiedPoolProducts(occupiedOldIds, rowsById, excludedProductIds)
  const lastEligibleCollector = [...collectorIds].reverse().find((id) =>
    !collectorAccess.skip(id) && remainingShare(id) > 0)
  const eligiblePreferredIds = preferredIds.filter((id) => !excludedProductIds.has(id) && !rowsById.has(id))
  const sourceState: BatchCandidatePool['sourceState'] = matches && oldPool?.sourceState?.collectors
    ? toPlainSelectionPayload(oldPool.sourceState) : { collectors: {} }
  sourceState.autoResumeAllowed = true
  if (staleIds.length) for (const collector of Object.values(sourceState.collectors)) {
    collector.tabOffsets = {}
    collector.scrollPositions = {}
    collector.nextRetryAt = undefined
    collector.rateLimitCount = 0
    collector.detailAttemptedIds = []
    for (const state of Object.values(collector.ruleStates ?? {})) {
      state.listVerificationSeenIds = []
      state.exhausted = false
      state.nextRetryAt = undefined
      state.samePoolCount = 0
      state.scrollPosition = 0
      state.categoryTabOffset = 0
      state.unconfirmedHotSpotCategoryIds = []
      state.detailAttemptedIds = []
    }
  }
  const legacyCategoryCursors = matches && Object.values(sourceState.collectors).some((collector) =>
    collector.scrollPositions?.['selectionSquare:categoryPlanVersion'] !== 2
  )
  if (legacyCategoryCursors) for (const collector of Object.values(sourceState.collectors)) {
    collector.tabOffsets = {}
    collector.scrollPositions = { 'selectionSquare:categoryPlanVersion': 2 }
    collector.nextRetryAt = undefined
    collector.samePoolCount = 0
    for (const state of Object.values(collector.ruleStates ?? {})) {
      state.exhausted = false
      state.nextRetryAt = undefined
      state.samePoolCount = 0
      state.scrollPosition = 0
      state.categoryTabOffset = 0
    }
  }
  const legacyHotSpotCursors = matches && resetHotSpotRootOnlyCursors(
    sourceState, new Set(rules.filter((rule) => rule.sourceKey === 'hotSpot').map((rule) => rule.id))
  )
  const countFor = (ruleId: string): number => [...rowsById.values()].filter((row) => row.quotaRuleId === ruleId).length
  const ready = (): boolean => rules.every((rule) => countFor(rule.id) >= (effectiveTargets.get(rule.id) ?? rule.target))
  let pendingListRows = matches ? oldPool?.pendingListRows ?? [] : []
  const savePool = async (newRows: SelectionCandidate[], collectorId: number, revalidateProductIds: string[] = [],
                          preview?: Record<string, unknown>): Promise<void> => {
    const capturedAt = new Date().toISOString()
    const pending = nextPendingListRows(pendingListRows, preview, collectorId, capturedAt, rowsById, excludedProductIds)
    const saved = await runRecovery(['batch', 'pool-save', '--batch-id', batch.batchId], {
      mode: 'quota', quotaRules: rules, quotaTransfers, target, collectorAccountIds: collectorIds,
      collectorAccountId: collectorId, capturedAt, filterFingerprint,
      rows: newRows.map((row) => ({
        ...row, collectedByAccountId: row.collectedByAccountId ?? collectorId,
        capturedAt: row.capturedAt ?? capturedAt
      })),
      excludedProductIds: [...excludedProductIds], revalidateProductIds, sourceState, pendingListRows: pending
    })
    const result = saved.pool as { count?: number; status?: string } | undefined
    if (Number(result?.count) !== rowsById.size) throw new Error('品类配额候选池落盘数量不一致，未进入消费阶段。')
    pendingListRows = pending
    showConfirmedPoolSave(batch.batchId, target, 'quota', result?.status === 'ready' ? 'ready' : 'collecting',
      [...rowsById.values()], rules, quotaTransfers, pending)
  }
  if (occupiedOldIds.size || legacyCategoryCursors || legacyHotSpotCursors || staleIds.length) await savePool([], collectorIds[0], staleIds)
  if (!ready() && collectorIds.some((id) => !collectorAccess.skip(id) && !contexts.has(id))) {
    throw new Error('采集账号缺少可用的本地资源，已保留品类配额检查点。')
  }
  let lastError = ''
  const squareReserve = new Map<string, SelectionCandidate>()
  let transferApplied = false
  let backoffScheduled = false
  let triedCandidateRead = false
  let currentAccountReady = false
  for (const collectorId of collectorIds) {
    if (ready() || currentAccountReady || backoffScheduled || !sourceState.autoResumeAllowed || manualPausePending()) break
    if (collectorAccess.skip(collectorId) || remainingShare(collectorId) === 0) continue
    let verificationRemaining = candidateListVerificationLimit(remainingShare(collectorId))
    const context = contexts.get(collectorId)!
    const collectorState = sourceState.collectors[String(collectorId)] ?? { tabOffsets: {}, samePoolCount: 0, ruleStates: {} }
    collectorState.ruleStates ??= {}
    collectorState.scrollPositions ??= {}
    collectorState.scrollPositions['selectionSquare:categoryPlanVersion'] = 2
    collectorState.scrollPositions['hotSpot:rootOnlyPlanVersion'] = 1
    sourceState.collectors[String(collectorId)] = collectorState
    let browserUsed = false
    let keepCollectorPage = false
    try {
      const start = (collectorState.nextQuotaRuleIndex ?? categoryStartIndex ?? 0) % rules.length
      const orderedRules = [...rules.slice(start), ...rules.slice(0, start)]
      const sourceStart = collectorState.scrollPositions[CANDIDATE_POOL_SOURCE_CURSOR] ?? 0
      const sourceOrder = [...CANDIDATE_POOL_SOURCE_ORDER.slice(sourceStart), ...CANDIDATE_POOL_SOURCE_ORDER.slice(0, sourceStart)]
      const schedule = candidateSourceReadSchedule(sourceOrder.flatMap((sourceKey) => {
        const sourceRules = orderedRules.filter((rule) => rule.sourceKey === sourceKey)
        return Array.from({ length: 3 }, (_, pass) => sourceRules.map((rule) => ({ rule, pass }))).flat()
      }), ({ rule }) => rule.id)
      collectorRules: for (const [scheduleIndex, entry] of schedule.queue.entries()) {
        if (currentAccountReady || manualPausePending() || backoffScheduled || sourceState.autoResumeAllowed === false ||
            remainingShare(collectorId) === 0 || verificationRemaining === 0 ||
            (collectorState.nextRetryAt && Date.parse(collectorState.nextRetryAt) > Date.now())) break
        if (!schedule.shouldRead(entry)) continue
        const { rule, pass } = entry.item
        const ruleTarget = effectiveTargets.get(rule.id) ?? rule.target
        if (countFor(rule.id) >= ruleTarget || remainingSourceShare(collectorId, rule.sourceKey) === 0) continue
        const state: NonNullable<BatchCandidatePool['sourceState']['collectors'][string]['ruleStates']>[string] =
          collectorState.ruleStates[rule.id] ?? { samePoolCount: 0 }
        collectorState.ruleStates[rule.id] = state
        if (state.exhausted) continue
        if (state.nextRetryAt && Date.parse(state.nextRetryAt) > Date.now()) continue
        let ordinaryShortfall = false
        for (let round = pass; round < pass + 1 && countFor(rule.id) < (effectiveTargets.get(rule.id) ?? rule.target); round += 1) {
          if (manualPausePending()) break
          const newRows: SelectionCandidate[] = []
          const priorRows = new Map<string, SelectionCandidate | undefined>()
          let newlyAssignedCount = 0
          let reassignedCount = 0
          let persisted = false
          let saving = false
          let collectorStopReason = ''
          const beforeCommandState = structuredClone(collectorState)
          const priorTabOffset = Number(state.categoryTabOffset ?? 0)
          const priorVerifiedIds = state.listVerificationSeenIds ?? []
          const verificationLimit = boundedCollection ? Math.min(2000, verificationRemaining,
            candidateListVerificationLimit(Math.min(remainingSourceShare(collectorId, rule.sourceKey), ruleTarget - countFor(rule.id)))) : undefined
          reportSelectionProgress(collectorId, '按品类只读采集共享候选池', {
            itemIndex: countFor(rule.id), itemTotal: effectiveTargets.get(rule.id) ?? rule.target,
            message: `${formatQuotaRule(rule)}：${countFor(rule.id)}/${effectiveTargets.get(rule.id) ?? rule.target}，第 ${round + 1} 轮。`
          })
          try {
            const sources = snapshot.sources as SelectionFilterSettings['sources']
            const selection = {
              level1: rule.categoryPath.slice(0, 1), level2: rule.categoryPath.slice(1, 2),
              level3: rule.categoryPath.slice(2, 3)
            }
            triedCandidateRead = true
            const preview = await readBatchCandidateList(batch.batchId, rule.sourceKey, state.samePoolCount, toPlainSelectionPayload({
              profileKey: context.profileKey, profilePath: context.profilePath,
              accountId: collectorId, downloadPath: context.downloadPath,
              settings: {
                ...context.settings, sources: {
                  ...sources, hotSpotEnabled: rule.sourceKey === 'hotSpot',
                  allianceRankEnabled: rule.sourceKey === 'allianceRank',
                  selectionSquareEnabled: rule.sourceKey === 'selectionSquare', rankBoard: rule.rankBoard
                },
                thresholds: snapshot.thresholds, filters: snapshot.filters, bannedWords: snapshot.bannedWords,
                searchKeyword: snapshot.searchKeyword, trendPreference: snapshot.trendPreference,
                excludedCategorySelection: snapshot.excludedCategorySelection,
                selectionMode: rule.sourceKey === 'selectionSquare' && rule.categoryPath.length ? 'category' : 'general',
                categoryMode: rule.sourceKey === 'selectionSquare' && rule.categoryPath.length ? 'manual' : 'auto',
                categorySelection: selection,
                _quotaCategoryPath: rule.categoryPath, _visibleSourcesOnly: true, _candidatePoolCollectOnly: true,
                _collectorSourceKey: rule.sourceKey,
                _categoryStartIndex: categoryStartIndex,
                _candidatePoolLimit: verificationLimit ?? Math.min(2000, Math.max(1, effectiveTargets.get(rule.id) ?? rule.target)),
                _candidateDesiredPoolCount: verificationLimit === undefined
                  ? Math.min(2000, Math.max(1, effectiveTargets.get(rule.id) ?? rule.target))
                  : Math.min(remainingSourceShare(collectorId, rule.sourceKey), ruleTarget - countFor(rule.id)),
                _candidatePoolRawLimit: verificationLimit ?? state.rawLimit ??
                  Math.min(2000, Math.max(40, (effectiveTargets.get(rule.id) ?? rule.target) * 8)),
                ...(verificationLimit === undefined ? {} : {
                  _candidateListVerificationLimit: verificationLimit,
                  _candidateListVerificationSkipIds: [...excludedProductIds, ...priorVerifiedIds,
                    ...[...rowsById.values()].filter((row) => row.quotaRuleId === rule.id).map((row) => row.productId)]
                }),
                _candidatePoolScrollSteps: Math.min(120, Math.max(
                  state.scrollSteps ?? 0,
                  6,
                  Math.ceil((effectiveTargets.get(rule.id) ?? rule.target) / 20)
                )),
                _candidatePoolScrollPosition: state.scrollPosition ?? 0,
                _candidatePoolScrollPositions: {
                  ...collectorState.scrollPositions, [rule.sourceKey]: state.scrollPosition ?? 0
                },
                _candidatePoolPreferredProductIds: eligiblePreferredIds,
                _listCollectorId: collectorId, _pendingListRows: pendingListRows.filter((item) => item.collectedByAccountId === collectorId),
                _categoryDetailSkipIds: state.detailAttemptedIds ?? [],
                _sourceCategoryTabOffsets: { [rule.sourceKey]: priorTabOffset }
              }, previewOnly: true, closeAfterAutomation: true
            }), collectorAccess.canUseListCache(collectorId), () => { browserUsed = true })
            if (preview.ok !== true) throw new Error(String(preview.error ?? '品类采集失败'))
            collectorStopReason = typeof preview.collectorStopReason === 'string' ? preview.collectorStopReason : ''
            const sourceResults = Array.isArray(preview.prioritySourceResults)
              ? preview.prioritySourceResults as PrioritySourceReadResult[] : []
            const sourceResult = sourceResults.find((result) => result.sourceKey === rule.sourceKey)
            if (!collectorStopReason && sourceResult?.readError && accountManualAction(sourceResult.readError, true)) {
              collectorStopReason = sourceResult.readError
            }
            const verification = verificationLimit === undefined || (collectorStopReason && !preview.listVerification)
              ? undefined : requireListVerification(preview, verificationLimit)
            if (verification) {
              verificationRemaining -= verification.checkedIds.length
              state.listVerificationSeenIds = verification.hasMore
                ? [...new Set([...priorVerifiedIds, ...verification.checkedIds])].slice(-6000) : []
            }
            if (!collectorStopReason && preview.listCacheHit !== true && !sourceResult?.readError &&
                (sourceResult?.status === 'read' || sourceResult?.status === 'empty')) await collectorAccess.markReady(collectorId)
            const capturedRows = (!boundedCollection || verification) && Array.isArray(preview.candidates)
              ? preview.candidates as SelectionCandidate[] : []
            const occupiedNewIds = await occupiedPoolProductIds(capturedRows, collectorId, batch.batchId)
            excludeOccupiedPoolProducts(occupiedNewIds, rowsById, excludedProductIds)
            for (const row of capturedRows) {
              if (!/^\d+$/.test(String(row.productId ?? '')) || !String(row.title ?? '').trim() ||
                  excludedProductIds.has(row.productId)) continue
              const sourceRecord = {
                sourceKey: rule.sourceKey,
                categoryPath: [...rule.categoryPath],
                ...(rule.sourceKey === 'allianceRank' ? { rankBoard: rule.rankBoard } : {}),
                ...(row.sourceCategoryId ? { sourceCategoryId: String(row.sourceCategoryId) } : {}),
                ...(row.sourceCategoryName ? { sourceCategoryName: String(row.sourceCategoryName) } : {})
              }
              const existing = rowsById.get(row.productId)
              if (existing) {
                if (!priorRows.has(row.productId)) priorRows.set(row.productId, existing)
                const sources = [...new Set([...(existing.sources ?? []), ...(row.sources ?? []), rule.sourceKey])]
                const sourceRecords = [...(existing.sourceRecords ?? [])]
                if (!sourceRecords.some((item) => item.sourceKey === sourceRecord.sourceKey &&
                    item.categoryPath?.join('/') === sourceRecord.categoryPath.join('/') && item.rankBoard === sourceRecord.rankBoard)) {
                  sourceRecords.push(sourceRecord)
                }
                const currentRuleIndex = rules.findIndex((item) => item.id === rule.id)
                const assignedRuleIndex = rules.findIndex((item) => item.id === existing.quotaRuleId)
                const reassignToEarlierDeficit = assignedRuleIndex > currentRuleIndex &&
                  countFor(rule.id) < (effectiveTargets.get(rule.id) ?? rule.target) &&
                  !existing.fillsCollectorAccountId &&
                  (existing.collectedByAccountId === collectorId || ownShare(collectorId) > 0) &&
                  (!balancedSources || ownSourceShare(collectorId, rule.sourceKey) > 0)
                const assignedCandidate = reassignToEarlierDeficit
                  ? { ...row, quotaRuleId: rule.id, sourceKey: rule.sourceKey, collectedByAccountId: collectorId }
                  : existing
                const merged = { ...assignedCandidate, sources, sourceRecords }
                rowsById.set(row.productId, merged)
                newRows.push(merged)
                if (reassignToEarlierDeficit) reassignedCount += 1
                continue
              }
              const donor = ownSourceShare(collectorId, rule.sourceKey) > 0 ? undefined :
                donorsFor(collectorId).find((id) => ownSourceShare(id, rule.sourceKey) > 0)
              const assigned = {
                ...row, quotaRuleId: rule.id, collectedByAccountId: collectorId, fillsCollectorAccountId: donor,
                sources: [...new Set([...(row.sources ?? []), rule.sourceKey])],
                sourceRecords: [...(row.sourceRecords ?? []), sourceRecord]
              }
              if (countFor(rule.id) >= ruleTarget || remainingShare(collectorId) === 0 ||
                  remainingSourceShare(collectorId, rule.sourceKey) === 0) {
                if (rule.sourceKey === 'selectionSquare' && squareReserve.size < target && !donor) {
                  squareReserve.set(row.productId, { ...assigned, collectedByAccountId: collectorId,
                    capturedAt: row.capturedAt ?? new Date().toISOString() })
                }
                continue
              }
              priorRows.set(row.productId, undefined)
              rowsById.set(row.productId, assigned)
              newRows.push(assigned)
              newlyAssignedCount += 1
            }
            if (collectorStopReason) {
              collectorState.nextQuotaRuleIndex = rules.indexOf(rule)
              collectorState.scrollPositions[CANDIDATE_POOL_SOURCE_CURSOR] = CANDIDATE_POOL_SOURCE_ORDER.indexOf(rule.sourceKey)
              if (accountManualAction(collectorStopReason, true)) {
                await collectorAccess.markBlocked(collectorId, collectorStopReason)
                await savePool(newRows, collectorId, [], preview)
                break collectorRules
              }
              await commitCandidatePoolDetailStop(batch.batchId, collectorId, collectorIds, sourceState,
                collectorStopReason, newlyAssignedCount, formatQuotaRule(rule), async () => {
                  await savePool(newRows, collectorId, [], preview)
                  persisted = true
                  keepCollectorPage = sourceState.autoResumeAllowed === false
                })
              throw new CandidatePoolCollectionStop(collectorStopReason, keepCollectorPage ? collectorId : undefined)
            }
            const sourceFailed = sourceResult?.status === 'skipped' || Boolean(sourceResult?.readError)
            if (!verification?.hasMore && sourceResult) {
              updateCandidateSourceScrollPositions(collectorState, [sourceResult])
            }
            if (!verification?.hasMore && sourceResult?.scrollPosition && typeof sourceResult.scrollPosition === 'object') {
              const position = Number(sourceResult.scrollPosition.top)
              if (Number.isFinite(position) && position >= 0) state.scrollPosition = position
            } else if (!verification?.hasMore &&
                Number.isFinite(Number(sourceResult?.scrollPosition)) && Number(sourceResult?.scrollPosition) >= 0) {
              state.scrollPosition = Number(sourceResult?.scrollPosition)
            }
            const enrichment = preview.categoryEnrichment && typeof preview.categoryEnrichment === 'object'
              ? preview.categoryEnrichment as { detailAttemptedProductIds?: unknown } : undefined
            if (Array.isArray(enrichment?.detailAttemptedProductIds)) {
              state.detailAttemptedIds = [...new Set([
                ...(state.detailAttemptedIds ?? []),
                ...enrichment.detailAttemptedProductIds.map(String).filter((id) => /^\d+$/.test(id))
              ])].slice(-2000)
            }
            const sourceReadLimitReached = verification?.hasMore === true || sourceResult?.sourceReadLimitReached === true ||
              sourceResult?.categoryTabReadLimitReached === true
            const deferredCategories = sourceResult?.deferredCategories ?? []
            const emptyHotSpotCategoryIds = rule.sourceKey === 'hotSpot'
              ? (sourceResult?.categoryTabReads ?? []).filter((entry) => entry.categoryVerification?.emptyReason).map((entry) => entry.categoryIds[0])
              : []
            if (rule.sourceKey === 'hotSpot') {
              const unconfirmed = new Set(state.unconfirmedHotSpotCategoryIds ?? [])
              for (const entry of sourceResult?.categoryTabReads ?? []) unconfirmed.delete(entry.categoryIds[0])
              for (const entry of deferredCategories) {
                if (entry.categoryIds[0]) unconfirmed.add(entry.categoryIds[0])
              }
              state.unconfirmedHotSpotCategoryIds = [...unconfirmed]
            }
            const hasDeferredCategories = deferredCategories.length > 0 ||
              (rule.sourceKey === 'hotSpot' && (state.unconfirmedHotSpotCategoryIds?.length ?? 0) > 0)
            const deferredAtEnd = hasDeferredCategories && !sourceReadLimitReached
            if (!verification?.hasMore && Number.isInteger(sourceResult?.categoryTabNextOffset)) {
              state.categoryTabOffset = Number(sourceResult?.categoryTabNextOffset)
              collectorState.tabOffsets[rule.sourceKey] = state.categoryTabOffset
            }
            const offsetAdvanced = Number(state.categoryTabOffset ?? priorTabOffset) > priorTabOffset
            if (!boundedCollection && sourceReadLimitReached) {
              state.scrollSteps = Math.min(120, Math.max(state.scrollSteps ?? 0, 6, Math.ceil(ruleTarget / 20)) + 24)
              state.rawLimit = Math.min(2000, Math.max(
                state.rawLimit ?? Math.min(2000, Math.max(40, ruleTarget * 8)),
                Math.min(2000, (state.rawLimit ?? Math.min(2000, Math.max(40, ruleTarget * 8))) + 200)
              ))
            }
            state.samePoolCount = newlyAssignedCount || reassignedCount ? 0 : state.samePoolCount + 1
            if (sourceFailed) {
              lastError = `${formatQuotaRule(rule)} 本轮未能读取：${safeCandidateCollectorErrorDetail(sourceResult?.readError || sourceResult?.detail || '来源读取未完成')}`
              state.exhausted = false
              state.nextRetryAt = schedule.defer(entry.item) ? undefined : new Date(Date.now() + 5 * 60_000).toISOString()
            } else if (!deferredAtEnd && (newlyAssignedCount || reassignedCount || offsetAdvanced || verification?.hasMore)) {
              state.exhausted = false
              state.nextRetryAt = undefined
            } else {
              const backoffWasElapsed = Boolean(state.nextRetryAt && Date.parse(state.nextRetryAt) <= Date.now())
              const readComplete = sourceResult !== undefined &&
                (sourceResult.status === 'read' || sourceResult.status === 'empty') &&
                !hasDeferredCategories &&
                !sourceReadLimitReached &&
                Number(sourceResult.categoryTabNextOffset ?? 0) >= Number(sourceResult.categoryTabTotal ?? 0)
              state.exhausted = backoffWasElapsed && readComplete
              state.nextRetryAt = state.exhausted ? undefined :
                new Date(Date.now() + Math.min(30, 5 * 2 ** Math.max(0, state.samePoolCount - 1)) * 60_000).toISOString()
            }
            collectorState.nextRetryAt = undefined
            const nextSource = schedule.queue[scheduleIndex + 1]?.item.rule.sourceKey ?? sourceOrder[0]
            collectorState.scrollPositions[CANDIDATE_POOL_SOURCE_CURSOR] = CANDIDATE_POOL_SOURCE_ORDER.indexOf(nextSource)
            if (categoryStartIndex !== undefined) {
              collectorState.nextQuotaRuleIndex = (rules.indexOf(rule) + 1) % rules.length
            }
            saving = true
            await savePool(newRows, collectorId, [], preview)
            persisted = true
            if (newRows.length && (!boundedCollection || collectorId === lastEligibleCollector)) {
              currentAccountReady = await canUseSavedPool()
            }
            if (verification) {
              await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
                stage: '候选池核验', code: 'INFO_CANDIDATE_LIST_VERIFICATION',
                message: `采集账号 ${collectorId} 核验 ${verification.checkedIds.length}/${verificationLimit} 条，本轮剩余 ${verificationRemaining} 条。`,
                detail: `${formatQuotaRule(rule)}；账号入池份额尚缺 ${remainingShare(collectorId)} 件。`
              })
            }
            if (deferredCategories.length) {
              const deferred = deferredCategories.map(({ categoryIds, reason }) => `${categoryIds.join(' / ')}：${reason}`)
              const refreshedCategories = (sourceResult?.categoryTabReads ?? [])
                .filter((item) => item.refreshedAfterTimeout)
                .map((item) => item.categoryIds.join(' / '))
              await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
                stage: '候选池采集', code: 'WARNING_HOTSPOT_CATEGORY_DEFERRED',
                message: `${formatQuotaRule(rule)} 暂缓读取 ${deferredCategories.length} 个列表超时类目。`,
                detail: [...deferred, ...(refreshedCategories.length ? [`刷新后已读取 ${refreshedCategories.join('、')}`] : []),
                  `类目游标 ${priorTabOffset}→${state.categoryTabOffset ?? priorTabOffset}`,
                  `本轮已确认入池 ${newlyAssignedCount} 件`].join('；')
              })
            }
            if (sourceFailed && sourceResult) {
              const failedPath = sourceResult.failedCategoryPath?.join(' / ')
              await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
                stage: '候选池采集', code: 'WARNING_CANDIDATE_POOL_QUOTA_READ',
                message: `${formatQuotaRule(rule)} 本轮读取未完成，已保存配额和类目游标。${entry.retry ? '本轮补查结束。' : '其余来源完成后补查一次。'}`,
                detail: `${sourceResult.readError || sourceResult.detail || '未取得可确认的热点候选'}${failedPath ? `；失败类目 ${failedPath}` : ''}；本条规则类目游标 ${priorTabOffset}→${state.categoryTabOffset ?? priorTabOffset}；本轮已确认入池 ${newlyAssignedCount} 件。`
              })
              break
            }
            // 仅正常读完的列表可贡献缺额。限流、待验证、超时和未确认的筛选保留检查点。
            ordinaryShortfall = (sourceResult?.status === 'read' || sourceResult?.status === 'empty') &&
              !hasDeferredCategories && !sourceResult.readError &&
              (!boundedCollection || !sourceReadLimitReached) &&
              !(sourceResult.productCount > 0 && sourceResult.parsedCandidateCount === 0) &&
              ((rule.sourceKey !== 'hotSpot' && pass === 2) || (!sourceReadLimitReached &&
                Number(sourceResult.categoryTabNextOffset ?? 0) >= Number(sourceResult.categoryTabTotal ?? 0)))
            if (emptyHotSpotCategoryIds.length) {
              await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
                stage: '候选池采集', code: 'INFO_HOTSPOT_EMPTY_CATEGORY',
                message: '热点空类目已跳过，继续读取后续类目。',
                detail: emptyHotSpotCategoryIds.join('、')
              })
            }
            if (!newlyAssignedCount && !reassignedCount && (offsetAdvanced || sourceReadLimitReached)) continue
            await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
              stage: '候选池采集', code: 'INFO_CANDIDATE_POOL_QUOTA',
              message: `${formatQuotaRule(rule)} ${countFor(rule.id)}/${effectiveTargets.get(rule.id) ?? rule.target}，本轮新增唯一商品 ${newlyAssignedCount} 件、改归属 ${reassignedCount} 件。`,
              detail: `其中补位 ${newRows.filter((row) => row.fillsCollectorAccountId && priorRows.has(row.productId) && !priorRows.get(row.productId)).length} 件；仅核验列表，待补证据 ${pendingListRows.length} 件；已登记 ID 入池前排除 ${occupiedNewIds.size} 件，商品 ID 跨规则去重；本条规则类目游标 ${priorTabOffset}→${state.categoryTabOffset ?? priorTabOffset}。`
            })
            if (currentAccountReady || (!newlyAssignedCount && !reassignedCount)) break
          } catch (cause) {
            if (!persisted) {
              for (const [productId, original] of priorRows) {
                if (original) rowsById.set(productId, original)
                else rowsById.delete(productId)
              }
              restorePoolCollectorCheckpoint(collectorState, beforeCommandState)
            }
            if (collectorStopReason || (saving && !persisted)) throw cause
            const rawError = String(cause instanceof Error ? cause.message : cause)
            const blockReason = collectorPageBlockReason(rawError)
            if (blockReason) {
              await collectorAccess.markBlocked(collectorId, blockReason)
              await savePool([], collectorId)
              break collectorRules
            }
            const hotSpotPageClosed = rule.sourceKey === 'hotSpot' &&
              /热点类目.*页面关闭|target page.*closed|page has been closed|context has been closed|browser has been closed/i.test(rawError)
            const classification = hotSpotPageClosed
              ? 'HOTSPOT_SOURCE_PAGE_CLOSED' : toUserSelectionError(cause).classification
            const shouldBackoff = /HTTP\s*429\b/i.test(rawError) || isBaiyingCooldownClassification(classification)
            if (accountManualAction(rawError)) {
              await collectorAccess.markBlocked(collectorId, safeCandidateCollectorErrorDetail(rawError))
              await savePool([], collectorId)
              break collectorRules
            }
            const requiresAttention = classification === 'ACCOUNT_SWITCH_CAPTCHA' ||
              COLLECTOR_MANUAL_REVIEW_PATTERN.test(rawError)
            collectorState.ruleStates ??= {}
            const retryState: NonNullable<BatchCandidatePool['sourceState']['collectors'][string]['ruleStates']>[string] =
              collectorState.ruleStates[rule.id] ?? { samePoolCount: 0 }
            collectorState.ruleStates[rule.id] = retryState
            retryState.exhausted = false
            if (hotSpotPageClosed) sourceState.autoResumeAllowed = false
            if (shouldBackoff) {
              retryState.nextRetryAt = scheduleCandidatePoolBackoff(sourceState, collectorIds)
              backoffScheduled = true
            } else if (!requiresAttention && !hotSpotPageClosed) {
              retryState.nextRetryAt = schedule.defer(entry.item) ? undefined : new Date(Date.now() + 5 * 60_000).toISOString()
            }
            if (requiresAttention) {
              sourceState.autoResumeAllowed = false
              keepCollectorPage = true
            }
            lastError = `${formatQuotaRule(rule)} 本轮未能读取：${classification || 'COLLECTOR_READ_FAILED'}；${safeCandidateCollectorErrorDetail(rawError)}`
            await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
              stage: '候选池采集', code: 'WARNING_CANDIDATE_POOL_QUOTA_READ',
              message: `${formatQuotaRule(rule)} 本轮未能读取。`,
              detail: `${lastError}；${safeCandidateCollectorErrorDetail(rawError)}`
            })
            await savePool([], collectorId)
            if (requiresAttention) throw cause
            break
          }
        }
        const deficit = Math.max(0, (effectiveTargets.get(rule.id) ?? rule.target) - countFor(rule.id))
        if (balancedSources || currentAccountReady || !deficit || !ordinaryShortfall || rule.sourceKey === 'selectionSquare' ||
            manualPausePending() || sourceState.autoResumeAllowed === false || backoffScheduled) continue
        const receiver = rules.find((other) => other.sourceKey === 'selectionSquare' &&
          other.categoryPath.join('/') === rule.categoryPath.join('/') && collectorIds.some((id) =>
            sourceState.collectors[String(id)]?.ruleStates?.[other.id]?.exhausted !== true))
        if (!receiver) continue
        effectiveTargets.set(rule.id, countFor(rule.id))
        effectiveTargets.set(receiver.id, (effectiveTargets.get(receiver.id) ?? receiver.target) + deficit)
        quotaTransfers.push({ fromRuleId: rule.id, toRuleId: receiver.id, count: deficit, transferredAt: new Date().toISOString() })
        const fill: SelectionCandidate[] = []
        for (const [id, row] of squareReserve) {
          if (fill.length >= deficit) break
          if (row.quotaRuleId !== receiver.id || rowsById.has(id) || excludedProductIds.has(id) ||
              ownShare(row.collectedByAccountId ?? collectorId) === 0) continue
          rowsById.set(id, row)
          fill.push(row)
          squareReserve.delete(id)
        }
        await savePool(fill, collectorId)
        if (fill.length && (!boundedCollection || collectorId === lastEligibleCollector)) {
          currentAccountReady = await canUseSavedPool()
        }
        transferApplied = true
        await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
          stage: '候选池缺额转移', code: 'INFO_CANDIDATE_POOL_QUOTA_TRANSFER',
          message: `${formatQuotaRule(rule)} 列表缺额 ${deficit} 件转给 ${formatQuotaRule(receiver)}。`,
          detail: `本轮已用同范围广场合格商品补入 ${fill.length} 件，按商品 ID 去重，保留统一筛选和总目标。`
        })
      }
    } finally {
      if (browserUsed && !keepCollectorPage) {
        try {
          const closed = await window.api.browser.closeAccount({ accountId: collectorId, profilePath: context.profilePath })
          if (closed.ok !== true) throw new Error('采集账号浏览器关闭未确认')
        } catch {
          sourceState.autoResumeAllowed = false
          await savePool([], collectorId)
          await runRecovery(['batch', 'update', '--batch-id', batch.batchId, '--state', 'needs_retry'])
          throw new Error(`采集账号 ${collectorId} 浏览器关闭未确认，已停止后续账号。`)
        }
      }
    }
  }
  const hasScheduledRead = Object.entries(sourceState.collectors).some(([id, state]) =>
    !collectorAccess.skip(Number(id)) && remainingShare(Number(id)) > 0 &&
    [state.nextRetryAt, ...Object.values(state.ruleStates ?? {})
      .filter((rule) => !rule.exhausted).map((rule) => rule.nextRetryAt)]
      .some((deadline) => deadline && Date.parse(deadline) > Date.now()))
  const collectorWait = collectorAccess.waitingMessage() || (!triedCandidateRead && !hasScheduledRead
    ? `${COLLECTOR_WAIT_NOTICE}。候选池仍有缺额，当前没有可读的采集账号或来源。候选和进度已保留。${collectorAccess.blockedDetails()}`
    : '')
  if (collectorWait && !ready() && !currentAccountReady) {
    const autoResumeAllowed = sourceState.autoResumeAllowed as boolean | undefined
    if (autoResumeAllowed !== false && collectorAccess.loginLostIds().some((id) => ownShare(id) > 0)) {
      candidatePoolLoginWaitBatchId = batch.batchId
    } else {
      sourceState.autoResumeAllowed = false
    }
    await savePool([], collectorIds[0])
  }
  if (transferApplied && !ready() && !currentAccountReady && !backoffScheduled &&
      sourceState.autoResumeAllowed !== false && !collectorWait && !manualPausePending()) {
    const refreshed = await runRecovery(['batch', 'latest'])
    const currentBatch = refreshed.batch as SelectionRecoveryBatch | null
    if (!currentBatch || currentBatch.batchId !== batch.batchId) throw new Error('品类缺额转移后批次检查点发生变化。')
    return collectBatchCandidatePoolByQuota(currentBatch, contexts, canUseSavedPool, collectorAccess)
  }
  if (!matches && rowsById.size === 0) await savePool([], collectorIds[0])
  const refreshed = await runRecovery(['batch', 'latest'])
  const currentBatch = refreshed.batch as SelectionRecoveryBatch | null
  if (!currentBatch || currentBatch.batchId !== batch.batchId) throw new Error('品类配额检查点发生变化。')
  const pool = currentBatch.payload.candidatePool as BatchCandidatePool
  if (!currentAccountReady && (!pool || pool.status !== 'ready')) {
    const deficit = pool?.quotaProgress?.filter((item) => item.deficit > 0)
      .map((item) => `${formatQuotaRule(rules.find((rule) => rule.id === item.ruleId)!)} 缺 ${item.deficit} 件`).join('；') ?? ''
    const consumerStarted = hasStartedSelectionConsumer(currentBatch)
    const consumerStatus = consumerStarted ? '消费账号此前已启动，候选池待补齐' : '消费账号尚未开始'
    await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
      stage: consumerStarted ? '候选池补采' : '候选池采集', code: 'WARNING_CANDIDATE_POOL_TARGET_UNMET',
      message: `品类配额未达标：${deficit}。${consumerStatus}。`,
      detail: collectorWait || lastError || '已保存逐行配额及商品 ID；等待来源产生可核实的新商品。'
    })
    const updated = await runRecovery(['batch', 'update', '--batch-id', batch.batchId, '--state', 'needs_retry'])
    return { batch: updated.batch as SelectionRecoveryBatch, pool, ready: false, collectorWait, readWarning: lastError }
  }
  if (currentBatch.state === 'needs_retry') {
    const updated = await runRecovery(['batch', 'update', '--batch-id', batch.batchId, '--state', 'in_progress'])
    return { batch: updated.batch as SelectionRecoveryBatch, pool, ready: true }
  }
  return { batch: currentBatch, pool, ready: true }
}

async function collectBatchCandidatePool(
  batch: SelectionRecoveryBatch,
  contexts: Map<number, AccountRunContext>,
  canUseSavedPool: () => Promise<boolean>,
  recheckBlockedCollectors: boolean
): Promise<{ batch: SelectionRecoveryBatch; pool: BatchCandidatePool; ready: boolean; autoResumeAllowed?: boolean; collectorWait?: string; readWarning?: string }> {
  const snapshot = batch.payload.settingsSnapshot as Record<string, unknown> | undefined
  if (snapshot && !batch.payload.candidatePool && batch.payload.candidatePoolReuseBatchId) {
    const selectedSourceBatchId = String(batch.payload.candidatePoolReuseBatchId ?? '')
    const reused = await runRecovery(['batch', 'pool-reuse', '--batch-id', batch.batchId], {
      filterFingerprint: batchCandidatePoolFingerprint(snapshot),
      sourceBatchId: selectedSourceBatchId
    })
    const summary = reused.pool as { count?: number; recheckCount?: number; sourceBatchIds?: string[]; detail?: string } | undefined
    const directCount = Number(summary?.count) || 0
    const recheckCount = Number(summary?.recheckCount) || 0
    const sourceIds = summary?.sourceBatchIds ?? []
    if (directCount < 1 && recheckCount < 1) {
      throw new Error('所选历史池没有符合当前批次设置、来源及商品 ID 要求的候选，已保留批次检查点。')
    }
    if (directCount > 0 || recheckCount > 0) {
      const refreshed = await runRecovery(['batch', 'latest'])
      const checkpoint = refreshed.batch as SelectionRecoveryBatch | null
      if (!checkpoint || checkpoint.batchId !== batch.batchId) {
        throw new Error('本机候选池复用后批次检查点发生变化，已停止消费阶段。')
      }
      batch = checkpoint
      showSavedPoolCheckpoint(batch)
      await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
        stage: '候选池采集', code: directCount ? 'INFO_LOCAL_CANDIDATE_POOL_REUSED' : 'INFO_LOCAL_CANDIDATE_POOL_RECHECK_QUEUED',
        message: `从所选历史池复用 ${directCount} 件，另有 ${recheckCount} 个商品 ID 等待重新核验。`,
        detail: `来源批次 ${sourceIds.slice(0, 5).join('、') || selectedSourceBatchId || '未知'}${sourceIds.length > 5 ? ` 等共 ${sourceIds.length} 批` : ''}；历史采集游标及账号加车结果未复用。`
      })
    }
  }
  if (await canUseSavedPool()) {
    const checkpoint = await runRecovery(['batch', 'latest'])
    const savedBatch = checkpoint.batch as SelectionRecoveryBatch | null
    if (!savedBatch || savedBatch.batchId !== batch.batchId) throw new Error('候选池检查点已变化。')
    return { batch: savedBatch, pool: savedBatch.payload.candidatePool as BatchCandidatePool, ready: true }
  }
  const target = Number(snapshot?.candidatePoolTarget)
  const collectorIds = Array.isArray(snapshot?.candidateCollectorAccountIds)
    ? (snapshot?.candidateCollectorAccountIds as unknown[]).map(Number) : []
  const filterFingerprint = batchCandidatePoolFingerprint(snapshot ?? {})
  const oldPool = batch.payload.candidatePool as BatchCandidatePool | undefined
  const poolConfigMatches = oldPool?.target === target && oldPool.collectorAccountIds?.join(',') === collectorIds.join(',') &&
    oldPool.filterFingerprint === filterFingerprint
  const staleIds = poolConfigMatches ? staleSavedPoolIds(oldPool) : []
  const staleIdSet = new Set(staleIds)
  const preferredIds = preferredSavedPoolIds(batch, poolConfigMatches ? oldPool : undefined,
    oldPool?.filterFingerprint === filterFingerprint.slice(POOL_FILTER_VERSION.length) ? oldPool : undefined)
  if (!Number.isInteger(target) || target < 1 || target > 2000 || !collectorIds.length ||
      new Set(collectorIds).size !== collectorIds.length) {
    throw new Error('批次候选池缺少有效的目标数量或至少一个已启用采集账号；未开始消费账号选品。')
  }
  const collectorAccess = await loadCandidatePoolCollectorAccess(batch, collectorIds, recheckBlockedCollectors)
  if (snapshot?.candidatePoolMode === 'quota') {
    return collectBatchCandidatePoolByQuota(batch, contexts, canUseSavedPool, collectorAccess)
  }
  const rowsById = new Map<string, SelectionCandidate>()
  const excludedProductIds = new Set<string>(poolConfigMatches && Array.isArray(oldPool?.excludedProductIds)
    ? oldPool.excludedProductIds : [])
  if (poolConfigMatches && oldPool) {
    for (const row of oldPool.rows ?? []) {
      if (row.analysisRejected === true) { excludedProductIds.add(row.productId); continue }
      if (/^\d+$/.test(String(row.productId ?? '')) && !excludedProductIds.has(row.productId) && !staleIdSet.has(row.productId)) rowsById.set(row.productId, row)
    }
  }
  const boundedCollection = snapshot?.candidateListVerificationPercent === CANDIDATE_LIST_VERIFICATION_PERCENT
  const sequentialQuota = snapshot?.candidateCollectorSequentialQuota === true
  const shareLimitRaw = Number(snapshot?.candidateCollectorShareLimit)
  const effectiveShareLimit = Number.isInteger(shareLimitRaw) && shareLimitRaw >= 1
    ? shareLimitRaw : CANDIDATE_COLLECTOR_SHARE_LIMIT
  const cappedCollectorShares = sequentialQuota || [60, 100].includes(shareLimitRaw)
  const shareLimit = sequentialQuota
    ? effectiveShareLimit
    : (cappedCollectorShares ? shareLimitRaw : Number.POSITIVE_INFINITY)
  const ownShare = (id: number): number => boundedCollection || cappedCollectorShares
    ? (sequentialQuota
      ? collectorSequentialRoundRemaining(target, collectorIds, id, rowsById, shareLimit)
      : collectorPoolRemaining(target, collectorIds, id, rowsById, shareLimit, sequentialQuota))
    : Number.POSITIVE_INFINITY
  const donorsFor = (id: number): number[] =>
    candidateCollectorDonors(collectorIds, id, cappedCollectorShares, collectorAccess)
  const remainingShare = (id: number): number => ownShare(id) +
    donorsFor(id).reduce((sum, donor) => sum + ownShare(donor), 0)
  const occupiedOldIds = await occupiedPoolProductIds([...rowsById.values()], collectorIds[0], batch.batchId)
  excludeOccupiedPoolProducts(occupiedOldIds, rowsById, excludedProductIds)
  const lastEligibleCollector = [...collectorIds].reverse().find((id) =>
    !collectorAccess.skip(id) && remainingShare(id) > 0)
  const eligiblePreferredIds = preferredIds.filter((id) => !excludedProductIds.has(id) && !rowsById.has(id))
  const sourceState: BatchCandidatePool['sourceState'] = oldPool && poolConfigMatches && oldPool.sourceState?.collectors
    ? toPlainSelectionPayload(oldPool.sourceState) : { collectors: {} }
  sourceState.autoResumeAllowed = true
  if (staleIds.length) for (const collector of Object.values(sourceState.collectors)) {
    collector.tabOffsets = {}
    collector.scrollPositions = {}
    collector.nextRetryAt = undefined
    collector.rateLimitCount = 0
    collector.detailAttemptedIds = []
    collector.listVerificationSeenIds = {}
    collector.samePoolCount = 0
  }
  const legacyCategoryCursors = poolConfigMatches && Object.values(sourceState.collectors).some((collector) =>
    collector.scrollPositions?.['selectionSquare:categoryPlanVersion'] !== 2
  )
  if (legacyCategoryCursors) for (const collector of Object.values(sourceState.collectors)) {
    collector.tabOffsets = {}
    collector.scrollPositions = { 'selectionSquare:categoryPlanVersion': 2 }
    collector.samePoolCount = 0
    collector.nextRetryAt = undefined
  }
  const legacyHotSpotCursors = poolConfigMatches && resetHotSpotRootOnlyCursors(sourceState, new Set())
  let pendingListRows = poolConfigMatches ? oldPool?.pendingListRows ?? [] : []
  const savePool = async (rows: SelectionCandidate[], collectorAccountId: number, revalidateProductIds: string[] = [],
                          preview?: Record<string, unknown>): Promise<void> => {
    const capturedAt = new Date().toISOString()
    const pending = nextPendingListRows(pendingListRows, preview, collectorAccountId, capturedAt, rowsById, excludedProductIds)
    const saved = await runRecovery(['batch', 'pool-save', '--batch-id', batch.batchId], {
      target, collectorAccountIds: collectorIds, collectorAccountId, capturedAt, filterFingerprint,
      rows: rows.map((row) => ({ ...row, collectedByAccountId: collectorAccountId, capturedAt: row.capturedAt ?? capturedAt })),
      excludedProductIds: [...excludedProductIds], revalidateProductIds, sourceState, pendingListRows: pending
    })
    const summary = saved.pool as { count?: number; status?: string } | undefined
    if (Number(summary?.count) !== rowsById.size) {
      throw new Error('候选池落盘数量与本轮内存商品 ID 数不一致；已停止进入消费阶段。')
    }
    pendingListRows = pending
    showConfirmedPoolSave(batch.batchId, target, 'total', summary?.status === 'ready' ? 'ready' : 'collecting',
      [...rowsById.values()], [], [], pending)
  }
  if (occupiedOldIds.size || legacyCategoryCursors || legacyHotSpotCursors || staleIds.length) await savePool([], collectorIds[0], staleIds)
  if (rowsById.size < target && collectorIds.some((id) => !collectorAccess.skip(id) && !contexts.has(id))) {
    throw new Error('剔除已登记商品后候选池未达目标，采集账号资源不可用；已保留检查点。')
  }
  let lastError = ''
  let autoResumeAllowed = true
  let backoffScheduled = false
  let triedCandidateRead = false
  const configuredSources = snapshot?.sources && typeof snapshot.sources === 'object'
    ? snapshot.sources as Record<string, unknown> : {}
  const activeSourceOrder = CANDIDATE_POOL_SOURCE_ORDER.filter((key) => configuredSources[`${key}Enabled`] !== false)
  if (!activeSourceOrder.length) throw new Error('候选池没有已启用的来源；未开始采集。')
  let currentAccountReady = false
  if (rowsById.size < target) {
    for (const collectorId of collectorIds) {
      if (currentAccountReady || manualPausePending() || backoffScheduled || !autoResumeAllowed) break
      if (collectorAccess.skip(collectorId) || remainingShare(collectorId) === 0) continue
      let verificationRemaining = candidateListVerificationLimit(remainingShare(collectorId))
      const context = contexts.get(collectorId)!
      const collectorState: BatchCandidatePool['sourceState']['collectors'][string] =
        sourceState.collectors[String(collectorId)] ?? { tabOffsets: {}, samePoolCount: 0 }
      collectorState.scrollPositions ??= {}
      collectorState.scrollPositions['selectionSquare:categoryPlanVersion'] = 2
      collectorState.scrollPositions['hotSpot:rootOnlyPlanVersion'] = 1
      sourceState.collectors[String(collectorId)] = collectorState
      if (collectorState.nextRetryAt && new Date(collectorState.nextRetryAt).getTime() > Date.now()) continue
      const cursor = collectorState.scrollPositions[CANDIDATE_POOL_SOURCE_CURSOR] ?? 0
      const sourceStart = Math.max(0, activeSourceOrder.indexOf(CANDIDATE_POOL_SOURCE_ORDER[cursor]))
      const sourceOrder = [...activeSourceOrder.slice(sourceStart), ...activeSourceOrder.slice(0, sourceStart)]
      const schedule = candidateSourceReadSchedule(
        sourceOrder.flatMap((sourceKey) => [sourceKey, sourceKey, sourceKey]), (sourceKey) => sourceKey
      )
      const finishedSources = new Set<string>()
      let keepCollectorPage = false
      let browserUsed = false
      // 先完成同一来源的本轮读取，每次保存确认后才推进游标或进入下一来源。
      for (const [round, entry] of schedule.queue.entries()) {
        if (rowsById.size >= target || !autoResumeAllowed || manualPausePending() ||
            remainingShare(collectorId) === 0 || verificationRemaining === 0) break
        const sourceKey = entry.item
        if (!schedule.shouldRead(entry) || (finishedSources.has(sourceKey) && !entry.retry)) continue
        const priorVerifiedIds = collectorState.listVerificationSeenIds?.[sourceKey] ?? []
        const verificationLimit = boundedCollection ? Math.min(2000, verificationRemaining,
          candidateListVerificationLimit(Math.min(remainingShare(collectorId), target - rowsById.size))) : undefined
        const before = rowsById.size
        const priorOffsets = JSON.stringify(collectorState.tabOffsets)
        const newRows: SelectionCandidate[] = []
        let persisted = false
        let saving = false
        let collectorStopReason = ''
        const beforeCommandState = structuredClone(collectorState)
        reportSelectionProgress(collectorId, '只读采集共享候选池', {
          itemIndex: before, itemTotal: target,
          message: `采集账号 ${collectorId}：候选池 ${before}/${target}，第 ${round + 1} 轮读取 ${sourceKey}。`
        })
        try {
        try {
          triedCandidateRead = true
          const preview = await readBatchCandidateList(batch.batchId, sourceKey, collectorState.samePoolCount, toPlainSelectionPayload({
            profileKey: context.profileKey, profilePath: context.profilePath,
            accountId: collectorId, downloadPath: context.downloadPath,
            settings: {
              ...context.settings,
              sources: snapshot?.sources, thresholds: snapshot?.thresholds,
              filters: snapshot?.filters, bannedWords: snapshot?.bannedWords,
              searchKeyword: snapshot?.searchKeyword, trendPreference: snapshot?.trendPreference,
              selectionMode: snapshot?.selectionMode, categoryMode: snapshot?.categoryMode,
              categorySelection: snapshot?.categorySelection,
              excludedCategorySelection: snapshot?.excludedCategorySelection,
              _visibleSourcesOnly: true, _candidatePoolCollectOnly: true,
              _collectorSourceKey: sourceKey,
              _categoryStartIndex: savedCategoryStartIndex(batch),
              _candidatePoolLimit: verificationLimit ?? Math.min(2000, target),
              _candidateDesiredPoolCount: verificationLimit === undefined
                ? Math.min(2000, target) : Math.min(remainingShare(collectorId), target - rowsById.size),
              _candidatePoolRawLimit: verificationLimit ?? collectorState.rawLimit ?? Math.min(2000, Math.max(40, target * 8)),
              ...(verificationLimit === undefined ? {} : {
                _candidateListVerificationLimit: verificationLimit,
                _candidateListVerificationSkipIds: [...excludedProductIds, ...priorVerifiedIds, ...rowsById.keys()]
              }),
              _candidatePoolScrollSteps: Math.min(120, Math.max(
                collectorState.scrollSteps ?? 0, 6, Math.ceil(target / 20)
              )),
              _candidatePoolScrollPositions: collectorState.scrollPositions ?? {},
              _candidatePoolPreferredProductIds: eligiblePreferredIds,
              _listCollectorId: collectorId, _pendingListRows: pendingListRows.filter((item) => item.collectedByAccountId === collectorId),
              _categoryDetailSkipIds: collectorState.detailAttemptedIds ?? [],
              _sourceCategoryTabOffsets: collectorState.tabOffsets
            },
            previewOnly: true, closeAfterAutomation: true
          }), collectorAccess.canUseListCache(collectorId), () => { browserUsed = true })
          if (preview.ok !== true) throw new Error(String(preview.error ?? '只读采集失败'))
          collectorStopReason = typeof preview.collectorStopReason === 'string' ? preview.collectorStopReason : ''
          const results = Array.isArray(preview.prioritySourceResults)
            ? preview.prioritySourceResults as PrioritySourceReadResult[] : []
          const currentSourceResult = results.find((result) => result.sourceKey === sourceKey)
          if (!collectorStopReason && currentSourceResult?.readError && accountManualAction(currentSourceResult.readError, true)) {
            collectorStopReason = currentSourceResult.readError
          }
          const verification = verificationLimit === undefined || (collectorStopReason && !preview.listVerification)
            ? undefined : requireListVerification(preview, verificationLimit)
          if (verification) {
            verificationRemaining -= verification.checkedIds.length
            collectorState.listVerificationSeenIds ??= {}
            collectorState.listVerificationSeenIds[sourceKey] = verification.hasMore
              ? [...new Set([...priorVerifiedIds, ...verification.checkedIds])].slice(-6000) : []
          }
          if (!collectorStopReason && preview.listCacheHit !== true && !currentSourceResult?.readError &&
              (currentSourceResult?.status === 'read' || currentSourceResult?.status === 'empty')) await collectorAccess.markReady(collectorId)
          const capturedRows = (!boundedCollection || verification) && Array.isArray(preview.candidates)
            ? preview.candidates as SelectionCandidate[] : []
          const occupiedNewIds = await occupiedPoolProductIds(capturedRows, collectorId, batch.batchId)
          excludeOccupiedPoolProducts(occupiedNewIds, rowsById, excludedProductIds)
          for (const row of capturedRows) {
            if (!/^\d+$/.test(String(row.productId ?? '')) || !String(row.title ?? '').trim() ||
                excludedProductIds.has(row.productId) || rowsById.has(row.productId)) continue
            if ((boundedCollection || cappedCollectorShares) &&
                (remainingShare(collectorId) === 0 || rowsById.size >= target)) break
            const donor = ownShare(collectorId) > 0 ? undefined : donorsFor(collectorId).find((id) => ownShare(id) > 0)
            const assigned = { ...row, collectedByAccountId: collectorId, fillsCollectorAccountId: donor }
            rowsById.set(row.productId, assigned)
            newRows.push(assigned)
          }
          if (collectorStopReason) {
            collectorState.scrollPositions[CANDIDATE_POOL_SOURCE_CURSOR] = CANDIDATE_POOL_SOURCE_ORDER.indexOf(sourceKey)
            if (accountManualAction(collectorStopReason, true)) {
              await collectorAccess.markBlocked(collectorId, collectorStopReason)
              await savePool(newRows, collectorId, [], preview)
              break
            }
            await commitCandidatePoolDetailStop(batch.batchId, collectorId, collectorIds, sourceState,
              collectorStopReason, newRows.length, localPoolSourceLabels[sourceKey], async () => {
                await savePool(newRows, collectorId, [], preview)
                persisted = true
                keepCollectorPage = sourceState.autoResumeAllowed === false
              })
            throw new CandidatePoolCollectionStop(collectorStopReason, keepCollectorPage ? collectorId : undefined)
          }
          const sourceFailed = currentSourceResult?.status === 'skipped' || Boolean(currentSourceResult?.readError)
          if (!verification?.hasMore) updateCandidateSourceScrollPositions(collectorState, results)
          const sourceSummary = results.map((result) => {
            if (result.status === 'disabled') return `${result.label}关闭`
            const failureDetail = result.readError || result.detail || result.sourceOutcome || result.pageListDiagnosis
            const failure = result.status === 'skipped' || result.readError
              ? `，原因：${safeCandidateCollectorErrorDetail(failureDetail).slice(0, 200) || '来源读取未完成'}` : ''
            const remaining = Number.isInteger(result.categoryTabTotal) && Number.isInteger(result.categoryTabNextOffset)
              ? `，分类 ${result.categoryTabNextOffset}/${result.categoryTabTotal}` : ''
            return `${result.label}读取${result.productCount}、来源过滤${result.sourceFilterRejected ?? 0}${remaining}${failure}`
          }).join('；')
          const rejectedRows = Array.isArray(preview.rejectedCandidates) ? preview.rejectedCandidates as SelectionCandidate[] : []
          const rejectedCount = rejectedRows.length
          const rejectionCounts = new Map<string, number>()
          for (const row of rejectedRows) {
            const reason = row.thresholdReasons?.[0] ?? row.analysisStatus ?? '条件未通过'
            rejectionCounts.set(reason, (rejectionCounts.get(reason) ?? 0) + 1)
          }
          const rejectionSummary = [...rejectionCounts].sort((a, b) => b[1] - a[1]).slice(0, 3)
            .map(([reason, count]) => `${reason} ${count} 件`).join('；')
          for (const result of verification?.hasMore ? [] : results) {
            if (Number.isInteger(result.categoryTabNextOffset)) {
              collectorState.tabOffsets[result.sourceKey] = Number(result.categoryTabNextOffset)
            }
          }
          const incompleteSourceRead = results.some((result) =>
            result.sourceReadLimitReached === true || result.categoryTabReadLimitReached === true
          )
          if (!boundedCollection && incompleteSourceRead) {
            collectorState.scrollSteps = Math.min(120, Math.max(
              collectorState.scrollSteps ?? 0, 6, Math.ceil(target / 20)
            ) + 24)
            collectorState.rawLimit = Math.min(2000, Math.max(
              collectorState.rawLimit ?? Math.min(2000, Math.max(40, target * 8)),
              Math.min(2000, (collectorState.rawLimit ?? Math.min(2000, Math.max(40, target * 8))) + 200)
            ))
          }
          const enrichment = preview.categoryEnrichment && typeof preview.categoryEnrichment === 'object'
            ? preview.categoryEnrichment as { detailAttemptedProductIds?: unknown } : undefined
          if (Array.isArray(enrichment?.detailAttemptedProductIds)) {
            collectorState.detailAttemptedIds = [...new Set([
              ...(collectorState.detailAttemptedIds ?? []),
              ...enrichment.detailAttemptedProductIds.map(String).filter((id) => /^\d+$/.test(id))
            ])].slice(-2000)
          }
          const sourceAdvanced = newRows.length > 0 || verification?.hasMore === true ||
            priorOffsets !== JSON.stringify(collectorState.tabOffsets)
          collectorState.samePoolCount = sourceAdvanced ? 0 : collectorState.samePoolCount + 1
          if (sourceAdvanced) collectorState.nextRetryAt = undefined
          if (sourceFailed) {
            lastError = `${localPoolSourceLabels[sourceKey]} 本轮未能读取：${safeCandidateCollectorErrorDetail(currentSourceResult?.readError || currentSourceResult?.detail || '来源读取未完成')}`
            schedule.defer(sourceKey)
          }
          if (!sourceAdvanced || sourceFailed ||
              (!verification?.hasMore && Number(currentSourceResult?.categoryTabTotal ?? 0) > 0 &&
               Number(currentSourceResult?.categoryTabNextOffset ?? 0) >= Number(currentSourceResult?.categoryTabTotal) &&
               currentSourceResult?.sourceReadLimitReached !== true)) finishedSources.add(sourceKey)
          if (finishedSources.size >= activeSourceOrder.length) {
            const minutes = Math.min(30, 5 * 2 ** Math.max(0, collectorState.samePoolCount - 1))
            collectorState.nextRetryAt = new Date(Date.now() + minutes * 60_000).toISOString()
          }
          const nextSource = finishedSources.has(sourceKey)
            ? sourceOrder.find((key) => !finishedSources.has(key)) ?? sourceOrder[0]
            : schedule.queue[round + 1]?.item ?? sourceOrder[0]
          collectorState.scrollPositions[CANDIDATE_POOL_SOURCE_CURSOR] = CANDIDATE_POOL_SOURCE_ORDER.indexOf(nextSource)
          saving = true
          await savePool(newRows, collectorId, [], preview)
          persisted = true
          await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
            stage: '候选池采集', code: 'INFO_CANDIDATE_POOL_COLLECTED',
            message: `采集账号 ${collectorId} 本轮新增 ${newRows.length} 件，池内 ${rowsById.size}/${target}。`,
            detail: `${sourceSummary}；其中补位 ${newRows.filter((row) => row.fillsCollectorAccountId).length} 件；${verification ? `核验 ${verification.checkedIds.length}/${verificationLimit} 条，本轮剩余 ${verificationRemaining} 条；` : ''}已登记 ID 入池前排除 ${occupiedNewIds.size} 件；待补列表证据 ${pendingListRows.length} 件，统一条件淘汰 ${rejectedCount} 件：${rejectionSummary}。来源分类游标已保存；只读采集，未加车或计入账号配额。`
          })
          if (newRows.length && (!boundedCollection || collectorId === lastEligibleCollector)) {
            currentAccountReady = await canUseSavedPool()
          }
          if (currentAccountReady) break
          if ((round + 1) % 3 === 0 && rowsById.size < target) {
            await new Promise<void>((resolve) => window.setTimeout(resolve, 2_000))
          }
        } catch (cause) {
          if (!persisted) {
            for (const row of newRows) rowsById.delete(row.productId)
            restorePoolCollectorCheckpoint(collectorState, beforeCommandState)
          }
          if (collectorStopReason || (saving && !persisted)) throw cause
          const rawError = String(cause instanceof Error ? cause.message : cause)
          const blockReason = collectorPageBlockReason(rawError)
          if (blockReason) {
            await collectorAccess.markBlocked(collectorId, blockReason)
            await savePool([], collectorId)
            break
          }
          const hotSpotPageClosed = sourceKey === 'hotSpot' &&
            /热点类目.*页面关闭|target page.*closed|page has been closed|context has been closed|browser has been closed/i.test(rawError)
          const classification = toUserSelectionError(cause).classification
          if (accountManualAction(rawError)) {
            await collectorAccess.markBlocked(collectorId, safeCandidateCollectorErrorDetail(rawError))
            await savePool([], collectorId)
            break
          }
          lastError = `${localPoolSourceLabels[sourceKey]} 本轮未能读取：${hotSpotPageClosed ? 'HOTSPOT_SOURCE_PAGE_CLOSED' : classification || 'COLLECTOR_READ_FAILED'}；${safeCandidateCollectorErrorDetail(rawError)}`
          await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
            stage: '候选池采集', code: 'WARNING_CANDIDATE_COLLECTOR_SKIPPED',
            message: `采集账号 ${collectorId} 本轮未完成读取。`,
            detail: `${lastError}；${safeCandidateCollectorErrorDetail(rawError)}`
          })
          if (classification === 'ACCOUNT_SWITCH_CAPTCHA' || COLLECTOR_MANUAL_REVIEW_PATTERN.test(rawError)) {
            keepCollectorPage = true
            autoResumeAllowed = false
            sourceState.autoResumeAllowed = false
            await savePool([], collectorId)
            break
          }
          if (hotSpotPageClosed) {
            autoResumeAllowed = false
            sourceState.autoResumeAllowed = false
            await savePool([], collectorId)
            break
          }
          if (/HTTP\s*429\b/i.test(rawError) || isBaiyingCooldownClassification(classification)) {
            scheduleCandidatePoolBackoff(sourceState, collectorIds)
            backoffScheduled = true
            await savePool([], collectorId)
            break
          }
          schedule.defer(sourceKey)
          finishedSources.add(sourceKey)
          await savePool([], collectorId)
        }
        } finally {
          if (browserUsed && !keepCollectorPage) {
            try {
              const closed = await window.api.browser.closeAccount({ accountId: collectorId, profilePath: context.profilePath })
              if (closed.ok !== true) throw new Error('客户端未确认采集账号浏览器关闭')
            } catch {
              sourceState.autoResumeAllowed = false
              await savePool([], collectorId)
              await runRecovery(['batch', 'update', '--batch-id', batch.batchId, '--state', 'needs_retry'])
              throw new Error(`采集账号 ${collectorId} 浏览器关闭未确认；为避免同时打开两个账号，已停止后续采集。`)
            }
          }
        }
      }
    }
  }
  const hasScheduledRead = Object.entries(sourceState.collectors).some(([id, state]) =>
    !collectorAccess.skip(Number(id)) && remainingShare(Number(id)) > 0 &&
    [state.nextRetryAt, ...Object.values(state.ruleStates ?? {})
      .filter((rule) => !rule.exhausted).map((rule) => rule.nextRetryAt)]
      .some((deadline) => deadline && Date.parse(deadline) > Date.now()))
  const collectorWait = collectorAccess.waitingMessage() || (!triedCandidateRead && !hasScheduledRead
    ? `${COLLECTOR_WAIT_NOTICE}。候选池仍有缺额，当前没有可读的采集账号或来源。候选和进度已保留。${collectorAccess.blockedDetails()}`
    : '')
  if (collectorWait && rowsById.size < target && !currentAccountReady) {
    if (sourceState.autoResumeAllowed !== false && collectorAccess.loginLostIds().some((id) => ownShare(id) > 0)) {
      candidatePoolLoginWaitBatchId = batch.batchId
    } else {
      sourceState.autoResumeAllowed = false
    }
    await savePool([], collectorIds[0])
  } else if (!oldPool && rowsById.size === 0) {
    await savePool([], collectorIds[0])
  }
  const refreshed = await runRecovery(['batch', 'latest'])
  const currentBatch = refreshed.batch as SelectionRecoveryBatch | null
  if (!currentBatch || currentBatch.batchId !== batch.batchId) throw new Error('候选池采集后批次检查点发生变化；已停止消费阶段。')
  const pool = currentBatch.payload.candidatePool as BatchCandidatePool
  if (!currentAccountReady && (!pool || pool.rows.length < target)) {
    const consumerStarted = hasStartedSelectionConsumer(currentBatch)
    const consumerStatus = consumerStarted ? '消费账号此前已启动，候选池待补齐' : '消费账号尚未开始'
    await runRecovery(['log', 'append', '--batch-id', batch.batchId, '--account-id', '0'], {
      stage: consumerStarted ? '候选池补采' : '候选池采集', code: 'WARNING_CANDIDATE_POOL_TARGET_UNMET',
      message: `共享候选池 ${pool?.rows.length ?? 0}/${target}，未达到设定目标。${consumerStatus}。`,
      detail: collectorWait || lastError || '已保留采集游标和商品 ID，等待来源产生新商品后续读。'
    })
    const updated = await runRecovery(['batch', 'update', '--batch-id', batch.batchId, '--state', 'needs_retry'])
    return { batch: updated.batch as SelectionRecoveryBatch, pool, ready: false, collectorWait, readWarning: lastError,
      autoResumeAllowed: autoResumeAllowed && sourceState.autoResumeAllowed !== false }
  }
  if (currentBatch.state === 'needs_retry') {
    const updated = await runRecovery(['batch', 'update', '--batch-id', batch.batchId, '--state', 'in_progress'])
    return { batch: updated.batch as SelectionRecoveryBatch, pool, ready: true }
  }
  return { batch: currentBatch, pool, ready: true }
}


async function prepareBatchCandidatePlans(
  targets: AccountRow[],
  contexts: Map<number, AccountRunContext>,
  reviewedAccountId?: number | null,
  reviewedProducts?: ReadonlySet<string>,
  accountSwitchFailures?: Map<number, AccountSwitchFailure>,
  seededPreviewPlans?: ReadonlyMap<number, AccountCandidatePlan>,
  batchSeed: string = window.crypto.randomUUID(),
  keepBrowserOpen = false,
  collectorPool?: BatchCandidatePool
): Promise<Map<number, AccountCandidatePlan>> {
  const poolRows = new Map<number, SelectionCandidate[]>()
  const sourceIdsByAccount = new Map<number, Map<string, Set<string>>>()
  const collectedSourceIdsByAccount = new Map<number, Map<string, Set<string>>>()
  const registryExcludedByAccount = new Map<number, Array<{ candidate: SelectionCandidate; reason: string }>>()
  const rejectedByAccount = new Map<number, SelectionCandidate[]>()
  const sourcesByAccount = new Map<number, PrioritySourceReadResult[]>()
  const warningsByAccount = new Map<number, string[]>()
  const categoryEnrichmentByAccount = new Map<number, AccountCandidatePlan['categoryEnrichment']>()
  const recommendationsByAccount = new Map<number, AccountCandidatePlan['recommendedCategories']>()
  const capacities = new Map<number, number>()
  const names = new Map(targets.map((account) => [account.id, account.name]))
  const sharedPools = new Map<string, {
    rows: SelectionCandidate[]
    createdByAccountId: number
    filterFingerprint: string
    visibilityFingerprint: string
    dataCapturedAt: string
    rejectedCandidates: SelectionCandidate[]
    prioritySourceResults: PrioritySourceReadResult[]
    warnings: string[]
    categoryEnrichment?: AccountCandidatePlan['categoryEnrichment']
  }>()
  const poolReuseMetaByAccount = new Map<number, AccountCandidatePlan['candidatePoolMeta']>()
  const sharedPoolRowsByAccount = new Map<number, SelectionCandidate[]>()
  const pendingByAccount = new Map<number, {
    account: AccountRow
    settings: Record<string, unknown>
    preview: Record<string, unknown>
    rows: SelectionCandidate[]
    targetCount: number
  }>()

  const orderedTargets = [...targets].sort((left, right) => left.id - right.id)
  for (const [targetIndex, account] of orderedTargets.entries()) {
    const context = contexts.get(account.id)
    if (!context) throw new Error(`账号「${account.name}」缺少运行设置，未开始批次候选采集。`)
    const settings: Record<string, unknown> = {
      ...context.settings,
      _visibleSourcesOnly: true,
      _candidatePoolCollectOnly: true,
      _candidatePoolLimit: 200
    }
    const filterFingerprint = selectionFilterFingerprint(settings)
    const visibilityFingerprint = selectionPoolVisibilityFingerprint(
      context.resolvedProfilePath ?? context.profilePath
    )
    const samePoolAccountCount = visibilityFingerprint
      ? orderedTargets.filter((other) => {
          const otherContext = contexts.get(other.id)
          return otherContext &&
            selectionFilterFingerprint(otherContext.settings) === filterFingerprint &&
            selectionPoolVisibilityFingerprint(otherContext.resolvedProfilePath ?? otherContext.profilePath) === visibilityFingerprint
        }).length
      : 1
    const configuredTarget = Number(context.settings.candidateLimit ?? 5)
    settings._candidateDesiredPoolCount = Math.min(200,
      Math.max(1, Number.isFinite(configuredTarget) ? configuredTarget : 5) * samePoolAccountCount)
    const sharedPoolKey = `${filterFingerprint}\u0000${visibilityFingerprint}`
    const sameFilterDifferentVisibility = [...sharedPools.values()].some((pool) =>
      pool.filterFingerprint === filterFingerprint && pool.visibilityFingerprint !== visibilityFingerprint
    )
    const seededPlan = seededPreviewPlans?.get(account.id)
    const seededRows = seededPlan?.candidatePool
    const seededSharedRows = seededPlan?.sharedCandidatePool
    const seededMeta = seededPlan?.candidatePoolMeta
    const reusableSharedPool = collectorPool
      ? {
          rows: collectorPool.rows,
          createdByAccountId: collectorPool.collectorAccountIds[0],
          filterFingerprint,
          visibilityFingerprint,
          dataCapturedAt: collectorPool.capturedAt,
          rejectedCandidates: [] as SelectionCandidate[],
          prioritySourceResults: [] as PrioritySourceReadResult[],
          warnings: ['本批共用只读采集池；当前账号仍须按精确商品 ID 核验详情、实际筛选条件和加车结果。'],
          categoryEnrichment: undefined
        }
      : seededSharedRows?.length
      ? {
          rows: seededSharedRows,
          createdByAccountId: seededMeta?.createdByAccountId ?? account.id,
          filterFingerprint: seededMeta?.filterFingerprint ?? filterFingerprint,
          visibilityFingerprint: seededMeta?.visibilityFingerprint ?? visibilityFingerprint,
          dataCapturedAt: seededMeta?.dataCapturedAt ?? new Date().toISOString(),
          rejectedCandidates: seededPlan?.rejectedCandidates ?? [],
          prioritySourceResults: seededPlan?.prioritySourceResults ?? [],
          warnings: seededPlan?.warnings ?? [],
          categoryEnrichment: seededPlan?.categoryEnrichment
        }
      : sharedPools.get(sharedPoolKey)
    const reuseAllowed = Boolean(collectorPool || (reusableSharedPool?.rows.length &&
      reusableSharedPool.filterFingerprint === filterFingerprint &&
      reusableSharedPool.visibilityFingerprint === visibilityFingerprint &&
      visibilityFingerprint))
    const poolReuseReason = reuseAllowed
      ? collectorPool
        ? `复用采集账号只读收集的 ${collectorPool.rows.length} 个商品 ID；当前账号按自身登录态和设置重新核验。`
        : `条件指纹 ${filterFingerprint.slice(0, 12)}、来源可见范围指纹一致，复用账号 ${reusableSharedPool!.createdByAccountId} 的候选数据（采集于 ${reusableSharedPool!.dataCapturedAt}）。`
      : sameFilterDifferentVisibility
        ? '筛选条件一致但来源账号权限或可见范围指纹不同，未复用候选池。'
        : !visibilityFingerprint
          ? '来源账号可见范围未确认，未复用候选池。'
          : seededRows?.length
            ? '预览候选池缺少可验证的来源指纹，未跨账号复用。'
            : '当前批次没有可复用的同条件候选池，创建新池。'
    reportSelectionProgress(account.id, '统一采集候选池', {
      accountIndex: targetIndex + 1,
      accountTotal: orderedTargets.length,
      completedAccounts: targetIndex,
      message: reuseAllowed
        ? `复用账号 ${reusableSharedPool!.createdByAccountId} 的统一候选池，并重新检查本账号登记、配额和商品状态（${poolReuseReason}）`
        : `只读采集热点趋势、联盟榜单和选品广场并统一筛选（${poolReuseReason}）`
    })
    let preview: Record<string, unknown>
    try {
      const previewRequest: Promise<Record<string, unknown>> = reuseAllowed
        ? Promise.resolve({
            ok: true,
            candidates: reusableSharedPool!.rows,
            rejectedCandidates: reusableSharedPool!.rejectedCandidates,
            warnings: [...reusableSharedPool!.warnings, poolReuseReason],
            prioritySourceResults: reusableSharedPool!.prioritySourceResults,
            recommendedCategories: seededPlan?.recommendedCategories ?? [],
            categoryEnrichment: reusableSharedPool!.categoryEnrichment
          })
        : window.api.browser.runBaiyingSelection(toPlainSelectionPayload({
            profileKey: context.profileKey,
            profilePath: context.profilePath,
            settings,
            accountId: account.id,
            downloadPath: context.downloadPath,
            previewOnly: true,
            closeAfterAutomation: !keepBrowserOpen
          }))
      preview = await previewRequest
    } catch (cause) {
      const classification = toUserSelectionError(cause).classification
      if (accountSwitchFailures && (
        classification === 'ACCOUNT_SWITCH_CAPTCHA' || classification === 'ACCOUNT_SWITCH_LOGIN' ||
        classification === 'ACCOUNT_SWITCH_DISCONNECT' || classification === 'LOGIN_OR_PAGE_STATE_UNCONFIRMED' ||
        classification === 'SEARCHBOX_ZERO_EXHAUSTED' || classification === 'SEARCHBOX_CONTROL_EXHAUSTED'
      )) {
        accountSwitchFailures.set(account.id, createAccountSwitchFailure(account, cause, classification))
        continue
      }
      throw cause
    }
    if (preview.ok !== true) {
      const cause = new Error(`账号「${account.name}」只读候选采集失败：${String(preview.error ?? '未知错误')}`)
      const classification = toUserSelectionError(cause).classification
      if (accountSwitchFailures && (
        classification === 'ACCOUNT_SWITCH_CAPTCHA' || classification === 'ACCOUNT_SWITCH_LOGIN' ||
        classification === 'ACCOUNT_SWITCH_DISCONNECT' || classification === 'LOGIN_OR_PAGE_STATE_UNCONFIRMED' ||
        classification === 'SEARCHBOX_ZERO_EXHAUSTED' || classification === 'SEARCHBOX_CONTROL_EXHAUSTED'
      )) {
        accountSwitchFailures.set(account.id, createAccountSwitchFailure(account, cause, classification))
        continue
      }
      throw cause
    }
    const rows = Array.isArray(preview.candidates) ? preview.candidates as SelectionCandidate[] : []
    if (!reuseAllowed && rows.length) {
      sharedPools.set(sharedPoolKey, {
        rows: rows.map((row) => ({ ...row })),
        createdByAccountId: account.id,
        filterFingerprint,
        visibilityFingerprint,
        dataCapturedAt: new Date().toISOString(),
        rejectedCandidates: Array.isArray(preview.rejectedCandidates) ? preview.rejectedCandidates as SelectionCandidate[] : [],
        prioritySourceResults: Array.isArray(preview.prioritySourceResults) ? preview.prioritySourceResults as PrioritySourceReadResult[] : [],
        warnings: Array.isArray(preview.warnings) ? preview.warnings.map(String) : [],
        categoryEnrichment: preview.categoryEnrichment && typeof preview.categoryEnrichment === 'object'
          ? preview.categoryEnrichment as AccountCandidatePlan['categoryEnrichment'] : undefined
      })
    }
    const sharedPool = reuseAllowed ? reusableSharedPool! : sharedPools.get(sharedPoolKey)
    sharedPoolRowsByAccount.set(account.id, sharedPool?.rows ?? rows)
    poolReuseMetaByAccount.set(account.id, {
      createdByAccountId: sharedPool?.createdByAccountId ?? account.id,
      filterFingerprint,
      visibilityFingerprint,
      dataCapturedAt: sharedPool?.dataCapturedAt ?? new Date().toISOString(),
      reuseStatus: reuseAllowed ? 'reused' : 'created',
      reuseReason: poolReuseReason
    })
    collectedSourceIdsByAccount.set(account.id, new Map(
      [...new Set(rows.flatMap((candidate) => candidate.sources ?? []))].map((sourceKey) => [
        sourceKey,
        new Set(rows.filter((candidate) => candidate.sources?.includes(sourceKey)).map((candidate) => candidate.productId))
      ])
    ))
    const rawTarget = Number(settings.candidateLimit ?? 5)
    const targetCount = Number.isFinite(rawTarget) ? Math.max(1, Math.min(10, rawTarget)) : 5
    pendingByAccount.set(account.id, { account, settings, preview, rows, targetCount })
  }

  if (pendingByAccount.size) {
    for (const account of pendingByAccount.keys()) {
      reportSelectionProgress(account, '核对选品登记记录', {
        accountIndex: orderedTargets.findIndex((item) => item.id === account) + 1,
        accountTotal: orderedTargets.length,
        message: `正在查询 ${pendingByAccount.size} 个账号的商品 ID 登记。`
      })
    }
  }
  const registrySnapshots = await window.api.browser.getSelectionRegistryBatchSnapshot(
    [...pendingByAccount.values()].map(({ account, rows }) => ({
      accountKey: registryAccountKey(account.id),
      candidates: rows.map((candidate) => ({
        productId: candidate.productId,
        leafCategoryId: candidateLeafCategoryId(candidate)
      }))
    }))
  )

  for (const [targetIndex, account] of orderedTargets.entries()) {
    const pending = pendingByAccount.get(account.id)
    if (!pending) continue
    const { settings, preview, rows: rawRows, targetCount } = pending
    const snapshot = registrySnapshots[registryAccountKey(account.id)]
    if (!snapshot) throw new Error(`账号「${account.name}」缺少本机商品 ID 查重结果；已停止本轮选品。`)
    const registry = filterRowsByLocalRegistry(
      rawRows,
      snapshot,
      targetCount,
      settings.selectionMode === 'category' ? 'category' : 'general',
      Boolean(collectorPool)
    )
    const bannedCategories = settings.excludedCategorySelection as typeof DEFAULTS.excludedCategorySelection | undefined
    const manualCategories = settings.selectionMode === 'category' && settings.categoryMode === 'manual'
      ? settings.categorySelection as typeof DEFAULTS.categorySelection | undefined : undefined
    const enabledSources = settings.sources as Partial<typeof DEFAULTS.sources> | undefined
    const levels: CategoryLevel[] = ['level1', 'level2', 'level3']
    let rows = collectorPool ? registry.candidates.filter((candidate) => {
      if (matchedSelectionTitleBannedWord(candidate.title, settings)) return false
      const sources = candidate.sources?.length ? candidate.sources : [candidate.sourceKey as CandidateSource]
      if (sources.every((source) => source && enabledSources?.[`${source}Enabled`] === false)) return false
      const path = candidate.categoryIds?.length ? candidate.categoryIds : candidate.sourceCategoryIds ?? []
      return levels.every((level, i) => {
        const id = String(path[i] ?? '')
        if (!id) return true
        if (bannedCategories?.[level]?.some((excluded) => categoryIdMatches(id, excluded))) return false
        const allowed = manualCategories?.[level]
        return !allowed?.length || allowed.some((value) => categoryIdMatches(id, value))
      })
    }) : registry.candidates
    if (account.id === reviewedAccountId && reviewedProducts) {
      rows = rows.filter((candidate) => reviewedProducts.has(candidate.productId))
    }
    const excluded = [...registry.excluded]
    if (collectorPool && rows.length) {
      const result = await runRecovery(['batch', 'pool-match'], { settings, rows })
      if (!result.rejected || typeof result.rejected !== 'object' || Array.isArray(result.rejected)) {
        throw new Error(String(result.error || '未能核对当前账号的候选筛选条件。'))
      }
      const rejected = result.rejected as Record<string, string[]>
      rows = rows.filter((candidate) => {
        const reasons = rejected[candidate.productId]
        if (!reasons?.length) return true
        excluded.push({ candidate, reason: reasons.join('；') })
        return false
      })
      if (Object.keys(rejected).length && batchSeed) {
        await runRecovery(['log', 'append', '--batch-id', batchSeed, '--account-id', String(account.id)], {
          stage: '候选筛选', code: 'INFO_ACCOUNT_POOL_FILTERED',
          message: `分配前已排除 ${Object.keys(rejected).length} 件不符合账号设置的商品。`,
          detail: Object.entries(rejected).slice(0, 12).map(([id, reasons]) => `${id} ${reasons.join('；')}`).join('；')
        })
      }
    }
    const savedTask = recoveryBatch.value?.batchId === batchSeed
      ? recoveryBatch.value.accounts.find((item) => item.accountId === account.id) : undefined
    const remainingCapacity = remainingBatchPublishSlots(savedTask?.completed ?? [], targetCount)
    reportSelectionProgress(account.id, '核对本批发布缺额', {
      accountIndex: targetIndex + 1,
      accountTotal: orderedTargets.length,
      completedAccounts: targetIndex,
      percent: 100,
      message: `本批已发布和待发布商品之外，还需补 ${remainingCapacity} 件。`
    })
    const publishLocks = await loadProductPublishLocks(account.id, rows.map((candidate) => candidate.productId))
    rows = rows.filter((candidate) => {
      const lock = publishLocks.get(candidate.productId)
      if (lock) {
        excluded.push({ candidate, reason: '该商品已有排队或已发布任务' })
        return false
      }
      return true
    })
    poolRows.set(account.id, rows)
    sourceIdsByAccount.set(account.id, new Map(
      [...new Set(rows.flatMap((candidate) => candidate.sources ?? []))].map((sourceKey) => [
        sourceKey,
        new Set(rows.filter((candidate) => candidate.sources?.includes(sourceKey)).map((candidate) => candidate.productId))
      ])
    ))
    registryExcludedByAccount.set(account.id, excluded)
    rejectedByAccount.set(account.id, Array.isArray(preview.rejectedCandidates)
      ? preview.rejectedCandidates as SelectionCandidate[] : [])
    sourcesByAccount.set(account.id, Array.isArray(preview.prioritySourceResults)
      ? preview.prioritySourceResults as PrioritySourceReadResult[] : [])
    const registryStatus = snapshot as unknown as {
      warning?: unknown
      syncConflicts?: Array<{ productId?: unknown; reason?: unknown }>
    }
    const registryWarnings = [
      ...(registryStatus.warning ? [String(registryStatus.warning)] : []),
      ...(registryStatus.syncConflicts?.length
        ? [`服务器同步发现 ${registryStatus.syncConflicts.length} 个跨客户端冲突；保留本机已确认加车事实并从后续候选排除。商品 ID：${registryStatus.syncConflicts.slice(0, 20).map((item) => String(item.productId ?? '')).join('、')}`] : [])
    ]
    warningsByAccount.set(account.id, [
      ...(Array.isArray(preview.warnings) ? preview.warnings.map(String) : []),
      ...registryWarnings
    ])
    categoryEnrichmentByAccount.set(account.id, preview.categoryEnrichment && typeof preview.categoryEnrichment === 'object'
      ? preview.categoryEnrichment as AccountCandidatePlan['categoryEnrichment'] : undefined)
    recommendationsByAccount.set(account.id, Array.isArray(preview.recommendedCategories)
      ? preview.recommendedCategories as AccountCandidatePlan['recommendedCategories'] : registry.recommendations)
    capacities.set(account.id, remainingCapacity)
    reportSelectionProgress(account.id, '统一采集候选池', {
      accountIndex: targetIndex + 1,
      accountTotal: orderedTargets.length,
      completedAccounts: targetIndex + 1,
      message: `账号 ${targetIndex + 1}/${orderedTargets.length}：来源候选 ${rawRows.length} 个；本机/任务/配额排除 ${excluded.length} 个；可分配容量 ${remainingCapacity}`
    })
  }

  const scoredPools = scoreUnifiedCandidatePools(poolRows)
  const rankedPools = new Map([...scoredPools].map(([accountId, candidates]) => [
    accountId,
    accountId === reviewedAccountId && reviewedProducts !== undefined
      ? candidates
      : rankCandidatesForBatch(candidates, batchSeed)
  ] as const))
  const successfulTargets = targets.filter((account) => !accountSwitchFailures?.has(account.id))
  for (const account of successfulTargets) {
    const context = contexts.get(account.id)
    const settings = context?.settings ?? {}
    const requestedLimit = Number(settings.candidateLimit ?? 5)
    const targetCount = Number.isFinite(requestedLimit) ? Math.max(1, Math.min(10, requestedLimit)) : 5
    const ranked = rankByRecommendedCategories(rankedPools.get(account.id) ?? [], {}, targetCount)
    recommendationsByAccount.set(account.id, ranked.recommendations)
  }
  const allocations = allocateExclusiveCandidates([...rankedPools.entries()].map(([accountId, candidates]) => {
    const targetCapacity = capacities.get(accountId) ?? 0
    const manuallyReviewed = accountId === reviewedAccountId && reviewedProducts !== undefined
    // 本地快照过滤后才做批次随机排序；自动模式保留最多 50 个候选供最终事务冲突时补位。
    // 人工勾选仍按原有分数顺序和目标三倍上限处理，不随机替用户改选。
    return {
      accountId,
      accountName: names.get(accountId) ?? `账号 ${accountId}`,
      capacity: Math.min(candidates.length, manuallyReviewed
        ? targetCapacity * 3
        : targetCapacity > 0 ? BATCH_FALLBACK_CANDIDATE_LIMIT : 0),
      candidates
    }
  }))
  const plans = new Map<number, AccountCandidatePlan>()
  for (const account of successfulTargets) {
    const allocation = allocations.get(account.id)
    const winners = allocation?.candidates ?? []
    const mutualSkips = allocation?.skipped ?? []
    const recommendationOrder = new Map((recommendationsByAccount.get(account.id) ?? [])
      .map((row, index) => [row.categoryId, index]))
    winners.sort((left, right) => {
      const categoryOrder = (recommendationOrder.get(candidateLeafCategoryId(left)) ?? Number.MAX_SAFE_INTEGER) -
        (recommendationOrder.get(candidateLeafCategoryId(right)) ?? Number.MAX_SAFE_INTEGER)
      if (categoryOrder) return categoryOrder
      const leftRandomKey = Number(left.batchRandomKey)
      const rightRandomKey = Number(right.batchRandomKey)
      if (Number.isFinite(leftRandomKey) && Number.isFinite(rightRandomKey)) return leftRandomKey - rightRandomKey
      return Number(right.unifiedScore ?? 0) - Number(left.unifiedScore ?? 0)
    })
    const sources = sourcesByAccount.get(account.id) ?? []
    const sourceIds = sourceIdsByAccount.get(account.id) ?? new Map<string, Set<string>>()
    const collectedSourceIds = collectedSourceIdsByAccount.get(account.id) ?? new Map<string, Set<string>>()
    const registryExcluded = registryExcludedByAccount.get(account.id) ?? []
    const productMutexIds = new Set(registryExcluded
      .filter((item) => /商品 ID.*(?:全账号池|已登记|预留|待核查)/.test(item.reason))
      .map((item) => item.candidate.productId))
    const classFilteredIds = new Set(registryExcluded
      .filter((item) => /末级类目|品类模式|类目/.test(item.reason))
      .map((item) => item.candidate.productId))
    for (const source of sources) {
      const sourceKey = source.sourceKey as CandidateSource
      const ids = sourceIds.get(sourceKey) ?? new Set<string>()
      const collectedIds = collectedSourceIds.get(sourceKey) ?? new Set<string>()
      const eligibleRows = (rankedPools.get(account.id) ?? []).filter((candidate) => ids.has(candidate.productId))
      source.passedCandidateCount = eligibleRows.length
      source.weightedHitCount = eligibleRows.filter((candidate) => (candidate.hotOrRankBoost ?? 0) > 0).length
      source.mutualExclusionSkippedCount = new Set([
        ...mutualSkips.filter((candidate) => collectedIds.has(candidate.productId)).map((candidate) => candidate.productId),
        ...[...productMutexIds].filter((productId) => collectedIds.has(productId))
      ]).size
      source.categoryFilteredCount = Math.max(0, Number(source.categoryFilteredCount) || 0) +
        [...classFilteredIds].filter((productId) => collectedIds.has(productId)).length
    }
    plans.set(account.id, {
      candidates: collectorPool
        ? winners.map((candidate, index) => ({ ...candidate, cardIndex: index }))
        : winners,
      remainingCapacity: capacities.get(account.id),
      candidatePool: rankedPools.get(account.id) ?? [],
      sharedCandidatePool: sharedPoolRowsByAccount.get(account.id) ?? [],
      candidatePoolMeta: poolReuseMetaByAccount.get(account.id),
      registryExcluded: registryExcludedByAccount.get(account.id) ?? [],
      mutualExclusionSkipped: mutualSkips,
      rejectedCandidates: rejectedByAccount.get(account.id) ?? [],
      prioritySourceResults: sources,
      warnings: warningsByAccount.get(account.id) ?? [],
      recommendedCategories: recommendationsByAccount.get(account.id) ?? [],
      categoryEnrichment: categoryEnrichmentByAccount.get(account.id)
    })
    reportSelectionProgress(account.id, '候选统一评分、ID 去重与账号分配', {
      percent: 100,
      message: `候选计划已整理：保留 ${winners.length} 个可用候选，登记/互斥排除 ${registryExcluded.length + mutualSkips.length} 个。`
    })
  }
  return plans
}

function reusablePreviewCandidatePlans(
  targets: readonly AccountRow[],
  contexts: ReadonlyMap<number, AccountRunContext>
): Map<number, AccountCandidatePlan> {
  const cache = previewCandidatePool.value
  if (!cache) return new Map()
  const matching = targets.filter((account) => {
    const context = contexts.get(account.id)
    if (!context) return false
    return selectionFilterFingerprint(context.settings) === cache.filterFingerprint &&
      selectionPoolVisibilityFingerprint(context.resolvedProfilePath ?? context.profilePath) === cache.visibilityFingerprint &&
      Boolean(cache.visibilityFingerprint) &&
      Date.now() - Date.parse(cache.dataCapturedAt) <= 10 * 60 * 1000
  })
  if (!matching.length) return new Map()
  return new Map(matching.map((account) => [account.id, {
    ...cache.plan,
    candidatePoolMeta: {
      ...(cache.plan.candidatePoolMeta ?? {
        createdByAccountId: cache.createdByAccountId,
        filterFingerprint: cache.filterFingerprint,
        visibilityFingerprint: cache.visibilityFingerprint,
        dataCapturedAt: cache.dataCapturedAt,
        reuseStatus: 'created' as const
      }),
      createdByAccountId: cache.createdByAccountId,
      filterFingerprint: cache.filterFingerprint,
      visibilityFingerprint: cache.visibilityFingerprint,
      dataCapturedAt: cache.dataCapturedAt,
      reuseStatus: account.id === cache.createdByAccountId ? 'created' : 'reused',
      reuseReason: account.id === cache.createdByAccountId
        ? '复用当前账号刚建立的预览候选池。'
        : `复用账号 ${cache.createdByAccountId} 的预览候选池。`
    }
  }]))
}

async function prepareAccountRunContext(
  targetAccountId: number,
  globalSnapshot: Record<string, unknown>,
  accountSettingsOverride?: Record<string, unknown>
): Promise<AccountRunContext> {
  const saved = await runEngine('selection_settings.py', [
    '--db', DB_PATH, 'get', '--account-id', String(targetAccountId)
  ])
  const settingsRoot = (saved.settings ?? {}) as { account?: Record<string, unknown> }
  const accountSettings = accountSettingsOverride ?? settingsRoot.account ?? {}
  const globalThresholds = (globalSnapshot.thresholds ?? {}) as Record<string, unknown>
  if (globalThresholds.commissionRate != null && globalSnapshot.commissionRateRule !== 'minimum') {
    throw new Error('旧批次佣金率曾按上限保存；请核对新最低值并新建批次，旧检查点已保留。')
  }
  const categoryTree = JSON.parse(JSON.stringify(categories.value)) as CategoryNode[]
  const globalCategory = (globalSnapshot.categorySelection ?? {}) as Record<string, string[]>
  const globalExcludedCategory = (globalSnapshot.excludedCategorySelection ?? {}) as Record<string, string[]>
  const storedCategory = (accountSettings.categorySelection ?? {}) as Record<string, string[]>
  const storedExcludedCategory = (accountSettings.excludedCategorySelection ?? {}) as Record<string, string[]>
  const accountCategory = normalizeCategorySelection({
    level1: [...(storedCategory.level1 ?? [])],
    level2: [...(storedCategory.level2 ?? [])],
    level3: [...(storedCategory.level3 ?? [])]
  }, categoryTree)
  const globalSelectionMode = globalSnapshot.selectionMode === 'category' ? 'category' : 'general'
  const storedSelectionMode = accountSettings.selectionMode
  const accountSelectionMode = storedSelectionMode === 'general' || storedSelectionMode === 'category'
    ? storedSelectionMode : 'inherit'
  const effectiveSelectionMode = accountSelectionMode === 'inherit' ? globalSelectionMode : accountSelectionMode
  const globalCategoryMode = globalSelectionMode === 'category' && globalSnapshot.categoryMode === 'manual'
    ? 'manual' : 'auto'
  const storedCategoryMode = accountSettings.categoryMode
  const accountCategoryMode = storedCategoryMode === 'auto' || storedCategoryMode === 'manual'
    ? storedCategoryMode
    : 'inherit'
  const effectiveCategoryMode = accountCategoryMode === 'inherit' ? globalCategoryMode : accountCategoryMode
  const normalizedGlobalCategory = normalizeCategorySelection({
    level1: [...(globalCategory.level1 ?? [])],
    level2: [...(globalCategory.level2 ?? [])],
    level3: [...(globalCategory.level3 ?? [])]
  }, categoryTree)
  const normalizedGlobalExcludedCategory = normalizeExcludedCategorySelection({
    level1: [...(globalExcludedCategory.level1 ?? [])],
    level2: [...(globalExcludedCategory.level2 ?? [])],
    level3: [...(globalExcludedCategory.level3 ?? [])]
  }, categoryTree)
  const normalizedAccountExcludedCategory = normalizeExcludedCategorySelection({
    level1: [...(storedExcludedCategory.level1 ?? [])],
    level2: [...(storedExcludedCategory.level2 ?? [])],
    level3: [...(storedExcludedCategory.level3 ?? [])]
  }, categoryTree)
  const effectiveCategorySelection = accountCategoryMode === 'manual'
    ? accountCategory
    : accountCategoryMode === 'inherit' && globalCategoryMode === 'manual'
      ? normalizedGlobalCategory
      : { level1: [], level2: [], level3: [] }

  const settings = JSON.parse(JSON.stringify(globalSnapshot)) as Record<string, unknown>
  settings.filterCatalog = {
    filters: filterCatalogData.value.filters ?? {},
    features: filterCatalogData.value.features ?? []
  }
  // 类目模式可继承通用设置、使用百应可见商品自动推荐，或只筛选用户手动勾选的类目。
  settings.selectionMode = effectiveSelectionMode
  settings.categoryMode = effectiveCategoryMode
  settings.categorySelection = effectiveCategorySelection
  settings.excludedCategorySelection = accountSelectionMode === 'inherit'
    ? normalizedGlobalExcludedCategory
    : (Object.prototype.hasOwnProperty.call(accountSettings, 'excludedCategorySelection')
      ? normalizedAccountExcludedCategory
      : normalizedGlobalExcludedCategory)
  if (effectiveSelectionMode === 'category' && effectiveCategoryMode === 'manual' && !hasSelectedCategory(effectiveCategorySelection)) {
    const accountName = accounts.value.find((account) => account.id === targetAccountId)?.name ?? `账号 ${targetAccountId}`
    throw new Error(`${accountName}处于手动选类目模式，但没有已选类目。请先选择类目或切回自动推荐。`)
  }
  const dailyQuotaOverride = accountSettings.dailyQuotaOverride
  if (dailyQuotaOverride && typeof dailyQuotaOverride === 'object' && !Array.isArray(dailyQuotaOverride)) {
    const override = dailyQuotaOverride as Record<string, unknown>
    if (override.enabled === true) {
      const quota = (settings.quota ?? {}) as Record<string, unknown>
      const perAccountVideos = Number(override.perAccountVideos ?? quota.perAccountVideos ?? 50)
      if (!Number.isInteger(perAccountVideos) || perAccountVideos < 1) {
        throw new Error('账号每日配额设置无效，请到账号个性化设置中检查。')
      }
      settings.quota = {
        ...quota,
        perAccountVideos
      }
    }
  }
  const filterOverrides = accountSettings.filterOverrides
  if (filterOverrides && typeof filterOverrides === 'object' && !Array.isArray(filterOverrides)) {
    const override = filterOverrides as Record<string, unknown>
    const overrideThresholds = (override.thresholds ?? {}) as Record<string, unknown>
    if (overrideThresholds.commissionRate != null && override.commissionRateRule !== 'minimum') {
      throw new Error('该账号旧佣金率按上限保存；请在账号个性化设置中核对最低值并重新保存。')
    }
    Object.assign(settings, createSelectionFilterSettings(filterOverrides, createSelectionFilterSettings(globalSnapshot)))
  }
  validateCommissionRange(
    ((settings.thresholds ?? {}) as Record<string, number | null>).commissionRate,
    ((settings.thresholds ?? {}) as Record<string, number | null>).commissionRateMax,
    '账号运行设置'
  )
  validateCandidateSources(createSelectionFilterSettings(settings).sources, '账号运行设置')
  validateExperienceScoreThreshold(
    ((settings.thresholds ?? {}) as Record<string, number | null>).experienceScore,
    '账号运行设置'
  )
  settings.categoryTree = categoryTree

  // 每次解析账号上下文都读取主进程持久化值，避免页面挂载后在其他入口变更目录仍沿用旧缓存。
  const latestDownloadRoot = await window.api.dir.getDownloadDir()
  defaultDownloadRoot.value = latestDownloadRoot
  const defaultRoot = latestDownloadRoot.replace(/[\\/]+$/, '')
  const configuredDownloadPath = String(accountSettings.downloadPath ?? '').trim()
  const configuredProfilePath = String(accountSettings.browserProfilePath ?? '').trim()
  const profileKey = 'account-' + targetAccountId
  const profileValidation = await window.api.browser.validateProfilePath({
    profileKey,
    profilePath: configuredProfilePath || undefined
  })
  if (!profileValidation.ok || !profileValidation.path) {
    throw new Error(profileValidation.error ?? '账号浏览器缓存路径校验失败')
  }
  const rawDownloadPath = configuredDownloadPath || defaultRoot + '\\' + defaultAccountDownloadFolderName(targetAccountId)
  const downloadValidation = await window.api.dir.canonicalizePath(rawDownloadPath)
  if (!downloadValidation.ok || !downloadValidation.path) {
    throw new Error(downloadValidation.error ?? '账号下载路径解析失败')
  }
  return {
    profileKey,
    profilePath: configuredProfilePath ? profileValidation.path : undefined,
    resolvedProfilePath: profileValidation.path,
    downloadPath: downloadValidation.path,
    settings
  }
}

async function prepareAccountRunContexts(
  rows: AccountRow[],
  globalSnapshot: Record<string, unknown>,
  overrideAccountId?: number,
  accountSettingsOverride?: Record<string, unknown>
): Promise<{ contexts: Map<number, AccountRunContext>; errors: Map<number, string> }> {
  const contexts = new Map<number, AccountRunContext>()
  const errors = new Map<number, string>()
  for (const account of rows) {
    try {
      contexts.set(account.id, await prepareAccountRunContext(
        account.id,
        globalSnapshot,
        account.id === overrideAccountId ? accountSettingsOverride : undefined
      ))
    } catch (cause) {
      errors.set(account.id, String(cause instanceof Error ? cause.message : cause))
    }
  }
  const conflicts = findAccountResourcePathConflicts([...contexts].map(([id, context]) => ({
    accountId: id,
    accountName: rows.find((account) => account.id === id)?.name ?? String(id),
    browserProfilePath: context.resolvedProfilePath,
    downloadPath: context.downloadPath
  })))
  for (const [id, messages] of conflicts) {
    const previous = errors.get(id)
    errors.set(id, [previous, ...messages].filter(Boolean).join('；'))
  }
  return { contexts, errors }
}

type SelectionExecutionPhase = 'select' | 'publish' | 'resume_publication' | 'retry_cart_rows'

async function executeAccountSelection(
  targetAccountId: number,
  previewOnly: boolean,
  globalSnapshot: Record<string, unknown>,
  reviewedProductIds?: ReadonlySet<string>,
  preparedContext?: AccountRunContext,
  recovery?: SelectionRecoveryHooks,
  reviewedPreviewAccountId?: number | null,
  candidatePlan?: AccountCandidatePlan,
  poolConsumerOnly = false,
  blockedOtherProductIds: ReadonlySet<string> = new Set(),
  batchPhase: SelectionExecutionPhase = 'select'
): Promise<SelectionAccountResult> {
  const publishPreparedOnly = batchPhase === 'publish'
  const publishExistingFirst = batchPhase === 'resume_publication'
  const publishVideos = publishPreparedOnly || publishExistingFirst
  let stage = '读取账号设置'
  let recoveryStage = recovery?.state.stage ?? 'quota_check'
  let categoryWarnings: string[] = []
  let consumer11001Reason = ''
  const persistStage = async (nextStage: string, extra: Record<string, unknown> = {}): Promise<void> => {
    recoveryStage = nextStage
    const progressLabels: Record<string, string> = {
      quota_check: '校验每日配额',
      candidate_fetch: '筛选并查询百应候选',
      cart_pending: '逐个核验并加入选品车',
      quota_cart: '记录选品车配额',
      video_pending: publishPreparedOnly ? '发布本批已备视频' : '生成商品详情图视频'
    }
    const reusingCandidatePlan = Boolean(candidatePlan && ['quota_check', 'candidate_fetch'].includes(nextStage))
    const displayStage = reusingCandidatePlan
      ? '候选计划已就绪'
      : nextStage === 'quota_check' ? '账号配额预检' : progressLabels[nextStage] ?? nextStage
    reportSelectionProgress(
      targetAccountId,
      displayStage,
      reusingCandidatePlan ? {
        percent: 100,
        message: '已复用本批统一候选计划；配额复核完成，未重复采集候选。'
      } : nextStage === 'quota_check' ? {
        message: '检查账号剩余配额，配额充足后继续读取百应候选。'
      } : {}
    )
    if (recovery) await recovery.persist({ state: 'in_progress', stage: nextStage, error: '', ...extra })
  }
  try {
    const context = preparedContext ?? await prepareAccountRunContext(targetAccountId, globalSnapshot)
    if (!isSelectionAccountInScope(targetAccountId)) {
      throw new Error('所选账号已不存在，已停止选品操作。')
    }
    let fetched: SelectionCandidate[] = Array.isArray(recovery?.state.candidates)
      ? recovery.state.candidates : []
    let selectedIndexes: number[] = Array.isArray(recovery?.state.selectedIndexes)
      ? recovery.state.selectedIndexes : []
    let completed: Array<Record<string, unknown>> = Array.isArray(recovery?.state.completed)
      ? recovery.state.completed : []
    const accountRefill = Number(recovery?.state.sourcePoolState?.refillRound ?? 0) > 0 ||
      recovery?.state.sourcePoolState?.firstSelectionPassFinished === true ||
      (recovery?.state.stage === 'candidate_refilling' && completed.length > 0)
    const newlyCollectedRefillIds = new Set<string>()
    const prepareSavedVideo = !publishPreparedOnly && completed.some(hasBatchVideoToPrepare)
    const blockedCartProductIds = new Set([
      ...blockedOtherProductIds,
      ...completed.filter((item) => item.cartAttempted === true && item.cartAdded !== true)
        .map((item) => String(item.productId ?? ''))
    ])
    if (blockedCartProductIds.size) {
      const blockedIndexes = new Set(fetched.filter((item) => blockedCartProductIds.has(item.productId))
        .map((item) => item.cardIndex))
      fetched = fetched.filter((item) => !blockedCartProductIds.has(item.productId))
      selectedIndexes = selectedIndexes.filter((index) => !blockedIndexes.has(index))
    }
    const stopCurrentAccountForPause = async (checkpointStage: string): Promise<{
      status: '部分完成'; message: string; continueBatch: false
    } | null> => {
      if (!recovery || !manualPausePending()) return null
      if (consumer11001Reason) {
        const history = await runRecovery(['batch', 'logs', '--batch-id', recovery.batchId])
        const { code, label, cooldownSeconds } = consumer11001RetryPlan(
          consumer11001Reason, history.runLogs, targetAccountId
        )
        const reason = `${label}；客户端自动续选冷却约 ${cooldownSeconds} 秒。手动暂停后需点击“继续选品”；${consumer11001Reason}`
        const retained = completed.filter((item) => item.cartAdded === true ||
          item.temporarilyDeferred === true || (item.cartAttempted === true && item.skipped !== true))
        await recovery.logEvent({
          stage: '消费账号商品搜索', code,
          message: `${label}；手动暂停，冷却约 ${cooldownSeconds} 秒后仍须用户继续。`,
          detail: consumer11001Reason
        })
        await recovery.persist({
          state: 'needs_retry', stage: 'cart_pending', error: reason,
          candidates: [], selectedIndexes: [], completed: retained
        })
        accountStatuses[targetAccountId] = `手动暂停（11001 等待 ${cooldownSeconds} 秒）`
        return { status: '部分完成', message: reason, continueBatch: false }
      }
      const message = '已手动暂停；当前操作结果和账号检查点已保存，等待点击“继续选品”。'
      await recovery.persist({
        state: 'needs_retry', stage: checkpointStage, error: message,
        candidates: fetched, selectedIndexes, completed
      })
      accountStatuses[targetAccountId] = '手动暂停（待继续）'
      return { status: '部分完成', message, continueBatch: false }
    }
    const savedStage = recovery?.state.stage ?? ''
    const recoveryMode = getSelectionRecoveryMode(
      savedStage,
      (fetched.length > 0 && selectedIndexes.length > 0) ||
        Boolean(poolConsumerOnly && candidatePlan?.candidates.length),
      completed,
      Number(context.settings.candidateLimit ?? 5)
    )
    if (poolConsumerOnly && candidatePlan && !prepareSavedVideo && !recoveryMode.resumeCart && !recoveryMode.resumeAfterCart) {
      // 旧恢复路径曾误入三来源预览，把缺类目候选记为“已跳过”。这些商品尚未
      // 用消费账号按 ID 打开详情，不能让旧来源判断代替本账号的详情核验。
      const before = completed.length
      completed = completed.filter((item) => !(
        item.analysisRejected === true && item.skipped === true &&
        item.cartAttempted !== true && item.cartAdded !== true &&
        Array.isArray(item.thresholdReasons) && item.thresholdReasons.some((reason) =>
          String(reason).startsWith('类目未知：已尝试来源的详情入口或类目字段连续抽样后仍无法核实')
        )
      ))
      if (before !== completed.length) {
        await recovery?.logEvent({
          stage: '候选池恢复', code: 'INFO_POOL_SOURCE_REJECTIONS_RECHECKED',
          message: `旧来源类目判断涉及 ${before - completed.length} 个商品；保留原过程日志，改由当前账号按商品 ID 核验详情。`
        })
        await recovery?.persist({ completed })
      }
    }
    const accountLabel = accounts.value.find((account) => account.id === targetAccountId)?.name ?? `账号 ${targetAccountId}`
    reportSelectionProgress(targetAccountId, '准备账号选品任务', {
      percent: candidatePlan ? 100 : 0,
      message: candidatePlan ? '已复用统一候选、筛选和账号互斥计划；准备执行配额复核。' : '检查账号设置和本地类目计划'
    })
    let settings = recovery
      ? settingsForRecoveryCheckpoint(context.settings, recovery.state, accountLabel)
      : context.settings
    settings = {
      ...settings, _visibleSourcesOnly: true, _poolConsumerOnly: poolConsumerOnly,
      _poolSharedSettings: poolConsumerOnly ? globalSnapshot : undefined
    }
    if (!previewOnly) {
      const blockedCardIndexes = new Set<number>()
      const loggedTitleIds = new Set<string>()
      const newlyBlockedCompleted: Array<{ item: Record<string, unknown>; word: string }> = []
      completed = completed.map((item) => {
        const word = matchedSelectionTitleBannedWord(item.title, settings)
        if (!word) return item
        const productId = String(item.productId ?? '')
        if (item.titleFilterExcluded !== true) newlyBlockedCompleted.push({ item, word })
        return {
          ...item,
          titleBannedWord: word,
          titleFilterExcluded: true,
          cartAdded: item.cartAdded === true,
          skipped: true,
          status: `商品标题命中屏蔽词「${word}」；已停止本轮商品恢复处理。`
        }
      })
      for (const { item, word } of newlyBlockedCompleted) {
        const productId = String(item.productId ?? '')
        loggedTitleIds.add(productId)
        await recovery?.logEvent({
          stage: '商品标题屏蔽', code: 'WARNING_TITLE_BANNED_WORD',
          message: `${String(item.title ?? productId)}：商品标题命中屏蔽词「${word}」，已跳过。`,
          detail: word, productId, productTitle: String(item.title ?? '')
        })
      }
      const allowedCandidates: SelectionCandidate[] = []
      for (const candidate of fetched) {
        const word = matchedSelectionTitleBannedWord(candidate.title, settings)
        if (!word) {
          allowedCandidates.push(candidate)
          continue
        }
        if (Number.isInteger(candidate.cardIndex)) blockedCardIndexes.add(candidate.cardIndex)
        const productId = String(candidate.productId ?? '')
        const prior = completed.find((item) => String(item.productId ?? '') === productId)
        const blocked = {
          ...prior,
          ...candidate,
          titleBannedWord: word,
          titleFilterExcluded: true,
          cartAdded: prior?.cartAdded === true || candidate.cartAdded === true,
          skipped: true,
          status: `商品标题命中屏蔽词「${word}」；已停止本轮商品处理。`
        }
        if (prior) {
          completed = completed.map((item) => String(item.productId ?? '') === productId ? blocked : item)
        } else {
          completed.push(blocked)
        }
        if (!loggedTitleIds.has(productId)) {
          loggedTitleIds.add(productId)
          await recovery?.logEvent({
            stage: '商品标题屏蔽', code: 'WARNING_TITLE_BANNED_WORD',
            message: `${String(candidate.title ?? productId)}：商品标题命中屏蔽词「${word}」，已跳过。`,
            detail: word, productId, productTitle: String(candidate.title ?? '')
          })
        }
      }
      fetched = allowedCandidates
      selectedIndexes = selectedIndexes.filter((index) => !blockedCardIndexes.has(index))
    }
    notice.value = settings.sourceScopedFilters === true
      ? '热点、榜单和选品广场分别按各自条件筛选，共用佣金区间、排除类目和屏蔽词。'
      : settings.selectionMode === 'category' && settings.categoryMode === 'manual'
        ? '选品仍只读取百应当前可见商品，并按手动选择的类目范围筛选。'
        : '本批既有设置对三个来源使用同一套商品门槛。'
    const cachedFilterOptions = filterCatalogData.value.filters
    const collectorUsesSquare = settings.sourceScopedFilters !== true ||
      (settings.sources as Partial<SelectionFilterSettings['sources']> | undefined)?.selectionSquareEnabled !== false
    if (collectorUsesSquare && hasSelectedPlatformFilters(settings.filters) &&
      (!cachedFilterOptions || typeof cachedFilterOptions !== 'object' || Object.keys(cachedFilterOptions as Record<string, unknown>).length === 0)) {
      throw new Error('当前设置包含百应页面筛选项，但本机还没有筛选目录。请点击一次“同步百应筛选项”后再执行。')
    }
    const profile = { profileKey: context.profileKey, profilePath: context.profilePath }

    if (previewOnly) {
      stage = '百应候选预览'
      accountStatuses[targetAccountId] = '获取候选中'
      reportSelectionProgress(targetAccountId, '获取百应候选预览', { message: '使用与批次相同的三源筛选、统一评分和本机互斥规则' })
      const previewPlanMap = await prepareBatchCandidatePlans(
        [{ id: targetAccountId, name: accountLabel, status: 'active' }],
        new Map([[targetAccountId, context]])
      )
      const previewPlan = previewPlanMap.get(targetAccountId)
      if (!previewPlan) throw new Error('百应候选预览没有生成统一筛选计划。')
      const found = previewPlan.candidates
      const candidatePool = previewPlan.candidatePool ?? found
      previewCandidatePoolCount.value = candidatePool.length
      previewCandidatePool.value = candidatePool.length
        ? {
            createdByAccountId: targetAccountId,
            filterFingerprint: selectionFilterFingerprint(context.settings),
            visibilityFingerprint: selectionPoolVisibilityFingerprint(context.resolvedProfilePath ?? context.profilePath),
            dataCapturedAt: new Date().toISOString(),
            plan: {
              ...previewPlan,
              sharedCandidatePool: previewPlan.sharedCandidatePool ?? candidatePool,
              candidatePoolMeta: previewPlan.candidatePoolMeta ?? {
                createdByAccountId: targetAccountId,
                filterFingerprint: selectionFilterFingerprint(context.settings),
                visibilityFingerprint: selectionPoolVisibilityFingerprint(context.resolvedProfilePath ?? context.profilePath),
                dataCapturedAt: new Date().toISOString(),
                reuseStatus: 'created'
              }
            }
          }
        : null
      categoryRecommendations.value = previewPlan.recommendedCategories
      if (accountId.value === targetAccountId) {
        candidates.value = candidatePool.map((candidate) => ({ ...candidate, selected: true }))
        previewAccountId.value = targetAccountId
        candidateSelectionCustomized.value = false
      }
      accountStatuses[targetAccountId] = '候选已就绪'
      const warnings = [...previewPlan.warnings]
      const locallySkipped = previewPlan.registryExcluded.length + previewPlan.mutualExclusionSkipped.length
      if (locallySkipped) {
        const skippedDetails = [
          ...previewPlan.registryExcluded.map((item) => `${item.candidate.productId}：${item.reason}`),
          ...previewPlan.mutualExclusionSkipped.map((item) => `${item.productId}：${item.mutualExclusionReason || '商品 ID 已被占用'}`)
        ].slice(0, 4).join('；')
        warnings.unshift(`选品登记、配额或商品 ID 互斥过滤 ${locallySkipped} 个候选${skippedDetails ? `；示例：${skippedDetails}` : ''}。`)
      }
      const rejected = previewPlan.rejectedCandidates
      const excludedByCategoryCount = rejected.filter((candidate) =>
        candidate.thresholdReasons?.includes('命中当前设置中排除的类目')
      ).length
      const titleFilteredCount = rejected.filter((candidate) =>
        candidate.titleFilterExcluded === true || Boolean(candidate.titleBannedWord)
      ).length
      const thresholdRejectedCount = Math.max(0, rejected.length - excludedByCategoryCount - titleFilteredCount)
      const firstThresholdReason = rejected.find((candidate) =>
        !candidate.thresholdReasons?.includes('命中当前设置中排除的类目') &&
        candidate.titleFilterExcluded !== true && !candidate.titleBannedWord
      )?.thresholdReasons?.[0]
      const firstTitleFilter = rejected.find((candidate) =>
        candidate.titleFilterExcluded === true || Boolean(candidate.titleBannedWord)
      )
      const rejectionSummary = [
        titleFilteredCount
          ? `标题屏蔽排除 ${titleFilteredCount} 个候选${firstTitleFilter?.titleBannedWord ? `，示例命中词：${firstTitleFilter.titleBannedWord}` : ''}`
          : '',
        thresholdRejectedCount
          ? `另有 ${thresholdRejectedCount} 个候选因列表实测数据未达阈值被排除${firstThresholdReason ? `，示例：${firstThresholdReason}` : ''}`
          : '',
        excludedByCategoryCount ? `排除类目过滤 ${excludedByCategoryCount} 个候选` : ''
      ].filter(Boolean).map((item) => `；${item}`).join('')
      const previewSourceResults = previewPlan.prioritySourceResults
      const categorySummary = previewPlan.recommendedCategories.length
        ? `重点类目推荐依据：${previewPlan.recommendedCategories.slice(0, 8).map((row) =>
            `${categoryName(row.categoryId)}（高分商品 ${row.highScoreCount} 个，平均统一分 ${row.averageScore}）`
          ).join('；')}`
        : '无可推荐类目：当前通过筛选的候选没有可识别完整三级类目 ID。类目未知商品不会加车。'
      const emptyCandidateMessage = settings._visibleSourcesOnly === true
        ? visibleSourceNoCandidateMessage(
          previewSourceResults,
          '已读取百应当前可见商品，但当前没有可执行候选；请查看筛选条件、已选商品/类目和跳过原因。'
        )
        : '已完成全部启用来源与选品广场兜底查询，仍没有符合条件的商品。'
      const sourceSummary = previewSourceResults.map((source) => {
        const label = String(source.label || source.sourceKey || '百应来源')
        if (source.status === 'read') {
          const nodeCount = Math.max(0, Number(source.productNodeCount ?? source.candidateNodeCount) || 0)
          const productIds = Array.isArray(source.firstProductIds)
            ? source.firstProductIds.slice(0, 3).map((id) => String(id)).join('、') : ''
          return `${label}${source.sourceOutcome || '① 滚动区出现商品'}：采集 ${Math.max(0, Number(source.productCount) || 0)} 个商品 ID，过筛 ${Math.max(0, Number(source.passedCandidateCount) || 0)} 个，加权命中 ${Math.max(0, Number(source.weightedHitCount) || 0)} 个，品类过滤 ${Math.max(0, Number(source.categoryFilteredCount) || 0)} 个，互斥跳过 ${Math.max(0, Number(source.mutualExclusionSkippedCount) || 0)} 个；滚动区节点 ${nodeCount} 个；前 3 个 ID：${productIds || '无'}`
        }
        if (source.status === 'empty') {
          return `${label}${source.sourceOutcome || source.pageListDiagnosis || '页面列表为空'}`
        }
        const detail = String(source.detail || '未返回 DOM 诊断详情').replace(/\s+/g, ' ').slice(0, 420)
        return `${label}未解析出商品 ID；${detail}`
      }).join('；')
      const previewMessage = found.length
        ? '已获取 ' + found.length + ' 个候选' + rejectionSummary + (warnings.length ? '；提示：' + warnings[0] : '')
        : emptyCandidateMessage + rejectionSummary + (warnings.length ? '；' + warnings[0] : '')
      const completePreviewMessage = categorySummary && !previewMessage.includes(categorySummary)
        ? `${previewMessage}；${categorySummary}`
        : previewMessage
      return {
        status: '完成',
        message: sourceSummary ? `${completePreviewMessage}；来源检查：${sourceSummary}` : completePreviewMessage
      }
    }

    const canFillFromSavedPool = savedStage === 'candidate_refilling' && Boolean(candidatePlan?.candidates.length)
    const resumeAfterCart = publishVideos || prepareSavedVideo || (recoveryMode.resumeAfterCart && !canFillFromSavedPool)
    const resumeCart = !publishVideos && !prepareSavedVideo && recoveryMode.resumeCart

    if (!resumeAfterCart) {
      let eligible: SelectionCandidate[]
      let selectedIndexesToExecute = selectedIndexes
      let maxSelectedProducts: number | undefined
      const requestedLimit = Number(settings.candidateLimit ?? 5)
      const candidateLimit = Number.isFinite(requestedLimit) ? Math.max(1, Math.min(10, requestedLimit)) : 5
      const hasExplicitPreviewSelection =
        reviewedPreviewAccountId === targetAccountId && reviewedProductIds !== undefined
      const candidateReadFingerprint = (candidatesRead: unknown, rejectedRead: unknown): string => {
        const rows = [
          ...(Array.isArray(candidatesRead) ? candidatesRead : []),
          ...(Array.isArray(rejectedRead) ? rejectedRead : [])
        ]
        return [...new Set(rows.map((row) =>
          row && typeof row === 'object' ? String((row as { productId?: unknown }).productId ?? '').trim() : ''
        ).filter(Boolean))].sort().join('|')
      }
      let lastReadFingerprint = candidateReadFingerprint(fetched, completed)
      let sourcePoolState: NonNullable<SelectionRecoveryAccount['sourcePoolState']> =
        recovery?.state.sourcePoolState ?? { sources: {}, samePoolCount: 0 }
      const cooldownRemaining = (): number => sourcePoolState.nextRetryAt
        ? Math.max(0, new Date(sourcePoolState.nextRetryAt).getTime() - Date.now()) : 0
      const resetExpiredPool = async (): Promise<void> => {
        if (!sourcePoolState.nextRetryAt || cooldownRemaining() > 0) return
        sourcePoolState = { ...sourcePoolState, sources: {}, samePoolCount: 0, nextRetryAt: undefined,
          detailAttemptedIds: [], tabOffsets: {} }
        await recovery?.persist({ sourcePoolState })
      }
      const checkpointSourcePool = async (
        results: PrioritySourceReadResult[], unchanged: boolean,
        enrichment?: { detailUnresolvedProductIds?: string[]; deferredCount?: number }
      ): Promise<void> => {
        const sources = Object.fromEntries(results
          .filter((item) => item.status === 'read' || item.status === 'empty')
          .map((item) => [item.sourceKey, {
            fingerprint: String(item.productIdFingerprint || ''),
            productCount: Math.max(0, Number(item.productCount) || 0),
            readAt: String(item.readAt || new Date().toISOString()),
            pagePath: String(item.pagePath || ''),
            scrollPosition: Number(typeof item.scrollPosition === 'object'
              ? item.scrollPosition?.top : item.scrollPosition) || 0
          }]))
        const prior = sourcePoolState.sources ?? {}
        const sameSources = Object.keys(sources).length > 0 &&
          Object.keys(sources).every((key) => sources[key].fingerprint &&
            sources[key].fingerprint === prior[key]?.fingerprint)
        const tabOffsets = { ...(sourcePoolState.tabOffsets ?? {}) }
        for (const item of results) {
          if (Number.isInteger(item.categoryTabNextOffset)) tabOffsets[item.sourceKey] = Number(item.categoryTabNextOffset)
        }
        const detailAttemptedIds = [...new Set([
          ...(sourcePoolState.detailAttemptedIds ?? []),
          ...(Array.isArray(enrichment?.detailUnresolvedProductIds) ? enrichment.detailUnresolvedProductIds : [])
        ].map(String).filter((id) => /^\d+$/.test(id)))].slice(-200)
        const hasPendingWork = Number(enrichment?.deferredCount ?? 0) > 0 || results.some((item) =>
          item.status === 'skipped' || Number(item.categoryTabNextOffset ?? 0) < Number(item.categoryTabTotal ?? 0)
        )
        const samePoolCount = unchanged && sameSources && !hasPendingWork ? sourcePoolState.samePoolCount + 1 : 0
        const nextRetryAt = samePoolCount > 0
          ? new Date(Date.now() + Math.min(30, 5 * 2 ** (samePoolCount - 1)) * 60_000).toISOString()
          : undefined
        sourcePoolState = { ...sourcePoolState, sources, samePoolCount, nextRetryAt, detailAttemptedIds, tabOffsets }
        await recovery?.persist({ sourcePoolState })
      }
      const refillCandidatePool = async (force = false): Promise<void> => {
        if (poolConsumerOnly) return
        if (hasExplicitPreviewSelection || (candidatePlan && !force) || (!force && fetched.length >= candidateLimit)) return
        if (cooldownRemaining() > 0) return
        await resetExpiredPool()
        const refillGoal = force ? fetched.length + candidateLimit : candidateLimit
        const retryDelays = [1_000, 2_500, 6_000]
        for (let attempt = 0; attempt < retryDelays.length && fetched.length < refillGoal; attempt += 1) {
          const delayMs = retryDelays[attempt]
          accountStatuses[targetAccountId] = `candidate_refilling（${fetched.length}/${candidateLimit}）`
          reportSelectionProgress(targetAccountId, 'candidate_refilling', {
            itemIndex: fetched.length,
            itemTotal: candidateLimit,
            message: `账号 ${targetAccountId}：已找到 ${fetched.length}/${candidateLimit}，第 ${attempt + 1} 次补充候选；${delayMs}ms 后继续读取已启用来源`
          })
          await recovery?.persist({ state: 'in_progress', stage: 'candidate_refilling', error: '', candidates: fetched })
          await recovery?.logEvent({
            stage: '候选补充', code: 'INFO_CANDIDATE_REFILLING',
            message: `候选不足 ${fetched.length}/${candidateLimit}，第 ${attempt + 1} 次补充；等待 ${delayMs}ms。`,
            detail: `沿用当前账号页面和筛选指纹；不放宽条件，不推进下一个账号。`
          })
          await new Promise((resolve) => setTimeout(resolve, delayMs))
          const refill = await window.api.browser.runBaiyingSelection(toPlainSelectionPayload({
            ...profile,
            settings: {
              ...settings, _candidatePoolLimit: Math.min(200, candidateLimit + (attempt + 1) * 40),
              _categoryDetailSkipIds: sourcePoolState.detailAttemptedIds ?? [],
              _sourceCategoryTabOffsets: sourcePoolState.tabOffsets ?? {}
            },
            accountId: targetAccountId,
            downloadPath: context.downloadPath,
            previewOnly: true,
            closeAfterAutomation: !recovery
          }))
          if (refill.ok !== true) continue
          const queriedRows = Array.isArray(refill.candidates) ? refill.candidates as SelectionCandidate[] : []
          const registryRefill = await filterByLocalRegistry(
            registryAccountKey(targetAccountId), queriedRows, candidateLimit,
            settings.selectionMode === 'category' ? 'category' : 'general'
          )
          const newRows = registryRefill.candidates
          const readFingerprint = candidateReadFingerprint(refill.candidates, refill.rejectedCandidates)
          const refillSources = Array.isArray(refill.prioritySourceResults)
            ? refill.prioritySourceResults as PrioritySourceReadResult[] : []
          const refillEnrichment = refill.categoryEnrichment && typeof refill.categoryEnrichment === 'object'
            ? refill.categoryEnrichment as AccountCandidatePlan['categoryEnrichment'] : undefined
          const previousCount = fetched.length
          const byProduct = new Map(fetched.map((row) => [row.productId, row]))
          for (const row of newRows) {
            if (byProduct.has(row.productId)) continue
            byProduct.set(row.productId, row)
            newlyCollectedRefillIds.add(row.productId)
          }
          fetched = [...byProduct.values()].map((row, index) => ({ ...row, cardIndex: index }))
          const hasPendingWork = Number(refillEnrichment?.deferredCount ?? 0) > 0 || refillSources.some((item) =>
            item.status === 'skipped' || Number(item.categoryTabNextOffset ?? 0) < Number(item.categoryTabTotal ?? 0)
          )
          const sameSourceFingerprints = refillSources.some((item) => Boolean(item.productIdFingerprint)) &&
            refillSources.filter((item) => item.status === 'read' || item.status === 'empty').every((item) =>
              Boolean(item.productIdFingerprint) &&
              item.productIdFingerprint === sourcePoolState.sources?.[item.sourceKey]?.fingerprint
            )
          const unchanged = fetched.length === previousCount && !hasPendingWork &&
            (Boolean(readFingerprint) && readFingerprint === lastReadFingerprint || sameSourceFingerprints)
          await checkpointSourcePool(refillSources, unchanged, refillEnrichment)
          await recovery?.logEvent({
            stage: '候选补充', code: 'INFO_CANDIDATE_REFILL_RESULT',
            message: `第 ${attempt + 1} 次补充后候选 ${fetched.length}/${candidateLimit}。`,
            detail: `本次新读取 ${queriedRows.length} 条，选品登记过滤 ${registryRefill.excluded.length} 条，按商品 ID 去重后 ${fetched.length} 条。`
          })
          if (unchanged) {
            await recovery?.logEvent({
              stage: '候选补充', code: 'WARNING_CANDIDATE_POOL_UNCHANGED',
              message: '再次读取仍是同一批商品 ID，已停止本轮无效补读。',
              detail: `当前可执行候选 ${fetched.length}/${candidateLimit}；保留缺额和检查点，不放宽条件。下次重查 ${sourcePoolState.nextRetryAt || '待手动恢复'}。`
            })
            break
          }
          if (readFingerprint) lastReadFingerprint = readFingerprint
        }
        if (fetched.length < candidateLimit) {
          await recovery?.persist({ state: 'in_progress', stage: 'candidate_refilling', error: `候选补充后仍只有 ${fetched.length}/${candidateLimit}，未放宽筛选条件。`, candidates: fetched })
        }
      }
      if (resumeCart || fetched.length > 0) await refillCandidatePool()
      if (resumeCart) {
        const allSelectedCandidates = fetched.filter((candidate) => selectedIndexes.includes(candidate.cardIndex))
        if (allSelectedCandidates.length !== new Set(selectedIndexes).size || allSelectedCandidates.length !== selectedIndexes.length) {
          throw new Error('恢复任务中的候选快照不完整，已保留任务，请重新核对后再恢复。')
        }
        if (poolConsumerOnly && candidatePlan?.candidates.length) {
          const knownIds = new Set(fetched.map((item) => item.productId))
          const completedIds = new Set(completed.map((item) => String(item.productId ?? '')))
          let nextIndex = Math.max(-1, ...fetched.map((item) => item.cardIndex)) + 1
          for (const candidate of candidatePlan.candidates) {
            if (knownIds.has(candidate.productId) || completedIds.has(candidate.productId) ||
                blockedCartProductIds.has(candidate.productId)) continue
            const appended = { ...candidate, cardIndex: nextIndex++ }
            fetched.push(appended)
            selectedIndexes.push(appended.cardIndex)
            knownIds.add(appended.productId)
          }
        }
        const resolvedProductIds = new Set(completed
          .filter((item) => item.cartAdded === true || item.cartAttempted === true ||
            (item.skipped === true && item.temporarilyDeferred !== true))
          .map((item) => String(item.productId ?? '')))
        const remainingCandidates = fetched.filter((candidate) =>
          selectedIndexes.includes(candidate.cardIndex) && !resolvedProductIds.has(candidate.productId)
        )
        const productLocks = await loadProductPublishLocks(
          targetAccountId,
          remainingCandidates.map((candidate) => candidate.productId)
        )
        const duplicateSkips = duplicateProductSkipItems(remainingCandidates, productLocks)
        await logDuplicateProductSkips(targetAccountId, duplicateSkips, recovery)
        completed = [...completed.filter((item) =>
          !duplicateSkips.some((skipped) => String(item.productId ?? '') === String(skipped.productId ?? ''))
        ), ...duplicateSkips]
        const remainingBatchTarget = remainingBatchPublishSlots(completed, candidateLimit)
        maxSelectedProducts = remainingBatchTarget
        eligible = remainingBatchTarget > 0 ? remainingCandidates.filter((candidate) =>
          !productLocks.has(candidate.productId)
        ) : []
        selectedIndexesToExecute = eligible.map((candidate) => candidate.cardIndex)
        if (!eligible.length && !completed.length) {
          throw new Error('恢复任务中的候选快照不完整，已保留任务，请重新预览后再启动新批次。')
        }
      } else {

        if (cooldownRemaining() > 0 && fetched.length < candidateLimit) {
          const reason = `来源连续返回同一商品池；保留 ${fetched.length}/${candidateLimit} 缺额，${sourcePoolState.nextRetryAt} 后再查。`
          await recovery?.persist({ state: 'needs_retry', stage: 'candidate_refilling', error: reason, candidates: fetched })
          return { status: '部分完成', message: reason, continueBatch: poolConsumerOnly }
        }
        await resetExpiredPool()

        await persistStage('candidate_fetch')
        stage = '百应筛选并获取候选'
        accountStatuses[targetAccountId] = '获取候选中'
        const candidateQuerySettings = hasExplicitPreviewSelection
          ? settings
          : {
              ...settings, _candidatePoolLimit: 200,
              _categoryDetailSkipIds: sourcePoolState.detailAttemptedIds ?? [],
              _sourceCategoryTabOffsets: sourcePoolState.tabOffsets ?? {}
            }
        const preview = candidatePlan
          ? {
              ok: true,
              candidates: candidatePlan.candidates,
              rejectedCandidates: candidatePlan.rejectedCandidates,
              warnings: candidatePlan.warnings,
              prioritySourceResults: candidatePlan.prioritySourceResults,
              recommendedCategories: candidatePlan.recommendedCategories,
              categoryEnrichment: candidatePlan.categoryEnrichment
            }
          : await window.api.browser.runBaiyingSelection(toPlainSelectionPayload({
              ...profile, settings: candidateQuerySettings, accountId: targetAccountId,
              downloadPath: context.downloadPath, previewOnly: true, closeAfterAutomation: !recovery
            }))
        if (preview.ok !== true) throw new Error(String(preview.error ?? '百应候选获取失败'))
        const previousReadFingerprint = lastReadFingerprint
        lastReadFingerprint = candidateReadFingerprint(preview.candidates, preview.rejectedCandidates)
        fetched = Array.isArray(preview.candidates)
          ? (preview.candidates as SelectionCandidate[]).filter((item) => !blockedCartProductIds.has(item.productId)) : []
        const stableAccountKey = registryAccountKey(targetAccountId)
        const targetCount = Number(settings.candidateLimit ?? 5)
        const registryFiltered = candidatePlan
          ? { candidates: fetched, excluded: [] as Array<{ candidate: SelectionCandidate; reason: string }>, recommendations: candidatePlan.recommendedCategories }
          : await filterByLocalRegistry(
              stableAccountKey,
              scoreUnifiedCandidatePools(new Map([[targetAccountId, fetched]])).get(targetAccountId) ?? fetched,
              Number.isFinite(targetCount) ? Math.max(1, targetCount) : 5,
              settings.selectionMode === 'category' ? 'category' : 'general'
            )
        fetched = registryFiltered.candidates
        categoryRecommendations.value = registryFiltered.recommendations
        const allRegistryExcluded = [
          ...registryFiltered.excluded,
          ...(candidatePlan?.registryExcluded ?? [])
        ]
        for (const { candidate, reason } of allRegistryExcluded) {
          completed.push({
            ...candidate,
            cartAdded: false,
            skipped: true,
            registryExcluded: true,
            status: reason
          })
        }
        const dedupeEvents: SelectionRunLogInput[] = allRegistryExcluded.map(({ candidate, reason }) => ({
            stage: '选品登记', code: 'INFO_REGISTRY_CANDIDATE_EXCLUDED',
            message: `${String(candidate.title ?? candidate.productId)}：${reason}`,
            detail: reason, productId: String(candidate.productId ?? ''), productTitle: String(candidate.title ?? '')
        }))
        for (const candidate of candidatePlan?.mutualExclusionSkipped ?? []) {
          const reason = String(candidate.mutualExclusionReason || '商品已由统一分更高的账号占用')
          completed.push({ ...candidate, cartAdded: false, skipped: true, mutualExclusionSkipped: true, status: reason })
          dedupeEvents.push({
            stage: '跨账号商品互斥', code: 'INFO_CROSS_ACCOUNT_PRODUCT_SKIPPED',
            message: `${String(candidate.title ?? candidate.productId)}：${reason}`,
            detail: reason, productId: String(candidate.productId ?? ''), productTitle: String(candidate.title ?? '')
          })
        }
        await recovery?.logEvents(dedupeEvents)
        if (fetched.length && fetched[0]) {
          const topCategory = candidateLeafCategoryId(fetched[0])
          notice.value = topCategory
            ? `本机去重后保留 ${fetched.length} 个候选；系统已按高分商品数量、平均分和跨账号类目错开偏好排序，重点末级类目 ID：${topCategory}。`
            : `本机去重后保留 ${fetched.length} 个候选；类目由系统自动推荐。`
        }
        const prioritySourceResults = Array.isArray(preview.prioritySourceResults)
          ? preview.prioritySourceResults as PrioritySourceReadResult[] : []
        await checkpointSourcePool(
          prioritySourceResults,
          Boolean(previousReadFingerprint && lastReadFingerprint === previousReadFingerprint && fetched.length < candidateLimit),
          preview.categoryEnrichment && typeof preview.categoryEnrichment === 'object'
            ? preview.categoryEnrichment as AccountCandidatePlan['categoryEnrichment'] : undefined
        )
        const prioritySourceMatchStatus = String(preview.prioritySourceMatchStatus || 'complete')
        const listRejected = Array.isArray(preview.rejectedCandidates)
          ? preview.rejectedCandidates as SelectionCandidate[] : []
        const registryWarnings = Array.isArray(preview.warnings)
          ? preview.warnings.map(String).filter((warning) =>
            warning.startsWith('共享选品登记服务暂时不可达') || warning.startsWith('服务器同步发现'))
          : []
        for (const warning of registryWarnings) {
          await recovery?.logEvent({
            stage: '选品登记同步',
            code: warning.startsWith('服务器同步发现') ? 'WARNING_REGISTRY_OFFLINE_CONFLICT' : 'WARNING_REGISTRY_OFFLINE_MODE',
            message: warning,
            detail: '本机商品 ID 登记继续生效；离线期间无法保证其他客户端实时占用互斥，联网后会同步并排除冲突商品。'
          })
        }
        categoryWarnings = Array.isArray(preview.warnings)
          ? preview.warnings.map(String).filter((warning) =>
            warning.startsWith('跳过失败类目：') ||
            (!prioritySourceResults.length && warning.startsWith('跳过来源读取：')))
          : []
        for (const warning of categoryWarnings) {
          await recovery?.logFailure({
            stage: '百应类目查询',
            code: 'CATEGORY_QUERY_SKIPPED',
            message: conciseFailureMessage(warning), detail: warning
          })
        }
        for (const sourceResult of prioritySourceResults) {
          const productCount = Math.max(0, Number(sourceResult.productCount) || 0)
          const matchedCount = Math.max(0, Number(sourceResult.matchedCandidateCount) || 0)
          const passedCount = Math.max(0, Number(sourceResult.passedCandidateCount) || 0)
          const weightedCount = Math.max(0, Number(sourceResult.weightedHitCount) || 0)
          const categoryFilteredCount = Math.max(0, Number(sourceResult.categoryFilteredCount) || 0)
          const mutexSkippedCount = Math.max(0, Number(sourceResult.mutualExclusionSkippedCount) || 0)
          const hasMatchCount = sourceResult.matchedCandidateCount !== undefined &&
            sourceResult.matchedCandidateCount !== null && Number.isFinite(Number(sourceResult.matchedCandidateCount))
          const label = String(sourceResult.label || sourceResult.sourceKey || '优先来源')
          let code = 'PRIORITY_SOURCE_READ_SKIPPED'
          let message = settings._visibleSourcesOnly === true
            ? `${label}读取未成功，已跳过该来源；不会回退选品广场。`
            : `${label}读取未成功，已跳过该来源并继续选品广场兜底。`
          if (sourceResult.status === 'read' && prioritySourceMatchStatus === 'unavailable') {
            code = 'INFO_PRIORITY_SOURCE_READ'
            message = `${label}已读取到 ${productCount} 个商品 ID；类目查询未完成，是否匹配无法确认。`
          } else if (sourceResult.status === 'read' && prioritySourceMatchStatus === 'partial') {
            code = 'INFO_PRIORITY_SOURCE_READ'
            message = `${label}读取到 ${productCount} 个商品 ID；部分类目查询返回候选匹配 ${matchedCount} 个，完整匹配数无法确认。`
          } else if (sourceResult.status === 'read' && !hasMatchCount) {
            code = 'INFO_PRIORITY_SOURCE_READ'
            message = `${label}已读取到 ${productCount} 个商品 ID；本次类目查询未完成，匹配情况无法确认。`
          } else if (sourceResult.status === 'read' && matchedCount > 0) {
            code = 'SUCCESS_PRIORITY_SOURCE_READ'
            message = settings._visibleSourcesOnly === true
              ? `${label}识别到 ${Number(sourceResult.candidateNodeCount) || 0} 个候选节点 / ${productCount} 个商品 ID，解析出 ${matchedCount} 个候选。`
              : `${label}读取到 ${productCount} 个商品 ID，本次候选匹配 ${matchedCount} 个，已参与优先排序。`
          } else if (sourceResult.status === 'read') {
            code = 'INFO_PRIORITY_SOURCE_NO_MATCH'
            message = settings._visibleSourcesOnly === true
              ? `${label}读取到 ${productCount} 个商品 ID，但没有可用候选；已跳过该来源，不回退选品广场。`
              : `${label}读取到 ${productCount} 个商品 ID，但当前类目候选没有匹配；已跳过来源匹配条件，继续按选品广场筛选。`
          } else if (sourceResult.status === 'empty') {
            code = 'INFO_PRIORITY_SOURCE_EMPTY'
            message = settings._visibleSourcesOnly === true
              ? `${label}${sourceResult.pageListDiagnosis || '页面列表为空'}；已跳过该来源，继续检查其他启用来源。`
              : `${label}当前没有商品，已跳过该来源条件并继续查询选品广场。`
          }
          await recovery?.logEvent({
            stage: '优先来源读取', code, message,
            detail: [
              `采集 ${productCount} 个`,
              `统一筛选后分配 ${passedCount} 个`,
              `热点/榜单加权命中 ${weightedCount} 个`,
              `品类过滤 ${categoryFilteredCount} 个`,
              `跨账号互斥跳过 ${mutexSkippedCount} 个`,
              String(sourceResult.detail ?? '')
            ].filter(Boolean).join('；')
          })
        }
        const poolMeta = candidatePlan?.candidatePoolMeta
        if (poolMeta) {
          const poolMessage = poolMeta.reuseStatus === 'reused'
            ? `复用账号 ${poolMeta.createdByAccountId} 创建的候选池；筛选条件指纹 ${poolMeta.filterFingerprint.slice(0, 12)}；数据时间 ${poolMeta.dataCapturedAt}。`
            : `账号 ${poolMeta.createdByAccountId} 创建候选池；筛选条件指纹 ${poolMeta.filterFingerprint.slice(0, 12)}；数据时间 ${poolMeta.dataCapturedAt}。`
          await recovery?.logEvent({
            stage: '候选池复用',
            code: poolMeta.reuseStatus === 'reused' ? 'INFO_CANDIDATE_POOL_REUSED' : 'INFO_CANDIDATE_POOL_CREATED',
            message: poolMessage,
            detail: [
              `来源可见范围指纹 ${poolMeta.visibilityFingerprint ? poolMeta.visibilityFingerprint.slice(-24) : '未确认'}`,
              poolMeta.reuseReason || ''
            ].filter(Boolean).join('；')
          })
        }
        for (const candidate of listRejected) {
          const productId = String(candidate.productId ?? '')
          if (!productId || completed.some((item) => String(item.productId ?? '') === productId)) continue
          const thresholdReasons = Array.isArray(candidate.thresholdReasons)
            ? candidate.thresholdReasons.map(String) : []
          const titleBannedWord = String(candidate.titleBannedWord ?? '').trim()
          if (titleBannedWord) {
            const reason = `商品标题命中屏蔽词「${titleBannedWord}」`
            completed.push({
              ...candidate,
              titleFilterExcluded: true,
              analysisStatus: '商品标题命中屏蔽词',
              thresholdReasons,
              cartAdded: false,
              skipped: true,
              status: reason
            })
            await recovery?.logEvent({
              stage: '商品标题屏蔽', code: 'WARNING_TITLE_BANNED_WORD',
              message: `${String(candidate.title ?? productId)}：${reason}，已排除且未加车。`,
              detail: reason, productId, productTitle: String(candidate.title ?? '')
            })
            continue
          }
          const reason = thresholdReasons.join('；') || '候选列表实测数据未达到已设置阈值'
          completed.push({
            ...candidate,
            analysisRejected: true,
            analysisStatus: '列表实测数据未通过筛选',
            thresholdReasons,
            cartAdded: false,
            skipped: true,
            status: '选品广场实测数据未通过筛选：' + reason
          })
          await recovery?.logEvent({
            stage: '商品数据分析', code: 'WARNING_PRODUCT_ANALYSIS_FILTERED',
            message: conciseFailureMessage('商品数据未达到当前筛选条件，已跳过：' + reason),
            detail: reason, productId, productTitle: String(candidate.title ?? '')
          })
        }
        const chosenProducts = selectCandidateIdsForAccount(
          targetAccountId,
          reviewedPreviewAccountId === undefined ? previewAccountId.value : reviewedPreviewAccountId,
          reviewedProductIds,
          fetched
        )
        const productLocks = await loadProductPublishLocks(
          targetAccountId,
          fetched.filter((candidate) => chosenProducts.has(candidate.productId)).map((candidate) => candidate.productId)
        )
        const lockedCandidates = fetched.filter((candidate) =>
          chosenProducts.has(candidate.productId) && productLocks.has(candidate.productId)
        )
        const duplicateSkips = duplicateProductSkipItems(lockedCandidates, productLocks)
        await logDuplicateProductSkips(targetAccountId, duplicateSkips, recovery)
        completed = [...completed.filter((item) =>
          !duplicateSkips.some((skipped) => String(item.productId ?? '') === skipped.productId)
        ), ...duplicateSkips]
        maxSelectedProducts = remainingBatchPublishSlots(completed, candidateLimit)
        eligible = maxSelectedProducts > 0 ? fetched.filter((candidate) =>
          chosenProducts.has(candidate.productId) && !productLocks.has(candidate.productId)
        ) : []
        if (eligible.length < maxSelectedProducts && !hasExplicitPreviewSelection && !poolConsumerOnly) {
          await refillCandidatePool(true)
          const eligibleProductIds = new Set([...chosenProducts, ...fetched.map((candidate) => candidate.productId)])
          eligible = fetched.filter((candidate) =>
            eligibleProductIds.has(candidate.productId) && !productLocks.has(candidate.productId)
          )
        }
        if (!eligible.length && !completed.some((item) => item.cartAdded === true)) {
          const titleFilterSkipped = completed.filter((item) => item.titleFilterExcluded === true)
          const analysisSkipped = completed.filter((item) => item.analysisRejected === true)
          const globallySkipped = completed.filter((item) =>
            item.mutualExclusionSkipped === true || item.registryExcluded === true
          )
          const categoryUnknownCount = analysisSkipped.filter((item) =>
            Array.isArray(item.thresholdReasons) && item.thresholdReasons.some((reason) => String(reason).startsWith('类目未知'))
          ).length
          const confirmedCartCount = completed.filter((item) => item.cartAdded === true).length
          const reason = [
            `当前可执行候选 0/${candidateLimit}，确认加车 ${confirmedCartCount}/${candidateLimit}；当前账号保留缺额，关闭浏览器后继续下一账号。`,
            categoryUnknownCount ? `类目无法核实 ${categoryUnknownCount} 个` : '',
            analysisSkipped.length > categoryUnknownCount ? `其他数据筛选排除 ${analysisSkipped.length - categoryUnknownCount} 个` : '',
            titleFilterSkipped.length ? `标题屏蔽 ${titleFilterSkipped.length} 个` : '',
            globallySkipped.length ? `登记或互斥跳过 ${globallySkipped.length} 个` : '',
            duplicateSkips.length ? `重复发布锁跳过 ${duplicateSkips.length} 个` : '',
            categoryWarnings.length ? `来源读取问题 ${categoryWarnings.length} 项` : ''
          ].filter(Boolean).join('；')
          accountStatuses[targetAccountId] = `needs_retry（候选 0/${candidateLimit}，加车 ${confirmedCartCount}/${candidateLimit}）`
          await recovery?.logEvent({
            stage: '候选补充', code: 'WARNING_CANDIDATE_TARGET_UNMET',
            message: `当前账号没有可执行候选，确认加车 ${confirmedCartCount}/${candidateLimit}，已保留缺额。`,
            detail: reason
          })
          await recovery?.persist({
            state: 'needs_retry', stage: 'candidate_refilling', error: reason,
            candidates: fetched, selectedIndexes: [], completed
          })
          return { status: '部分完成', message: reason, continueBatch: poolConsumerOnly }
        }
        selectedIndexes = eligible.map((candidate) => candidate.cardIndex)
        selectedIndexesToExecute = selectedIndexes
        reportSelectionProgress(targetAccountId, '准备逐个处理选中商品', {
          itemIndex: 0,
          itemTotal: selectedIndexesToExecute.length,
          message: hasExplicitPreviewSelection
            ? `人工勾选候选 ${selectedIndexesToExecute.length} 个；本轮最多加入 ${maxSelectedProducts} 个`
            : `主候选 ${selectedIndexesToExecute.length} 个；登记冲突时自动从筛选池补位，最多加入 ${maxSelectedProducts} 个`
        })
        await persistStage('cart_pending', {
          candidates: fetched,
          selectedIndexes,
          completed: completed.length ? completed : null
        })
      }

      await persistStage('cart_pending', { candidates: fetched, selectedIndexes, completed: completed.length ? completed : null })
      const pausedBeforeCart = await stopCurrentAccountForPause('cart_pending')
      if (pausedBeforeCart) return pausedBeforeCart
      if (selectedIndexesToExecute.length) {
        await recovery?.logEvent({
          stage: '候选池准备', code: 'INFO_CANDIDATE_POOL_READY',
          message: hasExplicitPreviewSelection
            ? `已找到 ${selectedIndexesToExecute.length} 个用户勾选候选（含所选备用项）；登记冲突会跳过并尝试其他勾选项，最多加入 ${maxSelectedProducts} 个。`
            : `已找到 ${selectedIndexesToExecute.length} 个主候选；遇到登记冲突会按本批随机排序从候选快照补位，单轮最多检查 ${BATCH_FALLBACK_CANDIDATE_LIMIT} 个候选、加入 ${maxSelectedProducts} 个。`,
          detail: hasExplicitPreviewSelection
            ? '本次优先使用人工勾选的候选；选品登记拒绝时仍会尝试其他已选候选。'
            : '先按选品登记、商品锁和配额过滤，再按批次 ID 对合格商品加权随机排序；候选池按全账号商品 ID 互斥分配。正式原子预留遇到并发冲突时会继续检查备用候选；筛选质量、账号归属和最终事务保护不变。'
        })
        stage = '加入选品车并取回商品 ID'
        accountStatuses[targetAccountId] = '加入选品车中'
        reportSelectionProgress(targetAccountId, '加入选品车并取回商品 ID', {
          itemIndex: 0,
          itemTotal: selectedIndexesToExecute.length,
          message: `逐个处理 ${selectedIndexesToExecute.length} 个已选商品`
        })
        const attemptedButUnconfirmedIds = new Set(completed
          .filter((item) => item.cartAttempted === true && item.cartAdded !== true && item.skipped !== true)
          .map((item) => String(item.productId ?? '')))
        const executionCandidates = fetched.map((candidate) => attemptedButUnconfirmedIds.has(candidate.productId)
          ? { ...candidate, cartAttempted: true }
          : candidate)
        const result = await window.api.browser.runBaiyingSelection(toPlainSelectionPayload({
          ...profile, settings, accountId: targetAccountId,
          accountKey: registryAccountKey(targetAccountId),
          downloadPath: context.downloadPath,
          selectedIndexes: selectedIndexesToExecute,
          candidateSnapshot: executionCandidates,
          allowCandidateFallback: !hasExplicitPreviewSelection && !resumeCart,
          refreshCandidatesById: resumeCart,
          analyzeBeforeCart: !resumeAfterCart,
          maxSelectedProducts,
          previewOnly: false,
          closeAfterAutomation: !recovery
        }))
        if (result.ok !== true) throw new Error(String(result.error ?? '百应选品执行失败'))
        const poolConsumerTimedOut = poolConsumerOnly && result.poolConsumerTimedOut === true
        consumer11001Reason = poolConsumerOnly ? String(result.poolConsumerRateLimit ?? '') : ''

        const registryRejected = Array.isArray(result.registryRejected)
          ? result.registryRejected as Array<{ productId: string; reason: string }> : []
        for (const rejected of registryRejected) {
          await recovery?.logEvent({
            stage: '选品登记', code: 'WARNING_REGISTRY_CONFLICT',
            message: `商品 ${rejected.productId} 未获预留，已跳过：${rejected.reason}`,
            detail: rejected.reason, productId: rejected.productId
          })
        }
        const registryReplacementCount = Math.max(0, Number(result.registryReplacementCount) || 0)
        const registryReplacementIds = new Set(Array.isArray(result.registryReplacementProductIds)
          ? result.registryReplacementProductIds.map(String).filter((id) => /^\d+$/.test(id)) : [])
        if (registryReplacementCount) {
          await recovery?.logEvent({
            stage: '选品登记', code: 'INFO_REGISTRY_CANDIDATE_REPLACED',
            message: `本轮预留了 ${registryReplacementCount} 个备用候选。`,
            detail: '备用候选仍经过同一筛选和加车核验，具体结果以逐商品回执为准。'
          })
        }
        const settlementWarnings = Array.isArray(result.registrySettlementWarnings)
          ? result.registrySettlementWarnings.map(String) : []
        for (const warning of settlementWarnings) {
          await recovery?.logFailure({
            stage: '选品登记', code: 'REGISTRY_SETTLEMENT_PENDING',
            message: '百应结果已返回，但选品登记结算尚未确认；相关商品保持锁定待核查。',
            detail: warning
          })
        }
        const registryReleaseEvents = Array.isArray(result.registryReleaseEvents)
          ? result.registryReleaseEvents as Array<{
            productId: string
            outcome: string
            state: string
            reason: string
            diagnosticPath: string
            settled: boolean
          }> : []
        for (const release of registryReleaseEvents) {
          await recovery?.logEvent({
            stage: '选品登记',
            code: 'REGISTRY_RELEASE_CONTROL_FAILURE',
            message: `商品 ${release.productId} 预留已${release.settled ? '自动释放' : '尝试释放'}（${release.outcome}/${release.state}）；释放原因=${release.reason}。`,
            detail: release.diagnosticPath || '控件失败诊断路径未返回。',
            productId: release.productId
          })
        }

        const returned = Array.isArray(result.completed) ? result.completed as Array<Record<string, unknown>> : []
        const productEvents: SelectionRunLogInput[] = []
        if (recovery) {
          const priorIds = new Set(completed.map((item) => String(item.productId ?? '').trim()))
          const candidateTitles = new Map(fetched.map((item) => [item.productId, item.title]))
          const executionIndexes = new Set(selectedIndexesToExecute)
          const selectedIds = new Set(fetched.filter((item) => executionIndexes.has(item.cardIndex)).map((item) => item.productId))
          const refillIds = new Set(registryReplacementIds)
          for (const item of returned) {
            const productId = String(item.productId ?? '').trim()
            if (!/^\d+$/.test(productId) || priorIds.has(productId) ||
                (item.registryExcluded === true && !selectedIds.has(productId))) continue
            if (accountRefill || newlyCollectedRefillIds.has(productId)) {
              refillIds.add(productId)
            } else if (!refillIds.has(productId)) {
              productEvents.push({
                stage: '账号选品', code: 'INFO_SELECTION_FIRST_PASS_PRODUCT',
                message: '首轮处理此商品。', productId, productTitle: String(item.title ?? '')
              })
            }
          }
          for (const productId of refillIds) {
            if (priorIds.has(productId)) continue
            productEvents.push({
              stage: '账号选品与补品', code: 'INFO_SELECTION_REFILL_PRODUCT',
              message: registryReplacementIds.has(productId) ? '已预留为本轮备用候选。' : '为当前账号补充候选。',
              productId, productTitle: candidateTitles.get(productId)
            })
          }
        }
        if (!returned.length && !poolConsumerTimedOut) {
          await recovery?.logEvents(productEvents)
          throw new Error('百应没有返回已执行的商品结果。')
        }
        if (poolConsumerOnly && recovery) {
          const stages = [
            ['sourceListMs', '当前账号来源列表读取'],
            ['decisionDetailMs', '决策页加载及校验'],
            ['cartActionMs', '点击至加车结果判定'],
            ['cartReadbackMs', '选品车回读']
          ] as const
          productEvents.push(...returned.flatMap((item): SelectionRunLogInput[] => {
            if (typeof item.poolTimingsMs !== 'object' || item.poolTimingsMs === null) return []
            const timings = item.poolTimingsMs as Record<string, unknown>
            const durations = stages.flatMap(([key, label]) => {
              const elapsed = timings[key]
              return typeof elapsed === 'number' && Number.isFinite(elapsed) && elapsed >= 0
                ? [label + ' ' + elapsed + ' ms']
                : []
            })
            if (!durations.length) return []
            return [{
              stage: '候选池商品核验',
              code: 'INFO_POOL_CONSUMER_TIMING',
              message: durations.join('，'),
              productId: String(item.productId ?? ''),
              productTitle: String(item.title ?? '')
            }]
          }))
        }
        const reportedAnalysisCount = Number(result.analysisAttemptedCount)
        const analysisAttemptedCount = Number.isFinite(reportedAnalysisCount)
          ? Math.max(0, reportedAnalysisCount)
          : returned.length
        const addedCount = returned.filter((item) => item.cartAdded === true).length
        reportSelectionProgress(targetAccountId, '已收到加车处理结果', {
          itemIndex: analysisAttemptedCount,
          itemTotal: analysisAttemptedCount,
          percent: 100,
          message: `详情核验 ${analysisAttemptedCount} 个候选；成功加入选品车 ${addedCount} 个`
        })
        if (recovery) {
          for (const item of returned) {
            const status = String(item.status ?? '')
            const analysisRejected = item.analysisRejected === true
            const titleFilterExcluded = item.titleFilterExcluded === true
            const productId = String(item.productId ?? '')
            const productTitle = String(item.title ?? '')
            if (titleFilterExcluded) {
              const reason = String(item.status || `商品标题命中屏蔽词「${String(item.titleBannedWord ?? '')}」`)
              productEvents.push({
                stage: '商品标题屏蔽', code: 'WARNING_TITLE_BANNED_WORD',
                message: `${productTitle || productId}：${reason}`,
                detail: Array.isArray(item.thresholdReasons) ? item.thresholdReasons.map(String).join('\n') : reason,
                productId, productTitle
              })
            } else if (analysisRejected) {
              const reasons = Array.isArray(item.thresholdReasons) ? item.thresholdReasons.map(String) : []
              productEvents.push({
                stage: '商品数据分析', code: 'WARNING_PRODUCT_ANALYSIS_FILTERED',
                message: conciseFailureMessage(status) || '实测数据未达到当前筛选条件，已跳过。',
                detail: reasons.join('\n') || String(item.analysisError ?? ''), productId, productTitle
              })
            } else if (item.skipped === true) {
              productEvents.push({
                stage: '商品处理', code: 'WARNING_PRODUCT_SKIPPED',
                message: conciseFailureMessage(status) || '本商品已跳过，批次继续处理其他商品。',
                detail: typeof item.error === 'string' ? item.error : '', productId, productTitle
              })
            } else if (item.cartAdded === true) {
              productEvents.push({
                stage: '加入选品车', code: 'SUCCESS_PRODUCT_CART_ADDED',
                message: '已确认加入当前账号选品车。',
                detail: status, productId, productTitle
              })
            }
            const actionableFailure = analysisRejected || item.cartAdded !== true || Boolean(item.error) ||
              Boolean(item.manualAction) || /失败|无法打开|未能|超时|未确认|不匹配|缺少|没有返回/.test(status)
            if (!actionableFailure || analysisRejected || item.skipped === true) continue
            const cartFailed = item.cartAdded !== true
            const detailStage = !cartFailed && /详情|图片|素材/.test(status)
            const diagnosticDetail = typeof item.error === 'string'
                ? item.error
              : Array.isArray(item.imageErrors) ? item.imageErrors.map(String).join('\n') : status
            productEvents.push({
              stage: cartFailed ? '加入选品车' : detailStage ? '商品详情/素材' : '百应商品处理',
              code: cartFailed ? 'CART_NOT_CONFIRMED' : detailStage ? 'DETAIL_OR_ASSET_FAILED' : 'PRODUCT_STEP_FAILED',
              message: conciseFailureMessage(status || (item.manualAction ? '需要人工处理' : item.error)) ||
                (cartFailed ? '未确认商品已加入选品车。' : '商品后续处理失败。'),
              detail: diagnosticDetail,
              productId,
              productTitle
            })
          }
          await recovery.logEvents(productEvents)
        }
        const returnedIds = new Set(returned.map((item) => String(item.productId ?? '')))
        const priorById = new Map(completed.map((item) => [String(item.productId ?? ''), item]))
        const mergedReturned = returned.map((item) => {
          const prior = priorById.get(String(item.productId ?? ''))
          // 重新通过筛选的商品不能继承上次“类目未知”等淘汰标记。
          return { ...(prior?.skipped === true ? {} : prior ?? {}), ...item }
        })
        completed = [...completed.filter((item) => !returnedIds.has(String(item.productId ?? ''))), ...mergedReturned]
        const returnedByProductId = new Map<string, Record<string, unknown>>(returned
          .filter((item) => String(item.productId ?? ''))
          .map((item) => [String(item.productId), item] as const))
        fetched = fetched.map((candidate) => {
          const analysis = returnedByProductId.get(candidate.productId)
          return analysis ? { ...candidate, ...analysis } as SelectionCandidate : candidate
        })
        const consumerRejectedIds = poolConsumerOnly
          ? [...new Set(returned.filter((item) =>
              (item.analysisRejected === true || item.titleFilterExcluded === true) &&
              item.skipped === true && item.temporarilyDeferred !== true &&
              item.cartAttempted !== true && item.cartAdded !== true
            )
            .map((item) => String(item.productId ?? '').trim()).filter((id) => /^\d+$/.test(id)))]
          : []
        if (consumerRejectedIds.length && recovery) {
          const discardedIds = new Set(consumerRejectedIds)
          completed = completed.map((item) => {
            if (!discardedIds.has(String(item.productId ?? ''))) return item
            const status = String(item.status ?? '').trim()
            return {
              ...item, skipped: true, discardedFromPool: true,
              status: status.includes('已废弃') ? status :
                (status ? status + '；' : '') + '已废弃，不再参与本批候选分配'
            }
          })
        }
        const switchCodeFor = (item: Record<string, unknown>) => {
          if (poolConsumerOnly) {
            const code = item.accountStopCode
            return code === 'ACCOUNT_SWITCH_CAPTCHA' || code === 'ACCOUNT_SWITCH_LOGIN' ||
              code === 'ACCOUNT_SWITCH_DISCONNECT' ? code : undefined
          }
          return toUserSelectionError([item.error, item.status]
            .filter((value) => typeof value === 'string').join('\n')).classification
        }
        const switchItem = returned.find((item) => {
          if (item.manualAction === 'complete_baiying_verification') return true
          const code = switchCodeFor(item)
          return code === 'ACCOUNT_SWITCH_CAPTCHA' || code === 'ACCOUNT_SWITCH_LOGIN' ||
            code === 'ACCOUNT_SWITCH_DISCONNECT' || code === 'LOGIN_OR_PAGE_STATE_UNCONFIRMED' ||
            code === 'SEARCHBOX_ZERO_EXHAUSTED' || code === 'SEARCHBOX_CONTROL_EXHAUSTED'
        })
        if (switchItem) {
          const switchClassification = switchItem.manualAction === 'complete_baiying_verification'
            ? 'ACCOUNT_SWITCH_CAPTCHA' : switchCodeFor(switchItem)
          const detail = [switchItem.error, switchItem.status].filter((value) => typeof value === 'string').join('\n')
          const loginUnconfirmed = switchClassification === 'LOGIN_OR_PAGE_STATE_UNCONFIRMED' ||
            ((switchClassification === 'ACCOUNT_SWITCH_LOGIN' || switchClassification === 'ACCOUNT_SWITCH_CAPTCHA') &&
              switchItem.manualAction !== 'complete_baiying_verification' &&
              !accountManualAction([switchItem.accountStopCode, detail].filter(Boolean).join('：')))
          const normalizedClassification = loginUnconfirmed ? 'ACCOUNT_LOGIN_STATE_UNCONFIRMED' : switchClassification
          if (normalizedClassification === 'ACCOUNT_SWITCH_CAPTCHA' || normalizedClassification === 'ACCOUNT_SWITCH_LOGIN' ||
              normalizedClassification === 'ACCOUNT_SWITCH_DISCONNECT' || normalizedClassification === 'SEARCHBOX_ZERO_EXHAUSTED' ||
              normalizedClassification === 'SEARCHBOX_CONTROL_EXHAUSTED' || normalizedClassification === 'ACCOUNT_LOGIN_STATE_UNCONFIRMED') {
            const userError = toUserSelectionError({ classification: normalizedClassification, message: detail })
            const message = loginUnconfirmed ? '登录状态暂时无法确认，已保存进度。' : userError.userMessage
            const reason = `${normalizedClassification}：${message}`
            const failedStage = switchItem.cartAdded === true ? 'video_pending' : 'cart_pending'
            if (recovery) {
              await recovery.logFailure({
                stage: failedStage === 'video_pending' ? '商品详情/素材' : '加入选品车',
                code: normalizedClassification,
                message,
                detail,
                productId: String(switchItem.productId ?? ''),
                productTitle: String(switchItem.title ?? '')
              })
              await recovery.persist({
                state: 'failed', stage: failedStage, error: reason,
                candidates: fetched, selectedIndexes, completed
              })
            }
            throw new Error(reason)
          }
        }
        if (consumerRejectedIds.length && recovery) {
          // 先落盘逐商品结果和已确认加车状态，再清空候选快照等待补池。
          await recovery.persist({
            state: 'in_progress', stage: 'cart_pending', error: '',
            candidates: fetched, selectedIndexes, completed
          })
          const latest = await runRecovery(['batch', 'latest'])
          const latestBatch = latest.batch as SelectionRecoveryBatch | null
          const currentPool = latestBatch?.payload.candidatePool as BatchCandidatePool | undefined
          const settingsSnapshot = latestBatch?.payload.settingsSnapshot as Record<string, unknown> | undefined
          if (!latestBatch || latestBatch.batchId !== recovery.batchId || !currentPool || !settingsSnapshot || !currentPool.collectorAccountIds.length) {
            throw new Error('消费账号淘汰商品后无法读取候选池检查点；已保留账号商品结果并暂停批次。')
          }
          const allExcluded = new Set([...(currentPool.excludedProductIds ?? []), ...consumerRejectedIds])
          const poolSave = await runRecovery(['batch', 'pool-save', '--batch-id', recovery.batchId], {
            mode: currentPool.mode ?? 'total',
            quotaRules: currentPool.quotaRules ?? [],
            quotaTransfers: currentPool.quotaTransfers ?? [],
            target: currentPool.target,
            collectorAccountIds: currentPool.collectorAccountIds,
            collectorAccountId: currentPool.collectorAccountIds[0],
            capturedAt: new Date().toISOString(),
            filterFingerprint: currentPool.filterFingerprint,
            rows: [],
            excludedProductIds: [...allExcluded],
            sourceState: currentPool.sourceState
          })
          const poolResult = poolSave.pool as { count?: number } | undefined
          const expectedPoolCount = currentPool.rows.filter((row) => !allExcluded.has(row.productId)).length
          if (Number(poolResult?.count) !== expectedPoolCount) {
            throw new Error('消费淘汰商品后候选池落盘数量不一致；已暂停批次并保留检查点。')
          }
          for (const item of completed.filter((row) => row.cartAdded === true && String(row.productId ?? ''))) {
            await runRecovery([
              'quota-record-once', '--batch-id', recovery.batchId, '--account-id', String(targetAccountId),
              '--product-id', String(item.productId), '--event', 'cart', '--videos', '0'
            ])
          }
          const reason = `消费账号详情核验淘汰 ${consumerRejectedIds.length} 个商品，已标注废弃并从本批候选池全局排除；继续从本批候选池补位，候选不足时再补采。`
          await recovery.logEvent({
            stage: '候选池补采', code: 'WARNING_CONSUMER_DETAIL_REJECTED',
            message: reason,
            detail: `全局排除商品 ID：${consumerRejectedIds.join('、')}；剩余池内 ${poolResult?.count ?? 0}/${currentPool.target}。`,
            productId: consumerRejectedIds[0]
          })
          if (!poolConsumerTimedOut) {
            await recovery.persist({
              state: 'needs_retry', stage: 'candidate_refilling', error: reason,
              candidates: [], selectedIndexes: [], completed
            })
            await runRecovery(['batch', 'update', '--batch-id', recovery.batchId, '--state', 'needs_retry'])
            return { status: '部分完成', message: reason, continueBatch: true }
          }
        }
        if (poolConsumerTimedOut) {
          const reason = '当前账号选品桥接超时且已确认退出；已保存逐商品检查点，批次末尾再补齐。'
          if (recovery) {
            await recovery.persist({
              state: 'needs_retry', stage: 'cart_pending', error: reason,
              candidates: fetched, selectedIndexes, completed
            })
            if (!consumerRejectedIds.length) {
              for (const item of completed.filter((row) => row.cartAdded === true && String(row.productId ?? ''))) {
                await runRecovery([
                  'quota-record-once', '--batch-id', recovery.batchId, '--account-id', String(targetAccountId),
                  '--product-id', String(item.productId), '--event', 'cart', '--videos', '0'
                ])
              }
            }
            const untouchedCount = Array.isArray(result.preCartUntouchedProductIds) ? result.preCartUntouchedProductIds.length : 0
            await recovery.logEvent({
              stage: '加入选品车', code: 'WARNING_POOL_CONSUMER_TIMEOUT',
              message: reason,
              detail: `本次确认加车 ${addedCount} 件；${untouchedCount} 件有未点击证明；结果不明的商品保留占用。`
            })
          }
          return { status: '部分完成', message: reason, continueBatch: true }
        }
        if (accountId.value === targetAccountId) candidates.value = fetched
      }
      await persistStage('quota_cart', { candidates: fetched, selectedIndexes, completed })
    }

    if (!completed.length) throw new Error('恢复任务中没有可继续处理的商品结果。')
    stage = '记录已加车商品'
    accountStatuses[targetAccountId] = '记录已加车商品'
    const quotaProducts = completed.filter((item) => item.skipped !== true && item.cartAdded === true && String(item.productId ?? ''))
    for (const [quotaIndex, item] of quotaProducts.entries()) {
      const productId = String(item.productId ?? '')
      reportSelectionProgress(targetAccountId, '记录已加车商品', {
        itemIndex: quotaIndex + 1,
        itemTotal: quotaProducts.length,
        message: `记录商品 ${quotaIndex + 1}/${quotaProducts.length} 的配额`
      })
      if (!productId) continue
      if (recovery) {
        await runRecovery([
          'quota-record-once', '--batch-id', recovery.batchId, '--account-id', String(targetAccountId),
          '--product-id', productId, '--event', 'cart', '--videos', '0'
        ])
      } else {
        await runEngine('selection_settings.py', [
          '--db', DB_PATH, 'quota', 'record', '--account-id', String(targetAccountId), '--product-id', productId, '--videos', '0'
        ])
      }
    }
    await persistStage('video_pending', { candidates: fetched, selectedIndexes, completed })
    const pausedBeforeVideo = await stopCurrentAccountForPause('video_pending')
    if (pausedBeforeVideo) return pausedBeforeVideo

    stage = publishExistingFirst ? '续发已加车商品' : publishPreparedOnly ? '发布本批已备视频' : '商品详情图转视频'
    accountStatuses[targetAccountId] = stage
    reportSelectionProgress(targetAccountId, stage, {
      itemIndex: 0,
      itemTotal: completed.length,
      message: `准备处理 ${completed.length} 个选品结果`
    })
    const videoResults: string[] = []
    let hasCartFailure = completed.some((item) =>
      item.cartAdded !== true && item.skipReason === 'POOL_LIST_CART_UNAVAILABLE')
    let hasQuotaFailure = false
    let hasQueueFailure = false
    type FreshPagePublishStop = { code: string; reason: string; productId: string; continueBatch: boolean }
    const enqueueGeneratedVideo = async (
      item: Record<string, unknown>, productId: string
    ): Promise<FreshPagePublishStop | undefined> => {
      const videoPath = typeof item.video9x16 === 'string' ? item.video9x16 : ''
      if (!productId || !videoPath) throw new Error('缺少商品 ID 或 9:16 视频路径，不能加入发布队列')
      try {
        const queued = await runEngine('publish_queue.py', [
          '--db', DB_PATH, 'add-generated', '--account-id', String(targetAccountId),
          '--product-id', productId, '--video-path', videoPath
        ])
        if (queued.ok !== true) throw new Error(String(queued.error ?? '发布队列未确认接收任务'))
        const queueId = Number(queued.id)
        if (!Number.isInteger(queueId) || queueId < 1) throw new Error('发布队列没有返回有效任务编号')
        const queueStatus = String(queued.status ?? 'awaiting_confirmation')
        const autoPublish = queued.autoPublish === true
        const alreadyExists = queued.alreadyExists === true
        let existingPlatformStatus = ''
        let existingScheduleAt = ''
        let existingDeferredSubmission = false
        if (alreadyExists) {
          const lock = (await loadProductPublishLocks(targetAccountId, [productId])).get(productId)
          const index = lock?.taskIds.indexOf(queueId) ?? -1
          existingPlatformStatus = index >= 0 ? String(lock?.platformStatuses[index] ?? '') : ''
          existingScheduleAt = index >= 0 ? String(lock?.scheduleTimes?.[index] ?? '') : ''
          existingDeferredSubmission = index >= 0 && lock?.deferredSubmissions?.[index] === true
          if (!existingPlatformStatus) throw new Error('已有发布队列状态无法按任务编号核对，检查点已保留')
        }
        const queueStatusText = queueStatus === 'awaiting_confirmation'
          ? '待确认'
          : queueStatus === 'scheduled' ? (autoPublish ? '全自动发布已排期' : '已确认排期') : queueStatus
        const rolledDays = Number(queued.rolledDays ?? 0)
        const scheduleAt = String(queued.scheduleAt ?? existingScheduleAt)
        if (scheduleAt) item.publishScheduleAt = scheduleAt
        let publishQueueStatus = existingPlatformStatus && existingPlatformStatus !== 'not_uploaded' ? existingPlatformStatus : queueStatus
        let queueMessage = alreadyExists
          ? `队列已有任务 #${queueId}（${existingPlatformStatus === 'published' ? '发布成功' : queueStatusText}）`
          : rolledDays > 0
            ? `已加入${autoPublish ? '全自动发布' : '待确认'}队列 #${queueId}，配额顺延 ${rolledDays} 天${scheduleAt ? `，计划时间 ${scheduleAt.replace('T', ' ')}` : ''}`
          : autoPublish
            ? `已加入全自动发布队列 #${queueId}，正在启动发布`
            : `已加入待确认队列 #${queueId}`
        let queueError = alreadyExists && publishQueueStatus !== 'published'
          ? String(item.publishQueueError ?? '') : ''
        let publishStop: FreshPagePublishStop | undefined
        const shouldRunAutoPublish = autoPublish && rolledDays <= 0 && (!alreadyExists ||
          (queueStatus === 'scheduled' && (existingPlatformStatus === 'not_uploaded' || existingDeferredSubmission) &&
            Boolean(scheduleAt) && Date.parse(scheduleAt) <= Date.now()))
        if (recovery) {
          item.publishQueueTaskId = queueId
          item.publishQueueStatus = publishQueueStatus
          await recovery.persist({ state: 'in_progress', stage: 'video_pending', completed })
        }
        const currentProductProgress = {
          itemIndex: Math.min(completed.indexOf(item) + 1, completed.length),
          itemTotal: completed.length
        }
        reportSelectionProgress(targetAccountId, shouldRunAutoPublish ? '全自动发布当前商品' : '写入发布队列', {
          ...currentProductProgress,
          percent: shouldRunAutoPublish ? 0 : 100,
          message: shouldRunAutoPublish
            ? `商品已加入队列 #${queueId}，准备自动发布`
            : queueMessage
        })
        if (shouldRunAutoPublish) {
          reportSelectionProgress(targetAccountId, '立即发布当前商品', {
            ...currentProductProgress,
            percent: 0,
            message: `商品 ${String(item.title ?? productId)} 已完成图转视频，正在按账号启动抖音发布`
          })
          activeAutoPublishQueueId = queueId
          try {
            const publishProgress = await window.api.publish.runNow(queueId)
            if (publishProgress.state === 'succeeded') {
               item.publishSpeechModelWaiting = false
              queueMessage = `全自动发布完成（队列 #${queueId}：${publishProgress.stage}）`
              item.publishResult = publishProgress.stage
              publishQueueStatus = publishProgress.stage === '发布成功'
                ? 'published'
                : publishProgress.stage === '已提交平台审核' ? 'submitted_review' : queueStatus
              if (publishQueueStatus === 'published' &&
                  publishProgress.queueId === queueId && publishProgress.accountId === targetAccountId) {
                await recovery?.logEvent?.({
                  stage: '自动发布', code: 'INFO_SELECTION_ACCOUNT_PUBLISH_CONFIRMED',
                  message: '当前账号已确认发布成功。', productId
                })
              }
            } else {
              const reason = String(publishProgress.error ?? publishProgress.message ?? '自动发布未完成，任务已保留待核查')
              const code = publishProgress.classification
              const sameTask = publishProgress.queueId === queueId && publishProgress.accountId === targetAccountId
              const submissionUncertain = code === 'CREATOR_FRESH_SUBMISSION_UNCERTAIN'
              const manual = sameTask && !submissionUncertain && publishProgress.state === 'failed'
                ? accountManualAction([code, reason].filter(Boolean).join('：')) : undefined
              if (sameTask && (code === 'CREATOR_PLATFORM_PUBLISH_QUOTA' || code === 'PUBLISH_QUOTA_DEFERRED')) {
                publishQueueStatus = 'scheduled'
                queueMessage = String(publishProgress.message ?? '发布额度已满，原任务已顺延。')
                queueError = ''
                const lock = (await loadProductPublishLocks(targetAccountId, [productId])).get(productId)
                const index = lock?.taskIds.indexOf(queueId) ?? -1
                if (index >= 0) {
                  const platformStatus = lock?.platformStatuses[index]
                  if (platformStatus && platformStatus !== 'not_uploaded') publishQueueStatus = platformStatus
                  item.publishScheduleAt = lock?.scheduleTimes?.[index] ?? ''
                }
              } else if (sameTask && code === 'BAIYING_PUBLISH_ROW_RETRY_PENDING') {
                publishQueueStatus = 'needs_review'
                item.publishCartRowRetryPending = true
                queueMessage = '商品行变化，保留原任务，等待本批其他发布任务处理完后重试一次。'
                queueError = ''
                await recovery?.logEvent?.({
                  stage: '自动发布', code, message: queueMessage, productId, productTitle: String(item.title ?? '')
                })
              } else if (publishProgress.state === 'failed' && sameTask && code === 'CREATOR_PRODUCT_UNAVAILABLE') {
                publishQueueStatus = 'isolated'
                item.publishPermanentFailure = true
                queueMessage = '平台明确判定该商品无法发布，原记录已保留，将补对应缺额。'
                queueError = reason
                await recovery?.logFailure({
                  stage: '自动发布', code, message: queueMessage, detail: reason,
                  productId, productTitle: String(item.title ?? '')
                })
              } else if (sameTask && code === 'BROWSER_PAGE_LIMIT') {
                publishQueueStatus = 'needs_review'
                queueMessage = (publishProgress as unknown as Record<string, unknown>).resourceAutoResume === true
                  ? '当前账号标签已满，保护页和原任务保留；页面资源释放后自动恢复原任务。'
                  : '当前账号标签已满，保护页和原任务保留；原上传状态需要核查后重试。'
                queueError = ''
                await recovery?.logEvent?.({ stage: '等待浏览器页面资源', code, message: queueMessage, productId })
                publishStop = { code, reason: queueMessage, productId, continueBatch: true }
              } else if (manual === 'login' || manual === 'verification') {
                queueMessage = '当前账号需要重新登录或完成安全验证，已保留原发布任务。'
                queueError = reason
                publishStop = {
                  code: manual === 'login' ? 'ACCOUNT_SWITCH_LOGIN' : 'ACCOUNT_SWITCH_CAPTCHA',
                  reason: queueMessage, productId, continueBatch: true
                }
              } else if (publishProgress.state === 'failed' && sameTask && submissionUncertain) {
                publishQueueStatus = 'submission_uncertain'
                item.publishQueueUnknown = true
                hasQueueFailure = true
                queueMessage = `队列 #${queueId} 的提交结果已保存为待核对，继续处理其他商品。`
                queueError = reason
                await recovery?.logFailure({
                  stage: '自动发布', code,
                  message: conciseFailureMessage(queueMessage), detail: reason,
                  productId, productTitle: String(item.title ?? '')
                })
              } else if (publishProgress.state === 'failed' && code && (
                code === 'CREATOR_LAYOUT_BLOCKED' || code === 'CREATOR_FRESH_CHECKPOINT_FAILED' || submissionUncertain
              )) {
                const continueBatch = sameTask && code === 'CREATOR_LAYOUT_BLOCKED'
                queueMessage = continueBatch
                  ? `投稿页的发布按钮仍不可点击，确认未提交。已保存队列 #${queueId}，确认关闭当前账号浏览器后换号。`
                  : `队列 #${queueId} 的发布检查点未确认保存，批次等待核查。`
                queueError = `${queueMessage} ${reason}`
                if (!continueBatch) item.publishQueueUnknown = true
                publishStop = {
                  code: sameTask ? code : 'CREATOR_FRESH_CHECKPOINT_FAILED',
                  reason: queueError, productId, continueBatch
                }
              } else {
                queueMessage = `本商品自动发布未完成（队列 #${queueId}）：${reason}；选品继续处理后续商品`
                queueError = reason
                await recovery?.logFailure({
                  stage: '自动发布', code: 'AUTO_PUBLISH_FAILED',
                  message: conciseFailureMessage(reason), detail: reason,
                  productId, productTitle: String(item.title ?? '')
                })
              }
            }
          } catch (cause) {
            const reason = String(cause instanceof Error ? cause.message : cause)
            queueMessage = `本商品自动发布未启动（队列 #${queueId}）：${reason}；选品继续处理后续商品`
            queueError = reason
            await recovery?.logFailure({
              stage: '自动发布', code: 'AUTO_PUBLISH_NOT_STARTED',
              message: conciseFailureMessage(reason), detail: reason,
              productId, productTitle: String(item.title ?? '')
            })
          } finally {
            if (activeAutoPublishQueueId === queueId) activeAutoPublishQueueId = null
          }
          reportSelectionProgress(targetAccountId, '当前商品自动发布处理结束', {
            ...currentProductProgress,
            percent: 100,
            message: queueMessage
          })
        }
        item.publishQueueTaskId = queueId
        item.publishQueueStatus = publishQueueStatus
        item.batchVideoReady = false
        item.autoPublish = autoPublish
        item.publishQueueError = queueError
        item.status = String(item.status ?? '已加车').replace(/；发布队列(?:失败)?[:：].*$/, '') + '；发布队列：' + queueMessage
        videoResults.push(String(item.title ?? productId) + '：' + queueMessage)
        if (publishStop) return publishStop
        if (recovery) await recovery.persist({ state: 'in_progress', stage: 'video_pending', completed })
      } catch (cause) {
        const reason = String(cause instanceof Error ? cause.message : cause)
        hasQueueFailure = true
        item.batchVideoReady = false
        item.publishQueueUnknown = true
        item.publishQueueError = reason
        item.status = String(item.status ?? '已加车').replace(/；发布队列(?:失败)?[:：].*$/, '') + '；发布队列失败：' + reason
        videoResults.push(String(item.title ?? productId) + '：加入发布队列失败（' + reason + '）')
        await recovery?.logFailure({
          stage: '写入发布队列', code: 'PUBLISH_QUEUE_FAILED',
          message: '已生成视频，但写入本地发布队列失败：' + conciseFailureMessage(reason),
          detail: reason, productId, productTitle: String(item.title ?? '')
        })
        if (recovery) await recovery.persist({ state: 'in_progress', stage: 'video_pending', completed })
      }
      return undefined
    }
    let publishStop: FreshPagePublishStop | undefined
    for (const [productIndex, item] of completed.entries()) {
      const pausedBetweenProducts = await stopCurrentAccountForPause('video_pending')
      if (pausedBetweenProducts) return pausedBetweenProducts
      const productId = String(item.productId ?? '')
      const retrySavedVideo = !publishPreparedOnly && hasRetryableDetailVideoTimeout(item)
      if (publishPreparedOnly && !hasPreparedBatchVideo(item)) continue
      if (publishExistingFirst && [38, 39, 42].includes(Number(item.publishQueueTaskId))) continue
      if (publishExistingFirst && !hasPreparedBatchVideo(item) && !hasBatchVideoToPrepare(item)) continue
      reportSelectionProgress(targetAccountId, stage, {
        itemIndex: productIndex + 1,
        itemTotal: completed.length,
        message: `商品 ${productIndex + 1}/${completed.length}：${String(item.title ?? productId)}`
      })
      if (item.skipped === true) {
        videoResults.push(String(item.title ?? productId) + '：已跳过并记录，继续处理其他商品')
        continue
      }
      if (item.cartAdded !== true) {
        hasCartFailure = true
        videoResults.push(String(item.title ?? productId) + '：加车未确认，任务保留待重试')
        continue
      }
      if (item.videoProcessingFailed === true && !retrySavedVideo) {
        videoResults.push(String(item.title ?? productId) + '：视频任务失败，原商品保留待恢复')
        continue
      }
      if (item.publishQueueUnknown === true) {
        videoResults.push(String(item.title ?? productId) + '：发布队列写入结果待核查，原任务不重复提交')
        continue
      }
      if (item.publishPermanentFailure === true || item.publishQueueStatus === 'published') continue
      if (typeof item.video9x16 === 'string') {
        if (recovery && productId) {
          await runRecovery([
            'quota-record-once', '--batch-id', recovery.batchId, '--account-id', String(targetAccountId),
            '--product-id', productId, '--event', 'video', '--videos', '1'
          ])
        }
        if (publishVideos) {
          publishStop = await enqueueGeneratedVideo(item, productId)
          if (publishStop) break
        } else if (!item.publishQueueTaskId) {
          item.batchVideoReady = true
          await recovery?.persist({ state: 'in_progress', stage: 'video_pending', completed })
        }
        continue
      }
      if (item.manualAction === 'complete_baiying_verification' && !resumeAfterCart) {
        const reason = 'ACCOUNT_SWITCH_CAPTCHA：百应要求手动完成验证码或安全验证；已停止当前账号，保留已加车检查点并继续后续账号。'
        item.status = String(item.status ?? '已加车') + '；需要手动完成百应验证，已停止当前账号'
        videoResults.push(String(item.title ?? productId) + '：需要手动完成百应验证，已停止当前账号；恢复时不会重复加车')
        if (recovery) await recovery.persist({ state: 'failed', stage: 'video_pending', error: reason, completed })
        throw new Error(reason)
      }
      if (resumeAfterCart && item.manualAction === 'complete_baiying_verification') {
        delete item.manualAction
      }
      let imagePaths = Array.isArray(item.imagePaths) ? item.imagePaths.map(String) : []
      if (!imagePaths.length || typeof item.outputDir !== 'string') {
        const candidate = fetched.find((row) => row.productId === productId)
        const listCart = item.cartPath === 'listVerifiedCart'
        if (listCart && (!resumeAfterCart || !candidate)) {
          videoResults.push(String(item.title ?? productId) + '：加车已确认，列表商品图待补')
          continue
        }
        try {
          if (!recovery) throw new Error('缺少原账号恢复检查点，任务已保留')
          const detail = !listCart && item.historicalCartConfirmed === true
            ? await window.api.browser.recoverHistoricalCart(toPlainSelectionPayload({
              batchId: recovery.batchId, accountId: targetAccountId, productId,
              mode: 'detail' as const, downloadPath: context.downloadPath, settings
            }))
            : candidate ? await window.api.browser.runBaiyingSelection(toPlainSelectionPayload({
              ...profile,
              settings: listCart ? { ...settings, _visibleSourcesOnly: true, _poolConsumerOnly: true } : settings,
              accountId: targetAccountId,
              accountKey: registryAccountKey(targetAccountId),
              downloadPath: context.downloadPath,
              selectedIndexes: [candidate.cardIndex],
              candidateSnapshot: fetched.map((row) => row.productId === productId
                ? { ...row, cartAdded: true }
                : row),
              recoverExistingCart: true,
              refreshCandidatesById: true,
              previewOnly: false,
              closeAfterAutomation: !recovery
            })) : null
          if (!detail) throw new Error('恢复检查点缺少原商品候选，任务已保留')
          if (detail.ok !== true || detail.reason) {
            throw new Error(String(detail.error ?? detail.reason ?? '百应商品详情采集失败'))
          }
          if (detail.poolConsumerRateLimit) throw new Error(String(detail.poolConsumerRateLimit))
          const returned = Array.isArray(detail.completed) ? detail.completed as Array<Record<string, unknown>> : []
          const recovered = returned.find((entry) => String(entry.productId ?? '') === productId)
          if (!recovered || recovered.cartAdded !== true) throw new Error('没有按原商品 ID 恢复到已加车商品')
          const recoveredImages = Array.isArray(recovered.imagePaths) ? recovered.imagePaths.map(String) : []
          if (!recoveredImages.length || typeof recovered.outputDir !== 'string') {
            throw new Error(String(recovered.status ?? '百应商品详情没有返回可用图片'))
          }
          Object.assign(item, recovered, {
            productId,
            cartAdded: true,
            cartStatus: String(item.cartStatus ?? recovered.cartStatus ?? '已在选品车')
          })
          imagePaths = recoveredImages
          await recovery.persist({ state: 'in_progress', stage: 'video_pending', completed })
          const pausedAfterDetail = await stopCurrentAccountForPause('video_pending')
          if (pausedAfterDetail) return pausedAfterDetail
        } catch (cause) {
          const reason = String(cause instanceof Error ? cause.message : cause)
          const classification = toUserSelectionError(cause).classification
          const manual = accountManualAction(reason)
          if (manual === 'verification') {
            item.manualAction = 'complete_baiying_verification'
          }
          item.status = String(item.status ?? '已加车') + '；详情图恢复失败：' + reason
          videoResults.push(String(item.title ?? productId) + '：详情图恢复失败（' + reason + '）')
          await recovery?.logFailure({
            stage: '恢复详情图', code: 'DETAIL_IMAGE_RECOVERY_FAILED',
            message: '商品已确认加车，但详情图恢复失败：' + conciseFailureMessage(reason),
            detail: reason, productId, productTitle: String(item.title ?? '')
          })
          if (classification === 'ACCOUNT_SWITCH_CAPTCHA' || classification === 'ACCOUNT_SWITCH_LOGIN' ||
              classification === 'ACCOUNT_SWITCH_DISCONNECT' || classification === 'LOGIN_OR_PAGE_STATE_UNCONFIRMED') {
            const loginUnconfirmed = classification === 'LOGIN_OR_PAGE_STATE_UNCONFIRMED' ||
              (classification === 'ACCOUNT_SWITCH_LOGIN' && manual !== 'login') ||
              (classification === 'ACCOUNT_SWITCH_CAPTCHA' && manual !== 'verification')
            const switchReason = loginUnconfirmed ? 'ACCOUNT_LOGIN_STATE_UNCONFIRMED：登录状态暂时无法确认，已保存进度。'
              : `${classification}：${toUserSelectionError(cause).userMessage}`
            if (recovery) await recovery.persist({ state: 'failed', stage: 'video_pending', error: switchReason, completed })
            throw new Error(switchReason)
          }
          item.videoProcessingFailed = true
          if (recovery) await recovery.persist({ state: 'in_progress', stage: 'video_pending', completed })
          continue
        }
      }
      if (!imagePaths.length || typeof item.outputDir !== 'string') {
        item.videoProcessingFailed = true
        item.status = String(item.status ?? '已加车') + '；缺少详情图或输出目录，待恢复'
        videoResults.push(String(item.title ?? productId) + '：缺少详情图或输出目录')
        await recovery?.logFailure({
          stage: '详情图校验', code: 'DETAIL_IMAGES_MISSING',
          message: '缺少详情图或输出目录，无法生成视频',
          detail: String(item.status ?? ''), productId, productTitle: String(item.title ?? '')
        })
        if (recovery) await recovery.persist({ state: 'in_progress', stage: 'video_pending', completed })
        continue
      }
      try {
        if (retrySavedVideo) {
          item.status = String(item.status).replace(RETRYABLE_DETAIL_VIDEO_TIMEOUT, '')
          delete item.videoProcessingFailed
          await recovery?.logEvent({
            stage: '详情图转视频', code: 'INFO_DETAIL_VIDEO_TIMEOUT_RECOVERY',
            message: '上次 FFmpeg 转码超时，正在使用本地已保存的详情图恢复。',
            productId, productTitle: String(item.title ?? '')
          })
        }
        const video = await runEngine(
          'image_to_video.py',
          ['--output-dir', item.outputDir],
          { images: imagePaths },
          DETAIL_VIDEO_ENGINE_TIMEOUT_MS,
          (event) => reportSelectionProgress(targetAccountId, event.stage ?? '详情图转视频', {
            itemIndex: productIndex + 1,
            itemTotal: completed.length,
            message: event.message ?? '',
            percent: typeof event.percent === 'number' ? event.percent : null
          })
        )
        if (video.ok !== true) throw new Error(String(video.error ?? '商品详情图转视频失败'))
        const videoResult = (video.data ?? video) as Record<string, unknown>
        item.video9x16 = videoResult.video9x16
        item.video1x1 = videoResult.video1x1
        // Step 17：显式标记详情图生成来源，避免被千川网页下载素材队列误收。
        for (const generatedPath of [videoResult.video9x16, videoResult.video1x1]) {
          if (typeof generatedPath !== 'string' || !generatedPath) continue
          try {
            const sourceRegistration = await runEngine('asset_library.py', [
              '--db', DB_PATH, 'register', '--file-path', generatedPath,
              '--source-type', 'detail_generated', '--account-id', String(targetAccountId),
              '--product-id', productId
            ])
            if (sourceRegistration.ok !== true) throw new Error(String(sourceRegistration.error ?? '素材来源登记失败'))
          } catch (registerError) {
            await recovery?.logFailure({
              stage: '登记生成素材来源', code: 'ASSET_SOURCE_REGISTER_FAILED',
              message: '详情图视频已生成，但素材库来源登记失败',
              detail: String(registerError), productId, productTitle: String(item.title ?? '')
            })
          }
        }
        item.status = String(item.status ?? '已加车') + '；详情图转视频完成'
        videoResults.push(String(item.title ?? productId) + '：9:16 与 1:1 视频已生成')
        if (recovery) await recovery.persist({ state: 'in_progress', stage: 'video_pending', completed })
        const pausedAfterVideo = await stopCurrentAccountForPause('video_pending')
        if (pausedAfterVideo) return pausedAfterVideo
        if (productId) {
          if (recovery) {
            await runRecovery([
              'quota-record-once', '--batch-id', recovery.batchId, '--account-id', String(targetAccountId),
              '--product-id', productId, '--event', 'video', '--videos', '1'
            ])
          } else {
            await runEngine('selection_settings.py', [
              '--db', DB_PATH, 'quota', 'record', '--account-id', String(targetAccountId), '--product-id', productId, '--videos', '1'
            ])
          }
        }
        item.batchVideoReady = true
        await recovery?.persist({ state: 'in_progress', stage: 'video_pending', completed })
      } catch (cause) {
        const reason = String(cause instanceof Error ? cause.message : cause)
        if (typeof item.video9x16 !== 'string') item.videoProcessingFailed = true
        if (reason.includes('INVALID_DETAIL_IMAGE') && typeof item.video9x16 !== 'string') {
          item.skipReason = 'INVALID_DETAIL_IMAGE'
          item.skipped = true
        }
        if (typeof item.video9x16 === 'string') {
          item.batchVideoReady = false
          hasQuotaFailure = true
        }
        item.status = String(item.status ?? '已加车') + '；图转视频失败：' + reason
        videoResults.push(String(item.title ?? productId) + '：图转视频失败（' + reason + '）')
        const queueFailure = /发布队列|队列任务|队列没有返回/.test(reason)
        await recovery?.logFailure({
          stage: queueFailure ? '写入发布队列' : '详情图转视频',
          code: queueFailure ? 'PUBLISH_QUEUE_FAILED' : 'IMAGE_TO_VIDEO_FAILED',
          message: conciseFailureMessage((queueFailure ? '写入本地发布队列失败：' : '详情图转视频失败：') + reason),
          detail: reason, productId, productTitle: String(item.title ?? '')
        })
        if (recovery) await recovery.persist({ state: 'in_progress', stage: 'video_pending', completed })
      }
      if (publishExistingFirst && hasPreparedBatchVideo(item)) {
        publishStop = await enqueueGeneratedVideo(item, productId)
      }
      if (publishStop) break
    }

    const requestedCount = Number(settings.candidateLimit ?? 5)
    const batchTarget = Number.isFinite(requestedCount) ? Math.max(1, Math.min(10, requestedCount)) : 5
    const targetProductCount = batchTarget
    const publishableItems = completed.filter((item) =>
      item.skipped !== true && item.cartAdded === true && typeof item.video9x16 === 'string' && String(item.productId ?? '')
    )
    const { published: publishedConfirmedCount, pending: pendingPublishCount } = batchPublicationProgress(completed)
    if (publishStop) {
      const modelRequired = publishStop.code === 'CREATOR_SPEECH_MODEL_REQUIRED'
      const recoverable = modelRequired || publishStop.continueBatch
      const message = `${publishStop.code}：抖音发布确认 ${publishedConfirmedCount}/${targetProductCount}；${publishStop.reason}`
      if (recovery) {
        await recovery.persist({
          state: recoverable ? 'needs_retry' : 'failed',
          stage: 'video_pending', error: message, candidates: fetched, selectedIndexes, completed
        })
        const entry = {
          stage: '自动发布', code: publishStop.code,
          message: conciseFailureMessage(message), detail: message, productId: publishStop.productId
        }
        if (modelRequired || publishStop.code === 'BROWSER_PAGE_LIMIT') await recovery.logEvent?.(entry)
        else await recovery.logFailure(entry)
      }
      return {
        status: recoverable ? '部分完成' : '失败',
        message, continueBatch: publishStop.continueBatch
      }
    }
    const hasIncompleteProduct = hasQuotaFailure || pendingPublishCount > 0 || publishedConfirmedCount < targetProductCount
    const dedupeSkipped = completed.filter((item) => item.skipped === true && (
      item.registryExcluded === true || item.mutualExclusionSkipped === true || Array.isArray(item.publishQueueTaskIds)
    ))
    const dedupeSkippedIds = new Set(dedupeSkipped.map((item) => String(item.productId ?? '')))
    const productSummary = completed.filter((item) => !dedupeSkippedIds.has(String(item.productId ?? ''))).map((item) =>
      String(item.title ?? item.productId) + '：' + String(item.status ?? '已完成')
    ).join('；')
    const dedupeSummary = dedupeSkipped.length
      ? `商品 ID 防重跳过 ${dedupeSkipped.length} 个，逐项原因见选品日志`
      : ''
    const categorySummary = categoryWarnings.length
      ? `跳过可恢复的类目 / 来源读取问题 ${categoryWarnings.length} 项（原因已记录）`
      : ''
    const preparedVideoCount = publishableItems.filter(hasPreparedBatchVideo).length
    const publishSummary = publishVideos
      ? `抖音发布确认 ${publishedConfirmedCount}/${targetProductCount}`
      : `已备视频 ${preparedVideoCount} 件，等待本批统一发布`
    const summary = [categorySummary, dedupeSummary, publishSummary,
      hasQueueFailure ? '有发布队列异常任务，已保留原任务检查点' : '',
      productSummary, videoResults.length ? '处理结果：' + videoResults.join('；') : '']
      .filter(Boolean).join('；')
    if (consumer11001Reason && recovery) {
      // 保留已确认结果与未知加车占用；点击前暂缓的商品可在本批补齐时重新核验。
      const history = await runRecovery(['batch', 'logs', '--batch-id', recovery.batchId])
      const { code, label } = consumer11001RetryPlan(
        consumer11001Reason, history.runLogs, targetAccountId
      )
      const reason = `${label}；连续两件不同商品异常，已保留确认结果与当前账号缺额；批次末尾按递增等待时间补齐。${consumer11001Reason}`
      const retained = completed.filter((item) => item.cartAdded === true ||
        item.temporarilyDeferred === true || (item.cartAttempted === true && item.skipped !== true))
      await recovery.logEvent({
        stage: '消费账号商品搜索', code,
        message: `${label}；已跳过当前账号并安排批次末尾补齐。`,
        detail: `本轮确认加车 ${quotaProducts.length}/${batchTarget}；未触碰商品已尝试释放预占，结算未确认的仍保持锁定；${consumer11001Reason}`
      })
      await recovery.persist({
        state: 'needs_retry', stage: 'cart_pending', error: reason,
        candidates: [], selectedIndexes: [], completed: retained
      })
      accountStatuses[targetAccountId] = `needs_retry（加车 ${quotaProducts.length}/${batchTarget}，待批次末尾补齐）`
      return { status: '部分完成', message: reason, continueBatch: true }
    }
    if (recovery) {
      if (hasIncompleteProduct && (hasCartFailure || (publishPreparedOnly && savedStage === 'cart_pending'))) {
        await recovery.persist({ state: 'needs_retry', stage: 'cart_pending', error: summary, candidates: fetched, selectedIndexes, completed })
      } else if (hasIncompleteProduct) {
        await recovery.persist({ state: 'needs_retry', stage: 'video_pending', error: summary, completed })
      } else {
        await recovery.persist({ state: 'completed', stage: 'completed', error: '', completed })
      }
    }
    const partial = hasIncompleteProduct
    accountStatuses[targetAccountId] = `选品 ${publishableItems.length}/${targetProductCount}，` +
      (publishVideos ? `发布 ${publishedConfirmedCount}/${targetProductCount}` : `已备视频 ${preparedVideoCount} 件`)
    const resultStage = publishVideos ? '当前账号本轮发布结束' : '当前账号本轮选品结束'
    reportSelectionProgress(targetAccountId, resultStage, {
      itemIndex: completed.length,
      itemTotal: completed.length,
      percent: partial ? null : 100,
      message: `本轮目标 ${batchTarget} 个，已加车 ${quotaProducts.length} 个。${summary}`
    })
    return {
      status: partial ? '部分完成' : '完成',
      message: `本轮目标 ${batchTarget} 个，已加车 ${quotaProducts.length} 个。${summary}`,
      continueBatch: true
    }
  } catch (cause) {
    const reason = String(cause instanceof Error ? cause.message : cause)
    if (recovery) {
      await recovery.logFailure({
        stage: recoveryStage || stage,
        code: 'ACCOUNT_STAGE_FAILED',
        message: '阶段「' + stage + '」失败：' + conciseFailureMessage(reason),
        detail: reason
      })
      try {
        await recovery.persist({
          state: getSelectionErrorRecoveryState(reason),
          stage: recoveryStage || stage,
          error: reason
        })
      } catch {
        // 原始平台错误仍要返回；若数据库同时不可写，批次的旧检查点会在下次启动时保留。
      }
    }
    throw new Error('阶段「' + stage + '」失败：' + reason)
  }
}

async function previewCandidates(): Promise<void> {
  if (busy.value) return
  if (!ensureAccountPathsSaved()) return
  if (accountId.value === null) {
    error.value = '请先添加并选择一个百应账号。'
    return
  }
  const targetAccountId = accountId.value
  if (!isSelectionAccountInScope(targetAccountId)) {
    error.value = '所选账号已不存在，无法预览或执行选品。'
    return
  }
  if (accounts.value.find((account) => account.id === targetAccountId)?.status !== 'active') {
    error.value = '当前账号已停用，不能预览或执行选品。'
    return
  }
  busy.value = true
  error.value = ''
  notice.value = ''
  previewCandidatePool.value = null
  previewCandidatePoolCount.value = 0
  selectionProgress.value = {
    state: 'running', mode: 'preview', accountId: targetAccountId,
    accountName: accounts.value.find((item) => item.id === targetAccountId)?.name ?? `账号 ${targetAccountId}`,
    accountIndex: 1, accountTotal: 1, completedAccounts: 0,
    stage: '准备候选预览', message: '检查账号设置和本地类目计划',
    stepIndex: null, stepTotal: null, stepUnit: '',
    itemIndex: null, itemTotal: null, percent: 0
  }
  try {
    const snapshot = JSON.parse(JSON.stringify(global)) as Record<string, unknown>
    snapshot.sourceScopedFilters = true
    const prepared = await prepareAccountRunContexts(selectionScopeAccounts.value, snapshot)
    const resourceError = prepared.errors.get(targetAccountId)
    const context = prepared.contexts.get(targetAccountId)
    if (resourceError) throw new Error('账号资源隔离校验失败：' + resourceError)
    if (!context) throw new Error('账号资源配置未能解析。')
    const result = await executeAccountSelection(targetAccountId, true, snapshot, undefined, context)
    notice.value = '账号「' + (accounts.value.find((item) => item.id === targetAccountId)?.name ?? targetAccountId) +
      '」预览完成：已建立 ' + previewCandidatePoolCount.value + ' 个去重候选商品池；来源包含选品广场、热点趋势和联盟榜单。账号设置和路径未变化时，正式批次会复用此池并再次排除已登记商品。来源统计可在下方进度详情中查看。'
    selectionProgress.value = {
      ...selectionProgress.value!, state: 'finished', stage: '候选预览完成',
      message: result.message ?? '候选预览完成', itemIndex: null, itemTotal: null, percent: 100
    }
  } catch (cause) {
    accountStatuses[targetAccountId] = '失败'
    error.value = String(cause instanceof Error ? cause.message : cause)
    const lastProgress = selectionProgress.value
    selectionProgress.value = {
      ...lastProgress!, state: 'failed',
      stage: lastProgress?.stage ? `失败于：${lastProgress.stage}` : '候选预览失败',
      message: error.value,
      stepIndex: lastProgress?.stepIndex ?? null,
      stepTotal: lastProgress?.stepTotal ?? null,
      stepUnit: lastProgress?.stepUnit ?? '',
      itemIndex: lastProgress?.itemIndex ?? null,
      itemTotal: lastProgress?.itemTotal ?? null,
      percent: lastProgress?.percent ?? null
    }
  } finally {
    busy.value = false
  }
}

function normalizedResourcePath(value: string): string {
  return value.trim().replace(/\//g, '\\').replace(/[\\]+$/, '').toLowerCase()
}

function safePathSegment(value: unknown, fallback: string): string {
  const segment = String(value ?? '').trim()
    .replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_')
    .replace(/[. ]+$/g, '')
    .slice(0, 80)
  return segment && segment !== '.' && segment !== '..' ? segment : fallback
}

function defaultAccountDownloadFolderName(accountId: number): string {
  const accountName = accounts.value.find((account) => account.id === accountId)?.name
  return safePathSegment(accountName, `账号-${accountId}`)
}

function stableJson(value: unknown): string {
  if (Array.isArray(value)) return '[' + value.map(stableJson).join(',') + ']'
  if (value && typeof value === 'object') {
    const record = value as Record<string, unknown>
    return '{' + Object.keys(record).sort().map((key) => JSON.stringify(key) + ':' + stableJson(record[key])).join(',') + '}'
  }
  return JSON.stringify(value) ?? 'null'
}

function isSelectionAccountInScope(targetAccountId: number): boolean {
  return accounts.value.some((account) => account.id === targetAccountId)
}

function requireValidCategoryPlan(settings: Record<string, unknown>, accountLabel: string): string {
  const selection = (settings.categorySelection ?? {}) as { level1?: string[]; level2?: string[]; level3?: string[] }
  const tree = Array.isArray(settings.categoryTree) ? settings.categoryTree as CategoryNode[] : []
  const plan = buildSelectionCategoryPlan(selection, tree)
  if (plan.conflicts.length) {
    const plannedPaths = plan.paths.join('；') || '没有可用的末级路径'
    throw new Error(
      `${accountLabel}类目层级配置冲突；按旧展开行为会产生 ${plan.queryCount} 条查询，` +
      `末级路径计划：${plannedPaths}。问题：${plan.conflicts.join('；')}。` +
      '已在本地预检时停止，未调用百应，也未改写账号设置。'
    )
  }
  return plan.catalogLoaded
    ? `${accountLabel} ${plan.queryCount} 条类目查询`
    : `${accountLabel}本地类目目录未加载，无法预估查询数`
}

function settingsForRecoveryCheckpoint(
  settings: Record<string, unknown>,
  checkpoint: SelectionRecoveryAccount,
  accountLabel: string
): Record<string, unknown> {
  // A-104 只读取百应当前可见来源；手动类目模式仅在本机筛选这些候选。
  settings = { ...settings, _visibleSourcesOnly: true }
  const candidates = Array.isArray(checkpoint.candidates) ? checkpoint.candidates : []
  const selectedIndexes = Array.isArray(checkpoint.selectedIndexes) ? checkpoint.selectedIndexes : []
  const completed = Array.isArray(checkpoint.completed) ? checkpoint.completed : []
  const recoveryMode = getSelectionRecoveryMode(
    checkpoint.stage,
    candidates.length > 0 && selectedIndexes.length > 0,
    completed
  )
  if (!recoveryMode.resumeCart && !recoveryMode.resumeAfterCart) return settings
  if (settings._visibleSourcesOnly === true) return settings

  const tree = Array.isArray(settings.categoryTree) ? settings.categoryTree as CategoryNode[] : []
  const resolved = resolveRecoveryCategorySelection(candidates, selectedIndexes, tree)
  if (resolved.selection) {
    const scoped = { ...settings, categorySelection: resolved.selection }
    requireValidCategoryPlan(scoped, accountLabel + '恢复商品来源')
    return scoped
  }

  const savedSelection = (settings.categorySelection ?? {}) as {
    level1?: string[]; level2?: string[]; level3?: string[]
  }
  const savedPlan = buildSelectionCategoryPlan(savedSelection, tree)
  if (!savedPlan.conflicts.length) return settings
  throw new Error(
    accountLabel + '无法按原商品来源安全恢复：' +
    (resolved.error ?? '保存的完整类目计划存在冲突')
  )
}

async function validateRecoveryContexts(batch: SelectionRecoveryBatch): Promise<{
  contexts: Map<number, AccountRunContext>
  errors: Map<number, string>
}> {
  const contexts = new Map<number, AccountRunContext>()
  const errors = new Map<number, string>()
  const stored = (batch.payload.accountContexts ?? {}) as Record<string, AccountRunContext>
  const pending = batch.accounts.filter((item) => item.state !== 'completed')
  for (const item of pending) {
    const context = stored[String(item.accountId)]
    if (!context) {
      errors.set(item.accountId, '恢复批次缺少账号资源快照。')
      continue
    }
    try {
      const savedThresholds = (context.settings?.thresholds ?? {}) as Record<string, unknown>
      if (savedThresholds.commissionRate != null && context.settings?.commissionRateRule !== 'minimum') {
        throw new Error('旧检查点佣金率按上限保存，不能按新最低值规则自动恢复。')
      }
      const profile = await window.api.browser.validateProfilePath({
        profileKey: context.profileKey,
        profilePath: context.profilePath || undefined
      })
      if (!profile.ok || !profile.path) throw new Error(profile.error ?? '浏览器 profile 校验失败')
      if (normalizedResourcePath(profile.path) !== normalizedResourcePath(context.resolvedProfilePath)) {
        throw new Error('浏览器 profile 路径与批次快照不一致')
      }
      const download = await window.api.dir.canonicalizePath(context.downloadPath)
      if (!download.ok || !download.path) throw new Error(download.error ?? '下载路径校验失败')
      if (normalizedResourcePath(download.path) !== normalizedResourcePath(context.downloadPath)) {
        throw new Error('下载路径与批次快照不一致')
      }
      contexts.set(item.accountId, { ...context, resolvedProfilePath: profile.path, downloadPath: download.path })
    } catch (cause) {
      errors.set(item.accountId, String(cause instanceof Error ? cause.message : cause))
    }
  }
  const accountNames = new Map(batch.accounts.map((item) => [item.accountId, item.accountName]))
  const conflicts = findAccountResourcePathConflicts([...contexts].map(([id, context]) => ({
    accountId: id,
    accountName: accountNames.get(id) ?? String(id),
    browserProfilePath: context.resolvedProfilePath,
    downloadPath: context.downloadPath
  })))
  for (const [id, messages] of conflicts) {
    errors.set(id, [errors.get(id), ...messages].filter(Boolean).join('；'))
  }
  return { contexts, errors }
}

async function resolveSavedEffectiveDownloadPath(accountId: number): Promise<string> {
  const saved = await runEngine('selection_settings.py', [
    '--db', DB_PATH, 'get', '--account-id', String(accountId)
  ])
  const settingsRoot = (saved.settings ?? {}) as { account?: Record<string, unknown> }
  const configuredPath = String(settingsRoot.account?.downloadPath ?? '').trim()
  const defaultRoot = (await window.api.dir.getDownloadDir()).replace(/[\\/]+$/, '')
  const rawPath = configuredPath || `${defaultRoot}\\${defaultAccountDownloadFolderName(accountId)}`
  const result = await window.api.dir.canonicalizePath(rawPath)
  if (!result.ok || !result.path) {
    throw new Error(result.error ?? `账号 ${accountId} 的当前下载目录无法解析`)
  }
  return result.path
}

async function loadRecoveryStatus(): Promise<void> {
  const result = await runRecovery(['batch', 'latest'])
  const activeBatch = result.batch as SelectionRecoveryBatch | null
  const recentResult = activeBatch ? null : await runRecovery(['batch', 'recent'])
  const batch = activeBatch ?? (recentResult?.batch as SelectionRecoveryBatch | null)
  recoveryBatch.value = batch
  if (batch) showSavedPoolCheckpoint(batch)
  else candidatePoolProgress.value = null
  if (!selectionProgress.value) batchProgressPhase.value = candidatePoolProgress.value?.status === 'ready' ? 'account' : 'pool'
  restoreSelectionCooldown(batch)
  scheduleSelectionRefill(batch)
  if (!batch || !['in_progress', 'needs_retry'].includes(batch.state)) return
  const stageNames: Record<string, string> = {
    quota_check: '配额校验', candidate_fetch: '获取候选', cart_pending: '加入选品车',
    quota_cart: '记录加车配额', video_pending: '生成详情视频'
  }
  for (const item of batch.accounts) {
    accountStatuses[item.accountId] = item.state === 'completed'
      ? '完成'
      : item.state === 'failed' || item.state === 'needs_retry'
        ? '待恢复（' + (stageNames[item.stage] ?? item.stage ?? '上次任务') + '）'
        : '待恢复'
  }
  const remaining = batch.accounts.filter((item) => item.state !== 'completed').length
  if (remaining) {
    const pool = batch.payload.candidatePool as BatchCandidatePool | undefined
    const lastPoolOutcome = (batch.runLogs ?? []).slice().reverse().find((entry) =>
      entry.code === 'WARNING_CANDIDATE_POOL_TARGET_UNMET')
    const collectorWait = pool?.sourceState?.autoResumeAllowed === false &&
      lastPoolOutcome?.detail.startsWith(COLLECTOR_WAIT_NOTICE) ? lastPoolOutcome.detail : ''
    notice.value = collectorWait ||
      '发现未完成批次：' + remaining + ' 个账号任务已保存在本机。点击“继续选品”将从最近检查点继续。'
  }
}

async function saveCandidateFetchRateLimitCheckpoint(
  batchId: string,
  pendingAccounts: Array<{ accountId: number; accountName: string }>,
  failedAccountId: number,
  reason: string
): Promise<number> {
  const previousLogs = await runRecovery(['batch', 'logs', '--batch-id', batchId])
  const priorRateLimitCount = Array.isArray(previousLogs.runLogs)
    ? previousLogs.runLogs.filter((entry) => {
      const log = entry && typeof entry === 'object' ? entry as Record<string, unknown> : {}
      return Number(log.accountId) === failedAccountId && String(log.code ?? '') === 'BAIYING_RATE_LIMIT'
    }).length
    : 0
  // 百应持续返回 11001 时避免每分钟重复请求。单账号阶梯等待，最高 15 分钟；
  // 次数保存在批次日志里，应用重启后也能延续退避，不影响人工手动恢复。
  const cooldownSeconds = Math.min(15 * 60, 60 * (2 ** Math.min(priorRateLimitCount, 4)))
  const checkpointReason = `客户端自动续选冷却约 ${cooldownSeconds} 秒；${reason}`
  for (const account of pendingAccounts) {
    const isFailedAccount = account.accountId === failedAccountId
    await runRecovery([
      'account', 'update', '--batch-id', batchId, '--account-id', String(account.accountId)
    ], {
      state: isFailedAccount ? 'needs_retry' : 'queued',
      stage: 'candidate_fetch',
      error: isFailedAccount ? checkpointReason : ''
    })
  }
  await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', String(failedAccountId)], {
    stage: '获取候选',
    code: 'BAIYING_RATE_LIMIT',
    message: toUserSelectionMessage(checkpointReason),
    detail: reason
  })
  await runRecovery(['batch', 'update', '--batch-id', batchId, '--state', 'needs_retry'])
  const latest = await runRecovery(['batch', 'latest'])
  recoveryBatch.value = latest.batch as SelectionRecoveryBatch | null
  if (recoveryBatch.value) showSavedPoolCheckpoint(recoveryBatch.value)
  restoreSelectionCooldown(recoveryBatch.value)
  return cooldownSeconds
}

function markSelectionWaitingForBaiyingRetry(cooldownSeconds: number): void {
  error.value = ''
  notice.value = `百应候选暂不可用。批次检查点已保存，约 ${cooldownSeconds} 秒后自动重试；连续失败会逐步延长等待时间。`
  if (!selectionProgress.value) return
  selectionProgress.value = {
    ...selectionProgress.value,
    state: 'finished',
    stage: '等待百应恢复后自动续选',
    message: notice.value,
    itemIndex: null,
    itemTotal: null,
    percent: null
  }
}

function setRecoveryAccountSelected(accountId: number, checked: boolean): void {
  const selected = new Set(recoverySelectedAccountIds.value)
  if (checked) selected.add(accountId)
  else selected.delete(accountId)
  recoverySelectedAccountIds.value = [...selected]
}

function selectAllPendingRecoveryAccounts(): void {
  recoverySelectedAccountIds.value = pendingRecoveryAccounts.value.map((account) => account.accountId)
}

function clearPendingRecoveryAccountSelection(): void {
  recoverySelectedAccountIds.value = []
}

function recoveryAccountStageLabel(account: SelectionRecoveryAccount): string {
  const labels: Record<string, string> = {
    quota_check: '配额校验',
    candidate_fetch: '获取候选',
    cart_pending: '加入选品车',
    quota_cart: '记录加车配额',
    video_pending: '生成详情视频'
  }
  return labels[account.stage] ?? (account.state === 'queued' ? '排队中' : '待恢复')
}

async function abandonStaleBatch(): Promise<void> {
  const batch = recoveryBatch.value
  if (busy.value || scheduledRetryWaiting.value || !batch || batch.state !== 'needs_retry') return
  const pending = batch.accounts.filter((item) => item.state !== 'completed')
  if (batch.accounts.some((item) => item.state === 'in_progress')) {
    error.value = '批次仍有执行中的账号任务，暂不能结束。'
    return
  }
  const pendingNames = pending.map((item) => item.accountName + '（' + (item.stage || item.state) + '）').join('、')
  const accepted = window.confirm(
    '结束待恢复批次 ' + batch.batchId + '？\n\n' +
    '待恢复账号：' + (pendingNames || '无') + '\n\n' +
    '候选、商品结果及配额事件检查点会保留。下次自动选品将从准备新批次的候选池开始。'
  )
  if (!accepted) return

  busy.value = true
  error.value = ''
  try {
    const result = await runRecovery([
      'batch', 'abandon', '--batch-id', batch.batchId,
      '--reason', '用户在选品设置页面确认结束待恢复批次；保留检查点，不标记成功。'
    ])
    const ended = result.batch as SelectionRecoveryBatch
    stopManualPauseAutoResume()
    manualPauseRequested.value = false
    sessionSelectionBatchId = null
    recoveryBatch.value = null
    selectedLocalPoolBatchId.value = null
    selectedLocalPoolCategoryTree.value = null
    candidatePoolProgress.value = null
    selectionProgress.value = null
    for (const item of ended.accounts) {
      if (item.state !== 'completed') accountStatuses[item.accountId] = '已结束（检查点保留）'
    }
    notice.value = '批次 ' + ended.batchId + ' 已结束。下次自动选品将先准备新批次的候选池。'
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
    await loadRecoveryStatus()
  } finally {
    busy.value = false
  }
}

function loginPreflightFingerprint(batchId: string | null, targets: LoginPreflightTarget[]): string {
  const accountProfiles = [...targets]
    .sort((left, right) => left.accountId - right.accountId)
    .map((item) => ({
      id: item.accountId,
      profile: item.resolvedProfilePath ?? item.profilePath ?? '',
      publishOnly: item.publishOnly === true
    }))
  return JSON.stringify({ batchId, accounts: accountProfiles })
}

function decodeLoginPlatformResult(value: unknown, fallback: string): LoginPlatformResult {
  const result = value && typeof value === 'object' ? value as Record<string, unknown> : {}
  const state = result.state
  const allowed: LoginCheckState[] = ['logged_in', 'login_required', 'verification_required', 'unknown']
  return {
    state: allowed.includes(state as LoginCheckState) ? state as LoginCheckState : 'unknown',
    message: typeof result.message === 'string' && result.message.trim() ? result.message : fallback
  }
}

function appendUncheckedLoginTargets(
  results: LoginPreflightAccount[],
  targets: LoginPreflightTarget[],
  startIndex: number,
  reason: string
): void {
  for (const target of targets.slice(startIndex)) {
    results.push({
      ...target,
      baiying: { state: 'unknown', message: reason },
      creatorCenter: { state: 'unknown', message: reason }
    })
  }
}

function isBaiyingNavigationBlocked(account: LoginPreflightAccount): boolean {
  return account.baiying.state === 'unknown' && account.creatorCenter.state === 'logged_in' &&
    toUserSelectionError(account.baiying.message).classification === 'BAIYING_NAVIGATION_BLOCKED'
}

async function checkLoginTargets(
  targets: LoginPreflightTarget[],
  closeAfterAutomation = true,
  recordAttempt?: (result: LoginPreflightAccount, attempt: number, elapsedMs: number) => Promise<void>
): Promise<LoginPreflightAccount[]> {
  const results: LoginPreflightAccount[] = []
  for (const [targetIndex, target] of targets.entries()) {
    reportSelectionProgress(target.accountId, '检查百应与创作者中心登录态', {
      accountIndex: targetIndex + 1,
      accountTotal: targets.length,
      completedAccounts: targetIndex,
      stepIndex: targetIndex,
      stepTotal: targets.length,
      stepUnit: '账号',
      percent: targets.length ? Math.floor(targetIndex * 100 / targets.length) : 0,
      message: `正在检查账号「${target.accountName}」的百应和创作者中心登录状态（${targetIndex + 1}/${targets.length}）。`
    })
    if (target.contextError) {
      const message = '账号浏览器配置无法确认：' + target.contextError
      results.push({
        ...target,
        baiying: { state: 'unknown', message },
        creatorCenter: { state: 'unknown', message }
      })
      appendUncheckedLoginTargets(
        results,
        targets,
        targetIndex + 1,
        `因账号「${target.accountName}」的浏览器配置无法确认，此账号尚未检查。`
      )
      reportSelectionProgress(target.accountId, '等待账号浏览器配置处理', {
        accountIndex: targetIndex + 1,
        accountTotal: targets.length,
        completedAccounts: targetIndex,
        message: `账号「${target.accountName}」的浏览器配置无法确认；已暂停后续账号检查。`
      })
      return results
    }
    const checkOnce = async (): Promise<LoginPreflightAccount> => {
      try {
        const response = await window.api.browser.checkAccountLogins({
          accountId: target.accountId,
          profilePath: target.profilePath,
          closeAfterAutomation,
          publishOnly: target.publishOnly
        })
        if (response.ok !== true) {
          const message = typeof response.error === 'string' ? response.error : '登录状态检查失败，无法确认。'
          return {
            ...target,
            baiying: { state: 'unknown', message },
            creatorCenter: { state: 'unknown', message }
          }
        }
        return {
          ...target,
          baiying: decodeLoginPlatformResult(response.baiying, '百应登录状态无法确认。'),
          creatorCenter: decodeLoginPlatformResult(response.creatorCenter, '创作者中心登录状态无法确认。')
        }
      } catch (cause) {
        const message = '登录状态检查失败：' + String(cause instanceof Error ? cause.message : cause)
        return {
          ...target,
          baiying: { state: 'unknown', message },
          creatorCenter: { state: 'unknown', message }
        }
      }
    }
    let attempt = 0
    const checked = await retryUnconfirmedLoginCheck(
      async () => {
        const started = performance.now()
        const result = await checkOnce()
        attempt += 1
        await recordAttempt?.(result, attempt, Math.round(performance.now() - started))
        return result
      },
      (result) => !isBaiyingNavigationBlocked(result) && isUnconfirmedLoginFalseNegative(result),
      {
        onRetry: () => reportSelectionProgress(target.accountId, '复核登录状态', {
          message: `账号「${target.accountName}」页面已打开但登录工作台尚未识别，正在短暂复查一次。`
        })
      }
    )
    results.push(checked.value)
    reportSelectionProgress(target.accountId, '检查百应与创作者中心登录态', {
      accountIndex: targetIndex + 1,
      accountTotal: targets.length,
      completedAccounts: targetIndex + 1,
      stepIndex: targetIndex + 1,
      stepTotal: targets.length,
      stepUnit: '账号',
      percent: Math.floor((targetIndex + 1) * 100 / targets.length),
      message: `账号「${target.accountName}」登录状态检查完成（${targetIndex + 1}/${targets.length}）。`
    })
    if (!loginTargetsPassed([checked.value]) && !isBaiyingNavigationBlocked(checked.value)) {
      appendUncheckedLoginTargets(
        results,
        targets,
        targetIndex + 1,
        `因账号「${target.accountName}」需要登录或验证，此账号尚未检查。`
      )
      reportSelectionProgress(target.accountId, '等待账号登录或验证', {
        accountIndex: targetIndex + 1,
        accountTotal: targets.length,
        completedAccounts: targetIndex,
        message: `账号「${target.accountName}」需要登录或验证；已暂停检查后续账号，窗口保留供处理。`
      })
      return results
    }
  }
  return results
}

interface AccountSwitchFailure {
  classification: 'ACCOUNT_SWITCH_CAPTCHA' | 'ACCOUNT_SWITCH_LOGIN' | 'ACCOUNT_SWITCH_DISCONNECT' |
    'SEARCHBOX_ZERO_EXHAUSTED' | 'SEARCHBOX_CONTROL_EXHAUSTED' | 'BAIYING_NAVIGATION_BLOCKED' |
    'ACCOUNT_LOGIN_STATE_UNCONFIRMED' | 'ACCOUNT_PERMISSION'
  manualAction?: AccountManualAction
  reason: string
  message: string
  detail: string
  stage: string
}

function createAccountSwitchFailure(
  account: Pick<AccountRow, 'id' | 'name'>,
  cause: unknown,
  classification: AccountSwitchFailure['classification'] | 'LOGIN_OR_PAGE_STATE_UNCONFIRMED'
): AccountSwitchFailure {
  const detail = cause instanceof Error ? cause.message : String(cause)
  const manualAction = accountManualAction(detail, classification === 'ACCOUNT_PERMISSION')
  const normalizedClassification: AccountSwitchFailure['classification'] =
    classification === 'LOGIN_OR_PAGE_STATE_UNCONFIRMED' || (classification === 'ACCOUNT_SWITCH_LOGIN' && !manualAction)
      ? 'ACCOUNT_LOGIN_STATE_UNCONFIRMED' : classification
  const userMessage = normalizedClassification === 'ACCOUNT_LOGIN_STATE_UNCONFIRMED'
    ? '登录状态暂时无法确认，已保存进度并继续其他账号。'
    : toUserSelectionMessage({ classification: normalizedClassification, message: detail })
  return {
    classification: normalizedClassification,
    manualAction,
    reason: `${normalizedClassification}：账号「${account.name}」${userMessage}`,
    message: `账号「${account.name}」${userMessage}`,
    detail,
    stage: normalizedClassification === 'SEARCHBOX_ZERO_EXHAUSTED' || normalizedClassification === 'SEARCHBOX_CONTROL_EXHAUSTED'
      ? '百应选品搜索框恢复'
      : normalizedClassification === 'BAIYING_NAVIGATION_BLOCKED'
        ? '百应选品广场导航'
        : normalizedClassification === 'ACCOUNT_SWITCH_CAPTCHA'
          ? '账号安全验证检查'
          : normalizedClassification === 'ACCOUNT_SWITCH_DISCONNECT'
            ? '账号浏览器连接检查'
            : '账号登录状态检查'
  }
}

function getAccountSwitchFailure(result: LoginPreflightAccount[]): AccountSwitchFailure | null {
  const account = result[0]
  if (!account || loginTargetsPassed(result)) return null
  if (isBaiyingNavigationBlocked(account)) {
    const failure = createAccountSwitchFailure({ id: account.accountId, name: account.accountName },
      account.baiying.message, 'BAIYING_NAVIGATION_BLOCKED')
    if (/选品车.*(?:查询控件|搜索框)未就绪/.test(account.baiying.message)) {
      const message = `账号「${account.accountName}」选品车查询控件暂未就绪，已保留检查点并继续其他账号。`
      return { ...failure, message, reason: 'BAIYING_NAVIGATION_BLOCKED：' + message, stage: '选品车控件预检' }
    }
    return failure
  }
  const platforms = [
    { name: '百应', ...account.baiying },
    { name: '创作者中心', ...account.creatorCenter }
  ].filter((item) => item.state !== 'logged_in')
  const detail = platforms.map((item) => item.name + '：' + item.message).join('；')
  const messageText = detail || '无法确认该账号的平台页面和登录状态。'
  const hasVerification = platforms.some((item) => item.state === 'verification_required')
  const hasLoginRequired = platforms.some((item) => item.state === 'login_required')
  const messageClassification = toUserSelectionError(messageText).classification
  // 频控仍由候选读取阶段的卡②检查点处理，不能误当登录失效换号。
  if (isBaiyingCooldownClassification(messageClassification)) return null
  const manualAction: AccountManualAction | undefined = hasVerification ? 'verification'
    : hasLoginRequired ? 'login' : accountManualAction(messageText, true)
  const classification: AccountSwitchFailure['classification'] = manualAction === 'verification'
    ? 'ACCOUNT_SWITCH_CAPTCHA'
    : manualAction === 'login' ? 'ACCOUNT_SWITCH_LOGIN'
      : manualAction === 'permission' ? 'ACCOUNT_PERMISSION'
      : messageClassification === 'ACCOUNT_SWITCH_DISCONNECT'
        ? 'ACCOUNT_SWITCH_DISCONNECT'
      : 'ACCOUNT_LOGIN_STATE_UNCONFIRMED'
  const message = classification === 'ACCOUNT_LOGIN_STATE_UNCONFIRMED'
    ? '登录状态暂时无法确认，已保存进度并继续其他账号。'
    : toUserSelectionMessage({ classification, message: messageText })
  return {
    classification,
    manualAction,
    reason: `${classification}：账号「${account.accountName}」${message}`,
    message: `账号「${account.accountName}」${message}`,
    detail: messageText,
    stage: classification === 'ACCOUNT_SWITCH_CAPTCHA'
      ? '账号安全验证检查'
      : classification === 'ACCOUNT_SWITCH_DISCONNECT'
        ? '账号浏览器连接检查'
        : '账号登录状态检查'
  }
}

async function collectAccountSwitchFailures(
  targets: LoginPreflightTarget[],
  batchId: string | null,
  closeAfterAutomation = true,
  batchAlreadyCreated = false,
  recordAttempt?: Parameters<typeof checkLoginTargets>[2]
): Promise<Map<number, AccountSwitchFailure>> {
  const fingerprint = loginPreflightFingerprint(batchId, targets)
  if (verifiedLoginPreflight?.fingerprint === fingerprint && verifiedLoginPreflight.expiresAt > Date.now()) {
    verifiedLoginPreflight = null
    return new Map()
  }
  verifiedLoginPreflight = null
  const results = await checkLoginTargets(targets, closeAfterAutomation, recordAttempt)
  const unconfirmedLogins = results.filter((item) => !isBaiyingNavigationBlocked(item) && isUnconfirmedLoginFalseNegative(item))
  if (unconfirmedLogins.length) {
    loginPreflight.value = {
      batchId,
      accounts: results,
      checking: false
    }
    const unconfirmed = unconfirmedLogins.map((item) => item.accountName).join('、')
    if (selectionProgress.value) {
      selectionProgress.value = {
        ...selectionProgress.value,
        state: 'finished',
        stage: '等待确认账号登录状态',
        message: batchAlreadyCreated
          ? `账号「${unconfirmed}」的登录状态暂时无法确认；保存当前进度后继续其他账号。`
          : `账号「${unconfirmed}」页面已打开但工作台未能确认；请在账号专属浏览器核实后重新检查或手动确认。尚未创建或修改批次。`,
        percent: null
      }
    }
    return new Map()
  }
  const failures = new Map<number, AccountSwitchFailure>()
  for (const result of results) {
    const failure = getAccountSwitchFailure([result])
    if (failure) failures.set(result.accountId, failure)
  }
  const manualFailures = results.filter((item) => {
    const failure = failures.get(item.accountId)
    return failure && failure.classification !== 'BAIYING_NAVIGATION_BLOCKED'
  })
  if (manualFailures.length) {
    loginPreflight.value = {
      batchId,
      accounts: results,
      checking: false
    }
    const blockedAccounts = manualFailures.map((item) => item.accountName).join('、')
    if (selectionProgress.value) {
      selectionProgress.value = {
        ...selectionProgress.value,
        state: 'finished',
        stage: '等待账号登录或验证',
        message: batchAlreadyCreated
          ? `账号「${blockedAccounts}」本轮无法执行；保存当前进度后继续其他账号。`
          : `账号「${blockedAccounts}」的百应或创作者中心需要登录/验证；尚未创建或修改批次。请先处理后重新检查。`,
        percent: null
      }
    }
    return new Map()
  }
  return failures
}

function reconnectLoginCheckNeeded(result: LoginPreflightAccount | undefined, failure?: AccountSwitchFailure): boolean {
  if (!result || failure?.classification !== 'ACCOUNT_SWITCH_DISCONNECT') return false
  return [result.baiying, result.creatorCenter].every((platform) =>
    platform.state !== 'login_required' && platform.state !== 'verification_required'
  )
}

function loginTargetsPassed(results: LoginPreflightAccount[]): boolean {
  return results.length > 0 && results.every((item) =>
    item.baiying.state === 'logged_in' && item.creatorCenter.state === 'logged_in'
  )
}

function loginPreflightReady(results: LoginPreflightAccount[]): boolean {
  return results.length > 0 && results.every((item) =>
    (item.baiying.state === 'logged_in' || (item.baiying.state === 'unknown' && item.manualBaiyingConfirmed === true)) &&
    (item.creatorCenter.state === 'logged_in' || (item.creatorCenter.state === 'unknown' && item.manualCreatorCenterConfirmed === true))
  )
}

function loginStateLabel(state: LoginCheckState): string {
  if (state === 'logged_in') return '已确认登录'
  if (state === 'login_required') return '需要登录'
  if (state === 'verification_required') return '需要人工验证'
  if (state === 'checking') return '检查中'
  return '无法确认'
}

async function recheckSelectionLogins(): Promise<void> {
  const current = loginPreflight.value
  if (!current || current.checking) return
  current.checking = true
  if (selectionProgress.value) {
    selectionProgress.value = {
      ...selectionProgress.value,
      state: 'running',
      stage: '重新检查平台登录态',
      message: '正在检查所选账号的百应和创作者中心。',
      percent: null
    }
  }
  const targets = current.accounts.map(({ accountId, accountName, profilePath, resolvedProfilePath, contextError, publishOnly }) => ({
    accountId, accountName, profilePath, resolvedProfilePath, contextError, publishOnly
  }))
  try {
    const results = await checkLoginTargets(targets)
    loginPreflight.value = { ...current, accounts: results, checking: false }
    if (loginTargetsPassed(results)) {
      verifiedLoginPreflight = {
        fingerprint: loginPreflightFingerprint(current.batchId, targets),
        expiresAt: Date.now() + 5 * 60_000
      }
      if (selectionProgress.value) {
        selectionProgress.value = {
          ...selectionProgress.value,
          state: 'finished',
          stage: '登录检查完成',
          message: '所选账号的百应和创作者中心均已确认登录。',
          percent: 100
        }
      }
      notice.value = current.batchId
        ? '当前账号的百应和创作者中心均已确认登录。点击「继续选品」后会从该账号继续，其他账号仍按顺序等待。'
        : '所选账号的百应和创作者中心均已确认登录。请点击「继续选品」重新开始；客户端会再次展示账号范围确认。'
    } else if (selectionProgress.value) {
      selectionProgress.value = {
        ...selectionProgress.value,
        state: 'finished',
        stage: '登录检查未通过',
        message: '仍有账号未确认完成两站登录；本次不会创建或修改选品批次。',
        percent: null
      }
    }
  } catch (cause) {
    loginPreflight.value = { ...current, checking: false }
    if (selectionProgress.value) {
      selectionProgress.value = {
        ...selectionProgress.value,
        state: 'failed',
        stage: '登录检查失败',
        message: '重新检查过程中发生错误。',
        percent: null
      }
    }
    error.value = '重新检查登录状态失败：' + String(cause instanceof Error ? cause.message : cause)
  }
}

async function openPreflightLogin(
  account: Pick<LoginPreflightAccount, 'accountId' | 'accountName' | 'profilePath'>,
  platform: 'baiying' | 'creatorCenter'
): Promise<void> {
  const key = `${account.accountId}:${platform}`
  if (openingLoginTarget.value) return
  openingLoginTarget.value = key
  try {
    const result = platform === 'baiying'
      ? await window.api.account.openJingxuan(account.accountId, account.profilePath)
      : await window.api.browser.openDouyinCreator({ accountId: account.accountId, profilePath: account.profilePath })
    if (result.ok !== true) throw new Error(typeof result.error === 'string' ? result.error : '无法打开登录页面')
    notice.value = `已打开账号「${account.accountName}」的${platform === 'baiying' ? '百应' : '抖音创作者中心'}页面；完成登录后返回此处重新检查。`
  } catch (cause) {
    error.value = `打开账号「${account.accountName}」登录页面失败：${String(cause instanceof Error ? cause.message : cause)}`
  } finally {
    openingLoginTarget.value = null
  }
}

function openSelectionManualAccount(account: { accountId: number; accountName: string }, platform: 'baiying' | 'creatorCenter'): void {
  if (busy.value) return
  const contexts = recoveryBatch.value?.payload.accountContexts as Record<string, AccountRunContext> | undefined
  void openPreflightLogin({ ...account, profilePath: contexts?.[String(account.accountId)]?.profilePath }, platform)
}

function continueAfterLoginPreflight(): void {
  const current = loginPreflight.value
  if (!current || current.checking || !loginPreflightReady(current.accounts)) return
  const targets = current.accounts.map(({ accountId, accountName, profilePath, resolvedProfilePath, contextError, publishOnly }) => ({
    accountId, accountName, profilePath, resolvedProfilePath, contextError, publishOnly
  }))
  // 自动检测通过或用户逐个平台确认后，只跳过本次重启选品流程中的自动检查。
  verifiedLoginPreflight = {
    fingerprint: loginPreflightFingerprint(current.batchId, targets),
    expiresAt: Date.now() + 2 * 60_000
  }
  loginPreflight.value = null
  void startSelection(true)
}

function toggleManualLoginConfirmation(account: LoginPreflightAccount, platform: 'baiying' | 'creatorCenter'): void {
  if (!loginPreflight.value || loginPreflight.value.checking) return
  const platformState = platform === 'baiying' ? account.baiying.state : account.creatorCenter.state
  if (platformState !== 'unknown') {
    error.value = '检测结果为需要登录或人工验证时，必须先在专属浏览器完成处理并重新检查，不能手动跳过。'
    return
  }
  if (account.contextError || !(account.resolvedProfilePath || account.profilePath)) {
    error.value = `账号「${account.accountName}」的专属浏览器配置无法确认，不能跳过登录检测。`
    return
  }
  if (platform === 'baiying') {
    account.manualBaiyingConfirmed = !account.manualBaiyingConfirmed
  } else {
    account.manualCreatorCenterConfirmed = !account.manualCreatorCenterConfirmed
  }
  verifiedLoginPreflight = null
  error.value = ''
}

async function runSelectionBatch(): Promise<void> {
  const userInitiated = selectionStartUserInitiated
  const preparePoolOnly = selectionWorkflowMode.value === 'pool'
  const requestedAutoResumeBatchId = automaticResumeBatchId
  const requestedAutoResumeAccountId = automaticResumeAccountId
  const requestedPoolResumeBatchId = automaticPoolResumeBatchId
  const requestedRefillBatchId = automaticRefillBatchId
  const requestedRefillAccountId = automaticRefillAccountId
  const refillBatch = recoveryBatch.value
  const requestedRefillDeadline = refillBatch && requestedRefillBatchId === refillBatch.batchId
    ? refillBatch.accounts.find((item) => item.accountId === requestedRefillAccountId)?.sourcePoolState?.refillRetryAt
    : undefined
  automaticResumeBatchId = null
  automaticResumeAccountId = null
  automaticPoolResumeBatchId = null
  automaticRefillBatchId = null
  automaticRefillAccountId = null
  if (busy.value) {
    const intent = cooldownAutoResumeIntent.value
    if (requestedAutoResumeBatchId && intent?.batchId === requestedAutoResumeBatchId &&
      intent.accountId === requestedAutoResumeAccountId && intent.phase === 'starting') {
      cooldownAutoResumeIntent.value = { ...intent, phase: 'pending' }
      traceSelectionCooldown('renderer_auto_resume_deferred', requestedAutoResumeBatchId, {
        accountId: requestedAutoResumeAccountId, reason: 'busy_at_batch_entry'
      })
    }
    return
  }
  clearCandidatePoolResumeTimer()
  if (!requestedAutoResumeBatchId && !requestedPoolResumeBatchId && !requestedRefillBatchId &&
      !ensureAccountPathsSaved()) return
  clearSelectionRefillTimer()
  if ((requestedAutoResumeBatchId || requestedPoolResumeBatchId || requestedRefillBatchId) &&
      accountPathsHaveUnsavedChanges.value) {
    traceSelectionCooldown('automatic_recovery_unsaved_path_drift_ignored',
      requestedAutoResumeBatchId || requestedPoolResumeBatchId || requestedRefillBatchId!, {
      source: 'selection_settings_database', accountId: requestedAutoResumeAccountId
    })
  }
  busy.value = true
  activeSelectionRunBatchId.value = null
  liveAccountCheckpoints.value = {}
  liveCartReceipts.value = {}
  error.value = ''
  notice.value = ''
  runLogWarning.value = ''
  candidatePoolProgress.value = null
  batchProgressPhase.value = 'pool'
  selectionProgress.value = {
    state: 'running', mode: 'batch', accountId: null, accountName: '',
    accountIndex: 0, accountTotal: 0, completedAccounts: 0,
    stage: '准备选品批次', message: '读取启用账号和待恢复检查点',
    itemIndex: null, itemTotal: null, percent: null
  }
  let refillAccountStarted = false
  let refillFailure = ''
  let refillScheduleConfirmed = true
  try {
    // 每次创建或恢复正式批次前都从数据库刷新账号，避免沿用组件挂载时的旧范围。
    await loadAccounts()
    const latestResult = await runRecovery(['batch', 'latest'])
    let batch = latestResult.batch as SelectionRecoveryBatch | null
    if (batch && batchIsManuallyPaused(batch)) {
      recoveryBatch.value = batch
      notice.value = '本批次已由用户手动暂停；只有点击“继续选品”才会恢复。'
      selectionProgress.value = {
        ...selectionProgress.value!, state: 'finished', stage: '手动暂停中',
        message: notice.value, percent: null
      }
      return
    }
    const publishRecoveryBlock = freshPublishRecoveryBlock(batch)
    if (!userInitiated && publishRecoveryBlock) {
      recoveryBatch.value = batch
      error.value = publishRecoveryBlock
      selectionProgress.value = {
        ...selectionProgress.value!, state: 'finished', stage: '发布检查点待核查', message: publishRecoveryBlock, percent: null
      }
      return
    }
    if (batch) {
      activeSelectionRunBatchId.value = batch.batchId
      if (await pauseBatchAtSafeBoundary(batch.batchId, '手动暂停于批次准备阶段')) return
    }
    if (requestedRefillBatchId) {
      const dueAccount = batch?.accounts.find((item) => item.accountId === requestedRefillAccountId)
      const retryAt = Date.parse(dueAccount?.sourcePoolState?.refillRetryAt ?? '')
      if (!batch || batch.batchId !== requestedRefillBatchId || batch.state !== 'needs_retry' ||
          dueAccount?.state !== 'needs_retry' || dueAccount.sourcePoolState?.refillRetryAt !== requestedRefillDeadline ||
          !Number.isFinite(retryAt) || retryAt > Date.now()) {
        notice.value = '补齐轮检查点或等待时间已变化，本次没有发起平台请求。'
        return
      }
      recoveryBatch.value = batch
    }
    if (requestedAutoResumeBatchId) {
      const limitedAccount = batch?.accounts.find((item) =>
        item.accountId === requestedAutoResumeAccountId && item.state === 'needs_retry' &&
        isBaiyingCooldownClassification(toUserSelectionError(item.error).classification)
      )
      const activeIntent = cooldownAutoResumeIntent.value
      const matchingIntent = Boolean(batch && activeIntent &&
        activeIntent.batchId === requestedAutoResumeBatchId && activeIntent.batchId === batch.batchId &&
        activeIntent.accountId === requestedAutoResumeAccountId && activeIntent.phase === 'starting')
      const pendingTarget = batch?.accounts.find((item) =>
        item.accountId === requestedAutoResumeAccountId && item.state !== 'completed'
      )
      const checkpointStillResumable = Boolean(batch && batch.state === 'needs_retry' && limitedAccount)
      const inFlightCheckpointStillResumable = Boolean(matchingIntent && pendingTarget)
      if (!batch || batch.batchId !== requestedAutoResumeBatchId ||
        (!checkpointStillResumable && !inFlightCheckpointStillResumable)) {
        traceSelectionCooldown('renderer_auto_resume_checkpoint_rejected', requestedAutoResumeBatchId, {
          currentBatchId: batch?.batchId ?? null, batchState: batch?.state ?? null,
          accountId: requestedAutoResumeAccountId, targetState: pendingTarget?.state ?? null,
          matchingIntent, checkpointStillResumable, inFlightCheckpointStillResumable
        })
        cooldownAutoResumeIntent.value = null
        autoResumeAccountId.value = null
        acknowledgeSelectionCooldownEvent({
          batchId: requestedAutoResumeBatchId,
          deadline: activeIntent?.deadline ?? selectionCooldownDeadline ?? Date.now()
        })
        notice.value = '冷却结束，但原限流检查点已变化或不再待恢复；未启动新批次，请检查当前批次后再继续。'
        selectionProgress.value = {
          ...selectionProgress.value!, state: 'finished', stage: '自动恢复检查点已变化',
          message: notice.value, percent: null
        }
        return
      }
      recoveryBatch.value = batch
    }
    if (requestedPoolResumeBatchId) {
      const pool = batch?.payload.candidatePool as BatchCandidatePool | undefined
      const preparedPoolHandoff = selectionWorkflowMode.value === 'selection' && pool?.status === 'ready' &&
        pool.target > 0 && pool.sourceState.autoResumeAllowed !== false &&
        candidatePoolRateLimitDeadline(pool) <= Date.now() && eligibleBatchPoolRows(pool).length >= pool.target
      if (!batch || batch.batchId !== requestedPoolResumeBatchId || batch.state !== 'needs_retry' ||
          batchIsManuallyPaused(batch) || !pool ||
          (pool.status !== 'collecting' && !hasStaleReadyPoolAccount(batch, pool) && !preparedPoolHandoff)) {
        notice.value = '候选池自动续采检查点已变化，未启动其他批次。'
        return
      }
      recoveryBatch.value = batch
    }
    const resumingExistingBatch = Boolean(batch)
    let snapshot: Record<string, unknown>
    let reviewedAccountId: number | null
    let reviewedProducts: Set<string> | undefined
    let contexts: Map<number, AccountRunContext>
    let contextErrors = new Map<number, string>()
    let preparedCandidatePlans: Record<string, AccountCandidatePlan> = {}
    let recoveryAccountIds: Set<number> | null = null
    const accountSwitchFailures = new Map<number, AccountSwitchFailure>()

    if (batch) {
      const enabledAccounts = accounts.value
        .filter((item) => item.status === 'active')
        .sort((left, right) => left.id - right.id)
      const batchAccountIds = batch.accounts.map((item) => item.accountId).sort((left, right) => left - right)
      const enabledAccountIds = enabledAccounts.map((item) => item.id)
      const sameScope = batchAccountIds.length === enabledAccountIds.length &&
        batchAccountIds.every((id, index) => id === enabledAccountIds[index])
      if (!sameScope) {
        const batchScope = batch.accounts.map((item) => `${item.accountName}（ID ${item.accountId}）`).join('、') || '无'
        const enabledScope = enabledAccounts.map((item) => `${item.name}（ID ${item.id}）`).join('、') || '无'
        throw new Error(
          `待恢复批次账号范围与数据库当前启用账号不一致；为避免漏跑或扩跑，本次没有修改或恢复批次。` +
          `\n批次范围：${batchScope}\n当前启用：${enabledScope}`
        )
      }
      const pendingAccounts = batch.accounts.filter((item) => item.state !== 'completed')
      const selectedIds = requestedRefillBatchId === batch.batchId && requestedRefillAccountId !== null
        ? new Set([requestedRefillAccountId, ...pendingAccounts
          .filter((item) => item.state === 'queued' && !item.sourcePoolState?.firstSelectionPassFinished)
          .map((item) => item.accountId)])
        : recoverySelectionBatchId.value === batch.batchId
          ? new Set(recoverySelectedAccountIds.value)
          : new Set(pendingAccounts.map((item) => item.accountId))
      const isAutomaticRecovery = requestedAutoResumeBatchId === batch.batchId ||
        requestedPoolResumeBatchId === batch.batchId || requestedRefillBatchId === batch.batchId
      const selectedPendingAccounts = filterPendingRecoveryAccounts(batch.accounts, selectedIds)
        .filter((account) => !isAutomaticRecovery || !requiresManualAccountRecovery(account))
        .filter((account) => userInitiated || requestedRefillAccountId === account.accountId ||
          toUserSelectionError(account.error).classification !== 'BAIYING_NAVIGATION_BLOCKED')
      if (!selectedPendingAccounts.length) {
        throw new Error('请至少勾选一个待恢复账号；未勾选的账号会保留原检查点。')
      }
      if (requestedAutoResumeBatchId === batch.batchId &&
          !selectedPendingAccounts.some((item) => item.accountId === requestedAutoResumeAccountId)) {
        notice.value = '冷却结束，但限流账号未包含在恢复范围内；请确认待恢复账号后继续。'
        selectionProgress.value = {
          ...selectionProgress.value!, state: 'finished', stage: '自动恢复范围已变化',
          message: notice.value, percent: null
        }
        return
      }
      recoveryAccountIds = new Set(selectedPendingAccounts.map((item) => item.accountId))

      const refreshableStage = !requestedPoolResumeBatchId && !requestedRefillBatchId &&
        !hasStartedSelectionConsumer(batch) && pendingAccounts.every((item) =>
        ['', 'queued', 'quota_check', 'candidate_fetch'].includes(item.stage) &&
        !(item.candidates?.length) && !(item.selectedIndexes?.length) && !(item.completed?.length)
      )
      let refreshableUpdate: {
        settingsChanged: boolean
        settingsDiff: {
          snapshotChanged: boolean
          changedContextAccountIds: number[]
          changedContextFields: Array<{ accountId: number; fields: string[] }>
        }
        currentSnapshot: Record<string, unknown>
        freshContexts: Record<string, AccountRunContext>
      } | null = null
      if (refreshableStage) {
        if (isAutomaticRecovery) {
          // 自动续跑只使用数据库里已保存的设置，忽略页面上尚未保存的编辑漂移。
          await loadGlobal()
          traceSelectionCooldown('automatic_recovery_saved_settings_loaded', batch.batchId, {
            source: 'selection_settings_database',
            pendingAccountIds: pendingAccounts.map((item) => item.accountId)
          })
        }
        const previousSnapshot = batch.payload.settingsSnapshot as Record<string, unknown> | undefined
        const currentSnapshot = JSON.parse(JSON.stringify(global)) as Record<string, unknown>
        if (previousSnapshot?.sourceScopedFilters === true) currentSnapshot.sourceScopedFilters = true
        if (previousSnapshot?.candidateListVerificationPercent === CANDIDATE_LIST_VERIFICATION_PERCENT) {
          currentSnapshot.candidateListVerificationPercent = CANDIDATE_LIST_VERIFICATION_PERCENT
        }
        if (previousSnapshot?.candidateCollectorShareLimit !== undefined) {
          currentSnapshot.candidateCollectorShareLimit = previousSnapshot.candidateCollectorShareLimit
        } else {
          delete currentSnapshot.candidateCollectorShareLimit
        }
        if (previousSnapshot?.candidateCollectorSequentialQuota === true) {
          currentSnapshot.candidateCollectorSequentialQuota = true
        }
        if (previousSnapshot?.candidateCollectorSourceShares === true) {
          currentSnapshot.candidateCollectorSourceShares = true
        }
        const savedPool = batch.payload.candidatePool as BatchCandidatePool | undefined
        // 已入池商品按原目录核验。全局目录更新不应改变同一候选池的类目归属。
        if (previousSnapshot && (savedPool?.rows?.length || savedPool?.revalidationRows?.length)) {
          if (Object.prototype.hasOwnProperty.call(previousSnapshot, 'categoryTree')) {
            currentSnapshot.categoryTree = previousSnapshot.categoryTree
          } else {
            delete currentSnapshot.categoryTree
          }
        }
        const pendingIds = new Set(pendingAccounts.map((item) => item.accountId))
        const pendingRows = accounts.value.filter((item) => pendingIds.has(item.id))
        const prepared = await prepareAccountRunContexts(pendingRows, currentSnapshot)
        const freshContexts: Record<string, AccountRunContext> = {
          ...((batch.payload.accountContexts ?? {}) as Record<string, AccountRunContext>)
        }
        for (const item of pendingAccounts) {
          const reason = prepared.errors.get(item.accountId)
          if (reason) throw new Error('恢复账号「' + item.accountName + '」的资源校验失败：' + reason)
          const fresh = prepared.contexts.get(item.accountId)
          if (!fresh) throw new Error('恢复账号「' + item.accountName + '」未能生成当前设置快照。')
          freshContexts[String(item.accountId)] = fresh
        }
        const previousContexts = (batch.payload.accountContexts ?? {}) as Record<string, AccountRunContext>
        const settingsDiff = compareRecoverySettings(
          previousSnapshot,
          currentSnapshot,
          previousContexts as Record<string, unknown>,
          freshContexts as Record<string, unknown>,
          pendingAccounts.map((item) => item.accountId)
        )
        refreshableUpdate = {
          settingsChanged: settingsDiff.changed,
          settingsDiff,
          currentSnapshot,
          freshContexts
        }
      }

      const currentById = new Map(enabledAccounts.map((item) => [item.id, item]))
      const selectedSummary = selectedPendingAccounts.map((item) =>
        `${currentById.get(item.accountId)?.name ?? item.accountName}（ID ${item.accountId}）`
      ).join('、')
      const preservedSummary = pendingAccounts.filter((item) => !recoveryAccountIds?.has(item.accountId)).map((item) =>
        `${currentById.get(item.accountId)?.name ?? item.accountName}（ID ${item.accountId}）`
      ).join('、')
      const savedAccountContexts = (batch.payload.accountContexts ?? {}) as Record<string, AccountRunContext>
      const recoveryContexts = refreshableUpdate?.settingsChanged
        ? refreshableUpdate.freshContexts
        : { ...savedAccountContexts }
      const recoveryDownloadPathUpdates: Record<string, string> = {}
      for (const item of selectedPendingAccounts) {
        const currentPath = await resolveSavedEffectiveDownloadPath(item.accountId)
        const savedPath = recoveryContexts[String(item.accountId)]?.downloadPath ?? ''
        if (savedPath && normalizedResourcePath(savedPath) !== normalizedResourcePath(currentPath)) {
          recoveryDownloadPathUpdates[String(item.accountId)] = currentPath
          const savedContext = recoveryContexts[String(item.accountId)]
          if (savedContext) recoveryContexts[String(item.accountId)] = { ...savedContext, downloadPath: currentPath }
        }
      }
      if (refreshableUpdate?.settingsChanged) {
        traceSelectionCooldown(
          isAutomaticRecovery ? 'settings_changed_auto_continue' : 'manual_recovery_settings_changed',
          batch.batchId,
          {
            source: 'selection_settings_database',
            usesCurrentSavedSettings: true,
            settingsSnapshotChanged: refreshableUpdate.settingsDiff.snapshotChanged,
            changedContextAccountIds: refreshableUpdate.settingsDiff.changedContextAccountIds,
            changedContextFields: refreshableUpdate.settingsDiff.changedContextFields
          }
        )
      }

      const outOfScope = selectedPendingAccounts.filter((item) => !isSelectionAccountInScope(item.accountId))
      if (outOfScope.length) {
        throw new Error(
          '所选待恢复账号已不在当前数据库账号范围内（' + outOfScope.map((item) => item.accountName).join('、') +
          '）；本次没有恢复或修改批次。'
        )
      }
      if (Object.keys(recoveryDownloadPathUpdates).length) {
        const updated = await runRecovery([
          'batch', 'update-download-paths', '--batch-id', batch.batchId
        ], { downloadPaths: recoveryDownloadPathUpdates })
        batch = requireRecoveryBatchResult(updated, batch.batchId)
        recoveryBatch.value = batch
        notice.value = '已将所选待恢复账号的详情图补采和新视频输出目录更新为当前设置；已有素材文件保留原位。'
      }
      if (refreshableUpdate?.settingsChanged) {
        const payload = {
          ...batch.payload,
          settingsSnapshot: refreshableUpdate.currentSnapshot,
          accountContexts: refreshableUpdate.freshContexts,
          reviewedAccountId: null,
          reviewedProductIds: null,
          candidatePlan: {}
        }
        const refreshed = await runRecovery([
          'batch', 'refresh-candidates', '--batch-id', batch.batchId
        ], payload)
        batch = requireRecoveryBatchResult(refreshed, batch.batchId)
        recoveryBatch.value = batch
        showSavedPoolCheckpoint(batch)
        previewCandidatePool.value = null
        previewCandidatePoolCount.value = 0
        notice.value = '上次失败发生在候选查询，尚未加车；已按当前设置刷新检查点。账号浏览器会在轮到该账号时再打开。'
      }
      snapshot = batch.payload.settingsSnapshot as Record<string, unknown>
      if (!snapshot || typeof snapshot !== 'object') throw new Error('恢复批次缺少设置快照，任务已保留。')
      const savedThresholds = (snapshot.thresholds ?? {}) as Record<string, unknown>
      if (savedThresholds.commissionRate != null && snapshot.commissionRateRule !== 'minimum') {
        throw new Error('旧批次佣金率按上限保存，不能按新最低值规则自动恢复；检查点已保留。')
      }
      const currentPersistedResult = await runEngine('selection_settings.py', ['--db', DB_PATH, 'get'])
      const currentPersistedSettings = (currentPersistedResult.settings ?? {}) as Record<string, unknown>
      validateCommissionRange(
        commissionBounds(currentPersistedSettings)[0],
        commissionBounds(currentPersistedSettings)[1],
        '当前已保存设置'
      )
      if (!commissionBoundsEqual(snapshot, currentPersistedSettings)) {
        const [oldMin, oldMax] = commissionBounds(snapshot)
        const [currentMin, currentMax] = commissionBounds(currentPersistedSettings)
        throw new Error(
          `旧批次佣金快照为 ${oldMin ?? '不限'}%–${oldMax ?? '不限'}%，` +
          `当前已保存设置为 ${currentMin ?? '不限'}%–${currentMax ?? '不限'}%；` +
          '为避免新旧佣金规则混用，未恢复旧批次，请新建批次。'
        )
      }
      reviewedAccountId = typeof batch.payload.reviewedAccountId === 'number' ? batch.payload.reviewedAccountId : null
      const reviewedIds = batch.payload.reviewedProductIds
      reviewedProducts = Array.isArray(reviewedIds) ? new Set(reviewedIds.map(String)) : undefined
      const validated = await validateRecoveryContexts(batch)
      contexts = validated.contexts
      contextErrors = validated.errors
      for (const item of selectedPendingAccounts) {
        const context = contexts.get(item.accountId)
        if (context && !contextErrors.has(item.accountId)) {
          const account = accounts.value.find((row) => row.id === item.accountId)
          const label = '恢复账号「' + (account?.name ?? item.accountName) + '」'
          settingsForRecoveryCheckpoint(context.settings, item, label)
        }
      }
      notice.value = '正在恢复批次 ' + batch.batchId + '；本次执行 ' + selectedSummary +
        (preservedSummary ? '；未勾选的 ' + preservedSummary + ' 保持原检查点。' : '；已完成账号会跳过。')
    } else {
      const enabled = accounts.value.filter((account) =>
        account.status === 'active' && isSelectionAccountInScope(account.id)
      )
      if (!enabled.length) throw new Error('没有启用的账号可执行自动选品。')
      const persistedBeforeCreate = await runEngine('selection_settings.py', ['--db', DB_PATH, 'get'])
      const persistedBeforeCreateSettings = (persistedBeforeCreate.settings ?? {}) as Record<string, unknown>
      validateCommissionRange(
        commissionBounds(persistedBeforeCreateSettings)[0],
        commissionBounds(persistedBeforeCreateSettings)[1],
        '当前已保存设置'
      )
      const uiSettings = JSON.parse(JSON.stringify(global)) as Record<string, unknown>
      if (!commissionBoundsEqual(uiSettings, persistedBeforeCreateSettings)) {
        const [uiMin, uiMax] = commissionBounds(uiSettings)
        const [savedMin, savedMax] = commissionBounds(persistedBeforeCreateSettings)
        throw new Error(
          `当前页面佣金设置为 ${uiMin ?? '不限'}%–${uiMax ?? '不限'}%，` +
          `但已保存设置为 ${savedMin ?? '不限'}%–${savedMax ?? '不限'}%；` +
          '请先保存通用选品设置，未创建新批次。'
        )
      }
      if (!selectionUiDataReady.value) {
        if (props.active || props.dialogOnly) await ensureSelectionUiData()
        else await reloadCatalog()
      }
      snapshot = JSON.parse(JSON.stringify(global)) as Record<string, unknown>
      if (!selectedLocalPoolBatchId.value || selectedLocalPoolUsesSourceFilters.value) {
        snapshot.sourceScopedFilters = true
      }
      if (!selectedLocalPoolBatchId.value) {
        snapshot.candidateListVerificationPercent = CANDIDATE_LIST_VERIFICATION_PERCENT
      }
      const configuredShareLimit = Number(global.candidateCollectorShareLimit)
      snapshot.candidateCollectorShareLimit = Number.isInteger(configuredShareLimit) && configuredShareLimit >= 1
        ? configuredShareLimit : CANDIDATE_COLLECTOR_SHARE_LIMIT
      snapshot.candidateCollectorSequentialQuota = true
      snapshot.candidateCollectorSourceShares = snapshot.candidatePoolMode === 'quota'
      snapshot.categoryTree = JSON.parse(JSON.stringify(
        selectedLocalPoolBatchId.value && selectedLocalPoolCategoryTree.value
          ? selectedLocalPoolCategoryTree.value : categories.value
      ))
      if (commissionRuleMigrationRequired.value) throw new Error('旧佣金设置按上限保存；请核对最低佣金率并保存默认设置后再新建批次。')
      const collectorIds = Array.isArray(snapshot.candidateCollectorAccountIds)
        ? snapshot.candidateCollectorAccountIds.map(Number) : []
      const selectedPoolTarget = validateQuotaRules(
        snapshot.candidatePoolMode === 'quota' ? 'quota' : 'total',
        snapshot.candidatePoolQuotas as CandidatePoolQuotaRule[],
        snapshot.sources as SelectionFilterSettings['sources'],
        snapshot.excludedCategorySelection as typeof DEFAULTS.excludedCategorySelection
      )
      snapshot.candidatePoolTarget = selectedPoolTarget
      if (!Number.isInteger(Number(snapshot.candidatePoolTarget)) ||
          Number(snapshot.candidatePoolTarget) < 1 || Number(snapshot.candidatePoolTarget) > 2000 ||
          !collectorIds.length || new Set(collectorIds).size !== collectorIds.length ||
          collectorIds.some((id) => !enabled.some((account) => account.id === id))) {
        throw new Error('请先设置候选池目标数量，并从已启用账号中指定至少一个采集账号。')
      }
      validateCollectorPoolCapacity(
        selectedPoolTarget, collectorIds, Number(snapshot.candidateCollectorShareLimit), true
      )
      const consumerDemand = await activeConsumerDemand(snapshot)
      if (Number(snapshot.candidatePoolTarget) < consumerDemand.total) {
        throw new Error(`候选池目标 ${snapshot.candidatePoolTarget} 件小于本批消费账号目标合计 ${consumerDemand.total} 件（${consumerDemand.detail}）；已停止创建批次。`)
      }
      const prepared = await prepareAccountRunContexts(enabled, snapshot)
      contexts = prepared.contexts
      for (const account of enabled) {
        const resourceError = prepared.errors.get(account.id)
        if (resourceError) contextErrors.set(account.id, resourceError)
      }
      if (contextErrors.size) {
        throw new Error('账号资源隔离校验失败：' + [...contextErrors].map(([id, reason]) =>
          (accounts.value.find((item) => item.id === id)?.name ?? id) + '（' + reason + '）'
        ).join('；'))
      }
      notice.value = '选品登记记录可用；重点类目按百应当前可见商品数据自动推荐。'
      // 本次批次使用的通用设置先落盘，重启和自动恢复才能沿用相同采集账号与池目标。
      const savedSelectionSettings = await runEngine(
        'selection_settings.py', ['--db', DB_PATH, 'save'], snapshot
      )
      if (savedSelectionSettings.ok !== true) {
        throw new Error('通用选品设置保存失败，未创建批次。')
      }
      const savedSnapshotSettings = (savedSelectionSettings.settings ?? {}) as Record<string, unknown>
      if (!commissionBoundsEqual(snapshot, savedSnapshotSettings) || savedSnapshotSettings.commissionRateRule !== 'minimum') {
        throw new Error('佣金范围快照保存后校验不一致，未创建批次。')
      }
      reviewedAccountId = null
      reviewedProducts = reviewedAccountId !== null
        ? new Set(candidates.value.filter((candidate) => candidate.selected).map((candidate) => candidate.productId))
        : undefined
      if (manualPauseRequested.value) {
        selectionProgress.value = {
          ...selectionProgress.value!, state: 'finished', stage: '手动暂停于新批次创建前',
          message: '已停止本次选品，尚未创建批次或启动消费账号。', percent: null
        }
        manualPauseRequested.value = false
        return
      }
      const batchId = window.crypto.randomUUID()
      const payload: Record<string, unknown> = {
        settingsSnapshot: snapshot,
        candidatePoolReuseBatchId: selectedLocalPoolBatchId.value,
        accountContexts: Object.fromEntries([...contexts].map(([id, context]) => [String(id), context])),
        reviewedAccountId,
        reviewedProductIds: reviewedProducts ? [...reviewedProducts] : null,
        candidatePlan: {},
        accounts: enabled.map((account) => ({ id: account.id, name: account.name }))
      }
      selectionProgress.value = {
        ...selectionProgress.value!,
        stage: '保存选品批次',
        message: `${selectedLocalPoolBatchId.value ? '复用所选历史池' : '保存本批候选池配置'}；准备候选池补满目标后自动开始选品。`
      }
      const created = await runRecovery(['batch', 'create', '--batch-id', batchId], payload)
      batch = created.batch as SelectionRecoveryBatch
      recoveryBatch.value = batch
      activeSelectionRunBatchId.value = batch.batchId
      selectedLocalPoolBatchId.value = null
      selectedLocalPoolCategoryTree.value = null
    }

    if (await pauseBatchAtSafeBoundary(batch.batchId, '手动暂停于候选池准备阶段')) return
    showSavedPoolCheckpoint(batch)
    const persistedAccounts = batch.accounts
    const activeById = new Map(accounts.value.map((account) => [account.id, account]))
    const batchAccounts: AccountRow[] = persistedAccounts.map((item) => ({
      id: item.accountId,
      name: item.accountName,
      status: activeById.get(item.accountId)?.status === 'active' ? 'active' : 'disabled'
    }))
    const activeBatchAccounts = batchAccounts.filter((item) => item.status === 'active').sort((left, right) => left.id - right.id)
    const taskAccounts = batchAccounts.filter((item) => recoveryAccountIds === null || recoveryAccountIds.has(item.id))
    const resumePriorityAccountId = requestedRefillBatchId === batch.batchId
      ? requestedRefillAccountId : null
    const activeTaskAccounts = taskAccounts
      .filter((item) => item.status === 'active')
      .sort((left, right) => {
        if (resumePriorityAccountId !== null) {
          const leftPriority = left.id === resumePriorityAccountId ? 0 : 1
          const rightPriority = right.id === resumePriorityAccountId ? 0 : 1
          if (leftPriority !== rightPriority) return leftPriority - rightPriority
        }
        return left.id - right.id
      })
    const handledAccountIds = new Set<number>()
    selectionProgress.value = {
      ...selectionProgress.value!,
      accountId: null,
      accountName: '',
      accountIndex: 0,
      accountTotal: activeTaskAccounts.length,
      completedAccounts: 0,
      stage: '准备本批选品',
      message: `本轮选品范围为 ${activeTaskAccounts.length} 个启用账号。本批首轮选品结束后统一发布已备视频。`,
      itemIndex: null,
      itemTotal: null,
      percent: null
    }
    for (const item of persistedAccounts) {
      if (item.state === 'completed') accountStatuses[item.accountId] = '完成'
      else if (activeById.get(item.accountId)?.status !== 'active') accountStatuses[item.accountId] = '待恢复（账号未启用）'
    }
    const batchId = batch.batchId
    sessionSelectionBatchId = batchId
    const batchPayload = batch.payload
    const selectedSourceBatchId = String(batchPayload.candidatePoolReuseBatchId ?? '')
    const poolMode = Array.isArray((batchPayload.settingsSnapshot as Record<string, unknown> | undefined)?.candidateCollectorAccountIds) &&
      ((batchPayload.settingsSnapshot as Record<string, unknown>).candidateCollectorAccountIds as unknown[]).length > 0
    batchProgressPhase.value = poolMode ? 'pool' : 'account'
    const batchCandidatePlans = {
      ...preparedCandidatePlans,
      ...((batchPayload.candidatePlan ?? {}) as Record<string, AccountCandidatePlan>)
    }
    const appendBatchLog = async (entry: SelectionRunLogInput): Promise<boolean> => {
      try {
        await runRecovery([
          'log', 'append', '--batch-id', batchId, '--account-id', '0'
        ], entry)
        return true
      } catch (cause) {
        runLogWarning.value = '选品过程日志写入失败：' + conciseFailureMessage(cause)
        return false
      }
    }
    const resumeMarkerWritten = await appendBatchLog({
      stage: '选品批次',
      code: resumingExistingBatch ? 'INFO_BATCH_RESUMED' : 'INFO_BATCH_STARTED',
      message: resumingExistingBatch
        ? `恢复批次，本轮执行账号：${activeTaskAccounts.map((item) => `${item.name}（ID ${item.id}）`).join('、') || '无'}。`
        : `新建批次，本轮执行账号：${activeTaskAccounts.map((item) => `${item.name}（ID ${item.id}）`).join('、') || '无'}。`,
      detail: requestedAutoResumeBatchId === batchId
        ? `resumeTrigger=cooldown_auto; rateLimitedAccountId=${requestedAutoResumeAccountId ?? ''}`
        : requestedRefillBatchId === batchId
          ? `resumeTrigger=batch_refill_auto; accountId=${requestedRefillAccountId ?? ''}`
          : 'resumeTrigger=manual_or_other'
    })
    if (requestedAutoResumeBatchId === batchId) {
      const intent = cooldownAutoResumeIntent.value
      if (intent?.batchId === batchId && intent.accountId === requestedAutoResumeAccountId) {
        completedCooldownAutoResume = { batchId, accountId: intent.accountId, deadline: intent.deadline }
        cooldownAutoResumeIntent.value = null
        autoResumeAccountId.value = null
      }
      traceSelectionCooldown('renderer_auto_resume_batch_resumed', batchId, {
        rateLimitedAccountId: requestedAutoResumeAccountId,
        resumeTrigger: 'cooldown_auto', resumeMarkerWritten
      })
    }
    const reviewedIds = batchPayload.reviewedProductIds
    const persistedReviewedProducts = Array.isArray(reviewedIds) ? new Set(reviewedIds.map(String)) : reviewedProducts
    const persistedReviewedAccountId = typeof batchPayload.reviewedAccountId === 'number'
      ? batchPayload.reviewedAccountId : reviewedAccountId

    const persistAccount = async (task: SelectionRecoveryAccount, patch: Record<string, unknown>): Promise<void> => {
      const saved = await runRecovery([
        'account', 'update', '--batch-id', batchId, '--account-id', String(task.accountId)
      ], patch)
      const updated = saved.account as SelectionRecoveryAccount | undefined
      if (!updated || updated.batchId !== batchId || updated.accountId !== task.accountId) {
        throw new Error('账号任务检查点未确认保存。')
      }
      Object.assign(task, updated)
      liveAccountCheckpoints.value[task.accountId] = summarizeAccountCheckpoint(updated)
    }
    const readValidBatchPool = async () => {
      const checkpoint = requireRecoveryBatchResult(await runRecovery(['batch', 'latest']), batchId)
      recoveryBatch.value = checkpoint
      showSavedPoolCheckpoint(checkpoint)
      const pool = checkpoint.payload.candidatePool as BatchCandidatePool | undefined
      const settings = checkpoint.payload.settingsSnapshot as Record<string, unknown>
      const collectors = settings.candidateCollectorAccountIds
      if (manualPausePending() || !pool ||
          (pool.mode ?? 'total') !== (settings.candidatePoolMode ?? 'total') ||
          pool.target !== Number(settings.candidatePoolTarget) ||
          !Array.isArray(collectors) || pool.collectorAccountIds.join(',') !== collectors.map(Number).join(',') ||
          pool.filterFingerprint !== batchCandidatePoolFingerprint(settings)) return undefined
      return { pool, rows: eligibleBatchPoolRows(pool) }
    }
    if (await pauseBatchAtSafeBoundary(batchId, '手动暂停于消费账号启动前')) return
    let recheckBlockedCollectors = userInitiated
    const collectPool = (current: SelectionRecoveryBatch, canUsePool: () => Promise<boolean>) => {
      candidatePoolLoginWaitBatchId = null
      const recheck = recheckBlockedCollectors
      recheckBlockedCollectors = false
      return collectBatchCandidatePool(current, contexts, canUsePool, recheck)
    }
    if (preparePoolOnly) {
      if (!poolMode) throw new Error('请先配置候选池采集账号和目标数量。')
      const poolReady = async (): Promise<boolean> => {
        const saved = await readValidBatchPool()
        return Boolean(saved && saved.rows.length >= saved.pool.target)
      }
      const collection = !await poolReady() ? await collectPool(batch, poolReady) : undefined
      if (await pauseBatchAtSafeBoundary(batchId, '手动暂停于候选池采集阶段')) return
      const updated = requireRecoveryBatchResult(
        await runRecovery(['batch', 'update', '--batch-id', batchId, '--state', 'needs_retry']), batchId
      )
      recoveryBatch.value = updated
      showSavedPoolCheckpoint(updated)
      const ready = await poolReady()
      notice.value = ready
        ? '候选池已补齐目标数量，收尾后自动开始选品。'
        : collection?.collectorWait || collection?.readWarning || '本轮小批采集已保存，按间隔继续准备候选池。'
      selectionProgress.value = { ...selectionProgress.value!, state: 'finished',
        stage: ready ? '候选池已可选品' : '候选池慢速采集中', message: notice.value, percent: null }
      const pool = updated.payload.candidatePool as BatchCandidatePool | undefined
      if (!ready && pool && await canResumePendingCandidatePool(updated, pool)) scheduleCandidatePoolResume(updated, pool)
      return
    }
    const ensureConsumerPoolReady = async (): Promise<boolean> => {
      const currentPool = recoveryBatch.value?.payload.candidatePool as BatchCandidatePool | undefined
      if (currentPool && candidatePoolRateLimitDeadline(currentPool) > Date.now()) {
        const updated = requireRecoveryBatchResult(
          await runRecovery(['batch', 'update', '--batch-id', batchId, '--state', 'needs_retry']), batchId
        )
        recoveryBatch.value = updated
        notice.value = '候选池仍在平台冷却中，请等待后再操作。'
        return false
      }
      const gateAccount = persistedAccounts.find((task) =>
        task.state !== 'completed' && activeTaskAccounts.some((account) => account.id === task.accountId)
      )
      if (!poolMode || !gateAccount || hasStartedSelectionConsumer(batch)) return true
      const sharedPoolReachedThreshold = async (): Promise<boolean> => {
        const saved = await readValidBatchPool()
        return Boolean(saved && hasBatchCandidatePoolReachedThreshold(saved.rows.length, saved.pool.target))
      }
      const admitted = await sharedPoolReachedThreshold()
      if (await pauseBatchAtSafeBoundary(batchId, '手动暂停于共享候选池准备阶段')) return false
      if (!admitted) {
        const updated = requireRecoveryBatchResult(
          await runRecovery(['batch', 'update', '--batch-id', batchId, '--state', 'needs_retry']), batchId
        )
        recoveryBatch.value = updated
        showSavedPoolCheckpoint(updated)
        notice.value = `共享候选池未达到 ${CANDIDATE_POOL_START_PERCENT}%，请先点击“准备候选池”；选品不会触发采集。`
        selectionProgress.value = {
          ...selectionProgress.value!, state: 'finished',
          stage: '等待手动准备候选池',
          message: notice.value, percent: null
        }
        return false
      }
      await persistAccount(gateAccount, {
        sourcePoolState: {
          ...(gateAccount.sourcePoolState ?? { sources: {}, samePoolCount: 0 }),
          batchPoolAdmitted: true
        }
      })
      await appendBatchLog({
        stage: '共享候选池', code: 'INFO_BATCH_POOL_ADMITTED',
        message: `共享候选池达到 ${CANDIDATE_POOL_START_PERCENT}%，开始全批账号选品。`
      })
      return true
    }
    const firstSelectionPassFinished = (task: SelectionRecoveryAccount): boolean =>
      task.state === 'completed' || task.sourcePoolState?.firstSelectionPassFinished === true
    const allFirstSelectionPassesFinished = (): boolean => persistedAccounts
      .filter((task) => activeById.get(task.accountId)?.status === 'active')
      .every(firstSelectionPassFinished)
    let firstPassRunning = !allFirstSelectionPassesFinished()
    const hasPendingPreparedVideo = (account: AccountRow): boolean =>
      Boolean(persistedAccounts.find((task) => task.accountId === account.id)?.completed?.some(hasPreparedBatchVideo))
    let batchPhase: SelectionExecutionPhase = 'select'
    let selectionRoundInterrupted = false
    const navigationDeferredAccounts = new Set<number>()
    const manualDeferredAccounts = new Set<number>()
    const runAccount = async (account: AccountRow): Promise<SelectionAccountResult> => {
        if (account.id === requestedRefillAccountId) refillAccountStarted = true
        const task = persistedAccounts.find((item) => item.accountId === account.id)
        if (!task) throw new Error('恢复批次中找不到该账号任务。')
        const persist = (patch: Record<string, unknown>): Promise<void> => persistAccount(task, patch)
        const appendAccountLog = async (entry: SelectionRunLogInput): Promise<void> => {
          try {
            await runRecovery([
              'log', 'append', '--batch-id', batchId, '--account-id', String(account.id)
            ], entry)
          } catch (cause) {
            runLogWarning.value = '选品过程日志写入失败：' + conciseFailureMessage(cause)
          }
        }
        const appendAccountLogs = async (entries: SelectionRunLogInput[]): Promise<void> => {
          if (!entries.length) return
          try {
            await runRecovery([
              'log', 'append-batch', '--batch-id', batchId, '--account-id', String(account.id)
            ], entries)
          } catch (cause) {
            runLogWarning.value = '选品过程日志批量写入失败：' + conciseFailureMessage(cause)
          }
        }
        const logFailure = appendAccountLog
        const markManualAction = async (action: AccountManualAction, source: 'preflight' | 'selection' | 'publish'): Promise<void> => {
          manualDeferredAccounts.add(account.id)
          await appendAccountLog({
            stage: '账号待人工处理', code: 'WARNING_SELECTION_ACCOUNT_MANUAL_ACTION',
            message: '已保存当前账号检查点并跳过本轮。', detail: `${action}:${source}`
          })
        }
        if (manualPausePending()) {
          return { status: '部分完成' as const, message: '手动暂停，当前账号尚未启动。', continueBatch: false }
        }
        const contextError = contextErrors.get(account.id)
        if (contextError) {
          await logFailure({
            stage: '账号资源校验', code: 'ACCOUNT_CONTEXT_INVALID',
            message: '账号资源隔离校验失败：' + conciseFailureMessage(contextError), detail: contextError
          })
          await persist({ state: 'needs_retry', stage: task.stage || 'profile_check', error: contextError })
          throw new Error('账号资源隔离校验失败：' + contextError)
        }
        const context = contexts.get(account.id)
        if (!context) {
          const reason = '恢复批次缺少此账号的有效资源配置。'
          await logFailure({ stage: '账号资源校验', code: 'ACCOUNT_CONTEXT_MISSING', message: reason, detail: reason })
          await persist({ state: 'needs_retry', stage: task.stage || 'profile_check', error: reason })
          throw new Error(reason)
        }
        if (task.state === 'completed') {
          try {
            const closed = await window.api.browser.closeAccount({ accountId: account.id, profilePath: context.profilePath })
            if (closed.preservedForDownload === true) {
              await appendAccountLog({ stage: '关闭账号浏览器', code: 'INFO_ACCOUNT_BROWSER_DOWNLOAD_ACTIVE',
                message: '账号浏览器正在查询商品视频，已暂时保留，继续后续账号。' })
            }
          } catch (cause) {
            const reason = String(cause instanceof Error ? cause.message : cause)
            await appendAccountLog({
              stage: '关闭账号浏览器', code: 'ACCOUNT_BROWSER_CLOSE_FAILED',
              message: '已完成账号的专属浏览器未能关闭；为避免同时打开多个账号窗口，批次已暂停。',
              detail: reason
            })
            return {
              status: '部分完成' as const,
              message: '已完成账号的浏览器未能关闭；后续账号尚未启动。',
              continueBatch: false
            }
          }
          return { status: '完成' as const, message: '已完成，跳过重复执行' }
        }

        try {
          if (batchPhase === 'select' && selectedSourceBatchId && task.candidates?.length) {
            const processedIds = new Set((task.completed ?? []).filter((item) =>
              item.cartAttempted === true || item.cartAdded === true || item.publishQueueTaskId)
              .map((item) => String(item.productId ?? '')))
            const scopedCandidates = task.candidates.filter((item) =>
              !item.reusedFromBatchId || item.reusedFromBatchId === selectedSourceBatchId || processedIds.has(item.productId))
            if (scopedCandidates.length !== task.candidates.length) {
              const retainedIndexes = new Set(scopedCandidates.map((item) => item.cardIndex))
              await persist({
                candidates: scopedCandidates,
                selectedIndexes: (task.selectedIndexes ?? []).filter((index) => retainedIndexes.has(index))
              })
            }
          }
        } catch (cause) {
          const reason = cause instanceof Error ? cause.message : String(cause)
          await appendAccountLog({
            stage: '账号选品启动', code: 'ACCOUNT_CANDIDATE_SCOPE_FAILED',
            message: '账号候选范围检查失败：' + conciseFailureMessage(reason), detail: reason
          })
          throw cause
        }
        let candidatePlan = poolMode ? undefined : batchCandidatePlans[String(account.id)]
        let validPoolCandidateCount = 0
        const loadCurrentAccountPoolPlan = async (): Promise<boolean> => {
          const saved = await readValidBatchPool()
          if (!saved) {
            candidatePlan = undefined
            return false
          }
          const { pool: savedPool, rows: validPoolRows } = saved
          validPoolCandidateCount = validPoolRows.length
          const excluded = new Set<string>()
          for (const previous of persistedAccounts) {
            for (const item of previous.completed ?? []) {
              if (previous.accountId === account.id || item.cartAdded === true || item.cartAttempted === true ||
                  item.temporarilyDeferred === true || item.discardedFromPool === true) {
                excluded.add(String(item.productId ?? ''))
              }
            }
          }
          const rows = validPoolRows.filter((row) => !excluded.has(row.productId))
          const savedCandidates = task.candidates ?? []
          if (savedCandidates.length && (task.completed ?? []).every((item) =>
            item.skipped === true && item.cartAttempted !== true && item.cartAdded !== true && item.temporarilyDeferred !== true
          )) {
            const available = new Set(rows.map((row) => row.productId))
            if (savedCandidates.every((item) => !available.has(item.productId))) {
              await persist({
                state: 'needs_retry', stage: 'candidate_fetch', error: '',
                candidates: [], selectedIndexes: [], completed: task.completed ?? []
              })
            }
          }
          const plans = await prepareBatchCandidatePlans(
            [account], contexts, persistedReviewedAccountId, persistedReviewedProducts, accountSwitchFailures,
            undefined, batchId, false, { ...savedPool, rows }
          )
          candidatePlan = plans.get(account.id)
          return Boolean(candidatePlan?.candidates.length)
        }
        let keepBrowserOpenForLogin = false
        let accountOutcome: SelectionAccountResult | null = null
        let accountFailure: unknown = null
        let browserCloseFailure = ''
        const resumingPartialAccount = task.state === 'needs_retry' || task.state === 'failed'
        const recheckLegacyLogin = task.legacyLoginUnconfirmed === true
        const publishTarget = Math.max(1, Math.min(10, Number(context.settings.candidateLimit ?? 5) || 5))
        let prepareSavedVideo = false
        const prepareAccount = async (): Promise<SelectionAccountResult | null> => {
          let changedPublication = await refreshBatchPublishCheckpoints(task)
          if (batchPhase === 'resume_publication') {
            const priority = await runEngine('publish_queue.py', [
              '--db', DB_PATH, 'prioritize-batch-publication', '--batch-id', batchId, '--account-id', String(task.accountId)
            ])
            if (priority.ok !== true) throw new Error(String(priority.error ?? '未确认原批次任务的待发排期'))
            if (Number(priority.prioritized) > 0) changedPublication = (await refreshBatchPublishCheckpoints(task)) || changedPublication
          }
          if (changedPublication) await persist({ completed: task.completed })
          const savedItems = task.completed ?? []
          const progress = batchPublicationProgress(savedItems)
          prepareSavedVideo = savedItems.some(hasBatchVideoToPrepare)
          const newProductSlots = remainingBatchPublishSlots(savedItems, publishTarget)
          if (progress.published >= publishTarget && progress.pending === 0) {
            await persist({ state: 'completed', stage: 'completed', error: '' })
            return { status: '完成', message: `本批确认发布 ${progress.published}/${publishTarget}。`, continueBatch: true }
          }
          if (batchPhase === 'select' && requestedRefillBatchId === batchId && requestedRefillAccountId === account.id &&
              task.sourcePoolState?.refillWaitingForSpeechModel === true) {
            const reason = `本批确认发布 ${progress.published}/${publishTarget}；继续处理本批已保存的发布任务。`
            await persist({ state: 'needs_retry', stage: 'video_pending', error: reason })
            return { status: '部分完成', message: reason, continueBatch: true }
          }
          if (batchPhase === 'resume_publication' && !savedItems.some((item) =>
            ![38, 39, 42].includes(Number(item.publishQueueTaskId)) &&
              (hasBatchVideoToPrepare(item) || hasPreparedBatchVideo(item)))) {
            const reason = `已加车商品已核对，${progress.pending} 件等待原排期或平台核查。`
            await persist({ state: 'needs_retry', stage: recheckLegacyLogin ? task.stage : 'video_pending', error: reason })
            await appendAccountLog({ stage: '续发已加车商品', code: 'INFO_EXISTING_PUBLICATION_WAITING', message: reason })
            return { status: '部分完成', message: reason, continueBatch: true }
          }
          if (batchPhase === 'select' && !prepareSavedVideo &&
              (newProductSlots === 0 || savedItems.some(hasPreparedBatchVideo))) {
            const reason = `本批确认发布 ${progress.published}/${publishTarget}，已有 ${progress.pending} 件保留原发布任务。`
            await persist({ state: 'needs_retry', stage: recheckLegacyLogin ? task.stage : 'video_pending', error: reason })
            return { status: '部分完成', message: reason, continueBatch: true }
          }
          if (poolMode && batchPhase === 'select') {
            const resumeExistingCart = prepareSavedVideo || getSelectionRecoveryMode(
              task.stage || '', Boolean(task.candidates?.length && task.selectedIndexes?.length),
              task.completed ?? [], publishTarget
            ).resumeAfterCart
            const canConsume = resumeExistingCart || await loadCurrentAccountPoolPlan()
            // 消费缺额保留检查点；补采只能从独立“准备候选池”入口启动。
            if (await pauseBatchAtSafeBoundary(batchId, '手动暂停于当前账号开始前') || manualPausePending()) {
              return { status: '部分完成' as const, message: '手动暂停，当前账号尚未启动。', continueBatch: false }
            }
            const savedPool = recoveryBatch.value?.payload.candidatePool as BatchCandidatePool | undefined
            if (!canConsume) {
              const allocation = `当前账号可分配候选 ${candidatePlan?.candidates.length ?? 0}/${candidatePlan?.remainingCapacity ?? newProductSlots}`
              const reason = savedPool?.status === 'ready'
                ? allocation + '，当前池无新增可用商品，发布缺额和检查点已保存。'
                : allocation + '，已保留检查点，请先准备候选池再继续选品。'
              await persist({ state: 'needs_retry', stage: task.stage || 'queued', error: reason })
              await appendAccountLog({ stage: '候选分配', code: 'WARNING_ACCOUNT_POOL_INSUFFICIENT', message: reason })
              return { status: '部分完成' as const, message: reason, continueBatch: true }
            }
            batchProgressPhase.value = 'account'
            if (candidatePlan) batchCandidatePlans[String(account.id)] = candidatePlan
            if (savedPool && candidatePlan?.remainingCapacity) {
              const candidateCount = candidatePlan.candidates.length
              const partialStart = candidateCount < candidatePlan.remainingCapacity
              if (partialStart || savedPool.status === 'collecting') {
                await appendAccountLog({
                  stage: '候选分配', code: partialStart ? 'INFO_ACCOUNT_POOL_PARTIAL_START' : 'INFO_ACCOUNT_POOL_SUFFICIENT',
                  message: partialStart
                    ? `当前账号本轮先核验可分配的 ${candidateCount}/${candidatePlan.remainingCapacity} 件候选，缺额留待批次补齐。`
                    : `当前账号本轮需分配 ${candidatePlan.remainingCapacity} 件，已有 ${candidateCount} 件候选可供核验，直接进入选品。`,
                  detail: `共享候选池有效候选 ${validPoolCandidateCount}/${savedPool.target} 件。各来源配额按实际进度显示。`
                })
              }
            }
          }
          return null
        }
        const runAccountPreflight = async (): Promise<SelectionAccountResult | null> => {
          // 登录预检是恢复前的临时动作，不得覆盖 cart_pending 等商品检查点。
          // 否则 getSelectionRecoveryMode 会误判为重新读取三来源候选。
          await persist({
            state: 'in_progress',
            ...(task.stage ? {} : { stage: 'account_preflight' })
          })
          const target: LoginPreflightTarget = {
            accountId: account.id,
            accountName: account.name,
            profilePath: context.profilePath,
            resolvedProfilePath: context.resolvedProfilePath,
            publishOnly: batchPhase === 'publish' || batchPhase === 'retry_cart_rows'
          }
          const recordLoginAttempt = (phase: string): NonNullable<Parameters<typeof checkLoginTargets>[2]> =>
            async (result, attempt, elapsedMs) => {
              const platforms = [
                ['百应', result.baiying],
                ['创作者中心', result.creatorCenter]
              ] as const
              const detail = platforms.map(([label, platform]) =>
                `${label} [${platform.state}] ${safeCandidateCollectorErrorDetail(platform.message).slice(0, 240)}`
              ).join('；')
              await appendAccountLog({
                stage: '账号登录预检',
                code: loginTargetsPassed([result]) ? 'INFO_ACCOUNT_LOGIN_CHECK_PASSED' : 'WARNING_ACCOUNT_LOGIN_CHECK_UNCONFIRMED',
                message: `${phase}第 ${attempt} 次检查用时 ${elapsedMs} ms。`,
                detail
              })
            }
          const loginFailures = await collectAccountSwitchFailures(
            [target], batchId, false, true, recordLoginAttempt('同账号预检')
          )
          const blocked = loginPreflight.value?.batchId === batchId
            ? loginPreflight.value.accounts.find((item) => item.accountId === account.id) : undefined
          const capacityMessage = [blocked?.baiying.message, blocked?.creatorCenter.message].find(
            (message) => message?.includes('BROWSER_PAGE_LIMIT')
          )
          if (capacityMessage) {
            await appendAccountLog({ stage: '等待浏览器页面资源', code: 'BROWSER_PAGE_LIMIT', message: capacityMessage })
            await persist({ state: 'needs_retry', stage: task.stage || 'account_preflight', error: capacityMessage })
            keepBrowserOpenForLogin = true
            return { status: '部分完成', message: capacityMessage, continueBatch: true }
          }
          let waitingForLogin = Boolean(blocked)
          let switchFailure = loginFailures.get(account.id) ??
            (blocked ? getAccountSwitchFailure([blocked]) : null) ?? accountSwitchFailures.get(account.id)
          if (reconnectLoginCheckNeeded(blocked, switchFailure) && !manualPausePending()) {
            const closed = await window.api.browser.closeAccount({ accountId: account.id, profilePath: context.profilePath })
            if (closed.ok !== true) throw new Error('账号自动重连前未能确认旧浏览器关闭')
            if (closed.preservedForDownload === true) {
              await appendAccountLog({ stage: '账号登录预检', code: 'INFO_ACCOUNT_BROWSER_DOWNLOAD_ACTIVE',
                message: '账号浏览器正在查询商品视频，保留原登录检查结果，本次未重连。' })
            } else {
              if (closed.closed !== true) throw new Error('账号自动重连前未能确认旧浏览器关闭')
              const reconnectCheckStarted = performance.now()
              const retried = await checkLoginTargets([target], false)
              if (retried[0]) {
                await recordLoginAttempt('浏览器重连后')(retried[0], 1, Math.round(performance.now() - reconnectCheckStarted))
              }
              if (loginTargetsPassed(retried)) {
                switchFailure = undefined
                waitingForLogin = false
                if (loginPreflight.value?.batchId === batchId) loginPreflight.value = null
                await appendAccountLog({
                  stage: '账号登录预检', code: 'INFO_ACCOUNT_RECONNECTED_ONCE',
                  message: '账号浏览器关闭后重新打开，登录态复核通过；继续当前账号。'
                })
              } else {
                switchFailure = getAccountSwitchFailure(retried) ?? switchFailure ??
                  createAccountSwitchFailure(account, '重连后登录状态仍未确认', 'ACCOUNT_LOGIN_STATE_UNCONFIRMED')
                waitingForLogin = false
                if (loginPreflight.value?.batchId === batchId) loginPreflight.value = null
              }
            }
          }
          if (manualPausePending()) {
            const reason = '手动暂停；登录预检已完成，当前账号尚未开始加车或发布。'
            await persist({ state: 'needs_retry', stage: task.stage || 'queued', error: reason })
            return { status: '部分完成', message: reason, continueBatch: false }
          } else if (switchFailure?.classification === 'BAIYING_NAVIGATION_BLOCKED') {
            await appendAccountLog({
              stage: switchFailure.stage, code: switchFailure.classification,
              message: switchFailure.reason, detail: safeCandidateCollectorErrorDetail(switchFailure.detail)
            })
            await persist({ state: 'needs_retry', stage: task.stage || 'account_preflight', error: switchFailure.reason })
            navigationDeferredAccounts.add(account.id)
            keepBrowserOpenForLogin = false
            return { status: '部分完成', message: switchFailure.reason, continueBatch: true }
          } else if (waitingForLogin || switchFailure) {
            const reason = switchFailure?.reason ??
              'ACCOUNT_LOGIN_STATE_UNCONFIRMED：当前账号登录状态未确认；已保存检查点，关闭该账号浏览器后继续下一账号。'
            await appendAccountLog({
              stage: switchFailure?.stage ?? '账号登录预检',
              code: switchFailure?.classification ?? 'ACCOUNT_LOGIN_CONFIRMATION_REQUIRED',
              message: reason,
              detail: safeCandidateCollectorErrorDetail(switchFailure?.detail ?? reason)
            })
            await persist({ state: switchFailure?.manualAction ? 'needs_retry' : 'failed',
              stage: task.stage || 'account_preflight', error: reason })
            if (switchFailure?.manualAction) await markManualAction(switchFailure.manualAction, 'preflight')
            loginPreflight.value = null
            keepBrowserOpenForLogin = false
            return { status: '部分完成', message: reason, continueBatch: true }
          }
          return null
        }
        try {
          if (recheckLegacyLogin) {
            verifiedLoginPreflight = null
            manualDeferredAccounts.add(account.id)
            accountOutcome = await runAccountPreflight()
            delete task.legacyLoginUnconfirmed
            if (!accountOutcome) manualDeferredAccounts.delete(account.id)
          }
          if (!accountOutcome) {
            const preparedOutcome = await prepareAccount()
            if (preparedOutcome && !recheckLegacyLogin) return preparedOutcome
            accountOutcome = preparedOutcome
          }
          if (!accountOutcome && !recheckLegacyLogin) accountOutcome = await runAccountPreflight()
          if (!accountOutcome) {
            await appendAccountLog({
              stage: batchPhase === 'publish' ? '本批统一发布' : '账号选品',
              code: batchPhase === 'publish' ? 'INFO_ACCOUNT_BATCH_PUBLISH_STARTED' : 'INFO_ACCOUNT_STARTED',
              message: batchPhase === 'publish'
                ? `开始发布账号「${account.name}」在本批已准备的视频。`
                : `开始处理账号「${account.name}」；此前未启动其他账号浏览器。`
            })
            await persist({ state: 'in_progress', error: '' })
            if (batchPhase === 'retry_cart_rows') {
              const pendingIds = (task.completed ?? []).filter((item) => item.publishCartRowRetryPending === true)
                .map((item) => Number(item.publishQueueTaskId))
              for (const queueId of new Set(pendingIds)) {
                if (manualPausePending()) break
                if (!Number.isSafeInteger(queueId) || queueId < 1 || [38, 39, 42].includes(queueId)) continue
                const item = task.completed?.find((row) => row.publishQueueTaskId === queueId)
                if (item?.publishCartRowRetryPending !== true || item.publishSpeechModelWaiting === true ||
                    !(Date.parse(String(item.publishScheduleAt)) <= Date.now())) continue
                const productId = String(item.productId ?? '')
                const productTitle = String(item.title ?? '')
                await appendAccountLog({ stage: '批次末尾发布重试', code: 'INFO_CART_ROW_RETRY_STARTED',
                  message: `其他发布任务本轮已处理，重试原队列 #${queueId}。`, productId, productTitle })
                activeAutoPublishQueueId = queueId
                try {
                  const result = await window.api.publish.runNow(queueId)
                  const published = result.state === 'succeeded' && result.stage === '发布成功' &&
                    result.queueId === queueId && result.accountId === account.id
                  const message = String(result.error || result.message || result.stage || '重试结果待核查')
                  if (result.state === 'failed') item.publishQueueError = message
                  item.status = String(item.status ?? '已加车').replace(/；发布队列(?:失败)?[:：].*$/, '') + '；发布队列：' + message
                  await appendAccountLog({ stage: '批次末尾发布重试',
                    code: published ? 'SUCCESS_CART_ROW_RETRY_PUBLISHED'
                      : result.state === 'failed' ? 'WARNING_CART_ROW_RETRY_FAILED' : 'INFO_CART_ROW_RETRY_RESULT',
                    message, productId, productTitle })
                } finally {
                  if (activeAutoPublishQueueId === queueId) activeAutoPublishQueueId = null
                  await refreshBatchPublishCheckpoints(task)
                  await persist({ completed: task.completed })
                }
              }
              const progress = batchPublicationProgress(task.completed ?? [])
              const done = progress.published >= publishTarget && progress.pending === 0
              const held = (task.completed ?? []).find((item) => item.publishCartRowRetryFailed === true)
              const reason = `本批确认发布 ${progress.published}/${publishTarget}。` +
                (held ? `队列 #${String(held.publishQueueTaskId)} 重试后待核查。` : '')
              await persist({ state: done ? 'completed' : 'needs_retry', stage: done ? 'completed' : 'video_pending',
                error: done ? '' : reason })
              accountOutcome = { status: done ? '完成' : '部分完成', message: reason,
                 continueBatch: !manualPausePending() }
            }
            const refillRound = Number(task.sourcePoolState?.refillRound ?? 0)
            const automaticRefill = requestedRefillBatchId === batchId && requestedRefillAccountId === account.id
            const exhaustedManualRefill = userInitiated && resumingPartialAccount &&
              refillRound >= MAX_SELECTION_REFILL_ROUNDS && !task.sourcePoolState?.refillRetryAt
            const previousItems = task.completed ?? []
            const target = Math.max(1, Math.min(10, Number(context.settings.candidateLimit ?? 5) || 5))
            const usableCartCount = new Set(previousItems.filter((item) =>
              item.cartAdded === true && item.skipped !== true &&
              (item.publishQueueStatus === 'published' ||
                (!item.videoProcessingFailed && !item.publishQueueUnknown && !item.publishQueueError)))
              .map((item) => String(item.productId ?? '')).filter(Boolean)).size
            if (batchPhase === 'select' && !prepareSavedVideo && usableCartCount < target && !manualPausePending() &&
                (exhaustedManualRefill || (automaticRefill && !previousItems.some(
                  (item) => item.historicalCartCheckRound === refillRound
                )))) {
              const candidate = previousItems.filter((item) =>
                item.cartAttempted === true && item.cartAdded !== true && item.skipped !== true &&
                item.confirmedCartRejection !== true && item.discardedFromPool !== true && !item.publishQueueTaskId &&
                /^\d{8,20}$/.test(String(item.productId ?? '')) &&
                !matchedSelectionTitleBannedWord(item.title, context.settings)
              ).sort((left, right) => String(left.historicalCartCheckedAt ?? '')
                .localeCompare(String(right.historicalCartCheckedAt ?? '')))[0]
              if (candidate) {
                const productId = String(candidate.productId)
                const result = await window.api.browser.recoverHistoricalCart({
                  batchId, accountId: account.id, productId, mode: 'confirm'
                })
                const saved = result.account as SelectionRecoveryAccount | undefined
                if (result.ok !== true || (saved && (saved.batchId !== batchId || saved.accountId !== account.id))) {
                  throw new Error('旧加车检查点回执与当前批次账号不一致')
                }
                if (saved) Object.assign(task, saved)
                const reason = String(result.reason ?? '')
                await appendAccountLog({
                  stage: '批次末尾加车回核',
                  code: result.confirmed === true ? 'SUCCESS_HISTORICAL_CART_CONFIRMED' : 'WARNING_HISTORICAL_CART_PENDING',
                  message: result.confirmed === true ? '已按原账号和商品 ID 确认旧加车，继续恢复详情。'
                    : '旧加车维持待核查和原占用；具备条件时继续补其他商品。',
                  detail: reason, productId, productTitle: String(candidate.title ?? '')
                })
                const classification = toUserSelectionError(reason).classification
                if (isSelectionAccountUnavailable(classification) ||
                    /HTTP (401|403)\b|权限不足|无权限/.test(reason)) {
                  throw new Error(reason)
                }
              }
            }
            if (manualPausePending()) {
              const reason = '批次末尾回核已收尾，账号检查点已保存。'
              await persist({ state: 'needs_retry', error: reason })
              accountOutcome = { status: '部分完成', message: reason, continueBatch: false }
            }
            if (batchPhase === 'select' && !accountOutcome && !poolMode && !candidatePlan && !task.candidates?.length &&
                !task.selectedIndexes?.length && !(task.completed ?? []).some((item) => item.cartAdded === true)) {
              await persist({ state: 'in_progress', stage: 'candidate_fetch', error: '' })
              const reusablePlans = reusablePreviewCandidatePlans([account], contexts)
              const plans = await prepareBatchCandidatePlans(
                [account], contexts,
                account.id === persistedReviewedAccountId ? persistedReviewedAccountId : undefined,
                persistedReviewedProducts, undefined, reusablePlans, batchId, true
              )
              candidatePlan = plans.get(account.id)
              if (previewCandidatePool.value?.createdByAccountId === account.id && reusablePlans.size) {
                previewCandidatePool.value = null
                previewCandidatePoolCount.value = 0
              }
            }
            while (!accountOutcome) {
              const priorDiscardCount = (task.completed ?? []).filter((item) => item.discardedFromPool === true).length
              const blockedOtherProductIds = new Set(persistedAccounts
                .filter((item) => item.accountId !== account.id)
                .flatMap((item) => item.completed ?? [])
                .filter((item) => item.temporarilyDeferred === true || item.discardedFromPool === true)
                .map((item) => String(item.productId ?? '')).filter(Boolean))
              const executed = await executeAccountSelection(
                account.id,
                false,
                batchPayload.settingsSnapshot as Record<string, unknown>,
                account.id === persistedReviewedAccountId ? persistedReviewedProducts : undefined,
                context,
                { batchId, state: task, persist, logFailure, logEvent: appendAccountLog, logEvents: appendAccountLogs },
                persistedReviewedAccountId,
                candidatePlan,
                poolMode,
                blockedOtherProductIds,
                batchPhase
              )
              if (batchPhase === 'select' && poolMode && !manualPausePending() && executed.continueBatch &&
                  task.stage === 'candidate_refilling' &&
                  (task.completed ?? []).filter((item) => item.discardedFromPool === true).length > priorDiscardCount) {
                const hasNextCandidates = await loadCurrentAccountPoolPlan()
                if (hasNextCandidates || getSelectionRecoveryMode(task.stage, false, task.completed ?? []).resumeAfterCart) continue
              }
              const stopReason = executed.message ?? ''
              if (/^ACCOUNT_SWITCH_(?:LOGIN|CAPTCHA)[：:]/.test(stopReason)) {
                const manual = accountManualAction(stopReason)
                if (manual) await markManualAction(manual, 'publish')
              }
              accountOutcome = executed
            }
            await appendAccountLog({
              stage: '账号选品',
              code: accountOutcome.status === '完成' ? 'SUCCESS_ACCOUNT_COMPLETED' : 'WARNING_ACCOUNT_PARTIAL',
              message: `账号处理${accountOutcome.status}。${accountOutcome.message ? conciseFailureMessage(accountOutcome.message) : ''}`,
              detail: accountOutcome.message ?? ''
            })
          }
        } catch (cause) {
          const reason = String(cause instanceof Error ? cause.message : cause)
          accountFailure = cause
          const classification = toUserSelectionError(cause).classification
          const manualAction = accountManualAction(reason,
            task.stage === 'candidate_fetch' || /^ACCOUNT_PERMISSION[：:]/.test(reason))
          const accountUnavailable = Boolean(manualAction) || isSelectionAccountUnavailable(classification) ||
            reason.startsWith('ACCOUNT_LOGIN_STATE_UNCONFIRMED')
          const navigationBlocked = classification === 'BAIYING_NAVIGATION_BLOCKED'
          if (cause instanceof CandidatePoolCollectionStop) {
            await persist({ state: 'needs_retry', stage: task.stage || 'candidate_fetch', error: reason })
            keepBrowserOpenForLogin = cause.keepOpenAccountId === account.id
            accountFailure = null
            accountOutcome = { status: '部分完成', message: reason, continueBatch: false }
          } else if (accountUnavailable || navigationBlocked || isBaiyingCooldownClassification(classification)) {
            const manualCode = manualAction === 'permission' ? 'ACCOUNT_PERMISSION'
              : manualAction === 'verification' ? 'ACCOUNT_SWITCH_CAPTCHA'
                : manualAction === 'login' ? 'ACCOUNT_SWITCH_LOGIN' : undefined
            const checkpointReason = manualCode && !reason.startsWith(manualCode) ? `${manualCode}：${reason}` : reason
            await logFailure({
              stage: navigationBlocked ? '百应选品广场导航' : accountUnavailable ? '账号隔离跳过' : '消费账号商品核验',
              code: String(classification || 'ACCOUNT_SKIPPED'),
              message: '当前账号已保存缺额，关闭浏览器后继续下一账号：' + conciseFailureMessage(reason),
              detail: reason
            })
            await persist({
              state: accountUnavailable && !manualAction ? 'failed' : 'needs_retry',
              stage: task.stage || 'candidate_fetch', error: checkpointReason
            })
            if (manualAction) await markManualAction(manualAction, batchPhase === 'select' ? 'selection' : 'publish')
            if (navigationBlocked) navigationDeferredAccounts.add(account.id)
            accountFailure = null
            accountOutcome = {
              status: '部分完成',
              message: accountUnavailable ? `账号待处理：${reason}` : `账号待补齐：${reason}`,
              continueBatch: true
            }
          } else if (task.state !== 'failed' && task.state !== 'needs_retry') {
            await logFailure({
              stage: task.stage || '账号任务', code: 'ACCOUNT_TASK_FAILED',
              message: '账号任务失败：' + conciseFailureMessage(reason), detail: reason
            })
            await persist({ state: 'failed', stage: task.stage || 'account_run', error: reason })
          }
        }
        if (!keepBrowserOpenForLogin) {
          try {
            const closed = await window.api.browser.closeAccount({ accountId: account.id, profilePath: context.profilePath })
            if (closed.ok !== true || (closed.closed !== true && closed.preservedForDownload !== true)) {
              throw new Error('客户端没有确认账号专属浏览器关闭')
            }
            if (closed.preservedForDownload === true) {
              await appendAccountLog({ stage: '关闭账号浏览器', code: 'INFO_ACCOUNT_BROWSER_DOWNLOAD_ACTIVE',
                message: '账号浏览器正在查询商品视频，已暂时保留，继续后续账号。' })
            }
          } catch (cause) {
            browserCloseFailure = String(cause instanceof Error ? cause.message : cause)
            await appendAccountLog({
              stage: '关闭账号浏览器', code: 'ACCOUNT_BROWSER_CLOSE_FAILED',
              message: '当前账号的专属浏览器未能关闭；为避免同时打开多个账号窗口，批次已暂停。',
              detail: browserCloseFailure
            })
          }
        }
        if (browserCloseFailure) {
          const primaryFailure = accountFailure
            ? String(accountFailure instanceof Error ? accountFailure.message : accountFailure)
            : (accountOutcome?.message ?? '')
          if (task.state !== 'completed') {
            await persist({
              state: accountOutcome?.status === '失败' ? 'failed' : 'needs_retry',
              stage: task.stage || 'queued',
              error: [primaryFailure, '账号浏览器关闭失败：' + browserCloseFailure].filter(Boolean).join('；')
            })
          }
          return {
            status: accountFailure || accountOutcome?.status === '失败' ? '失败' as const : '部分完成' as const,
            message: [primaryFailure, '账号浏览器关闭失败：' + browserCloseFailure, '后续账号尚未启动。']
              .filter(Boolean).join('；'),
            continueBatch: false
          }
        }
        if (accountFailure) throw accountFailure
        if (manualPausePending()) {
          return { ...(accountOutcome ?? { status: '部分完成' as const, message: '当前账号已保存检查点。' }),
            continueBatch: false }
        }
        return accountOutcome ?? { status: '部分完成' as const, message: '当前账号没有返回处理结果。', continueBatch: false }
    }
    let phaseAccounts = activeTaskAccounts
    const onBatchAccountStatus = (account: AccountRow, status: SelectionAccountState): void => {
        if (!(status === '部分完成' && /^(needs_retry|选品 \d+\/)/.test(accountStatuses[account.id] ?? ''))) {
          accountStatuses[account.id] = status
        }
        const accountIndex = phaseAccounts.findIndex((item) => item.id === account.id) + 1
        if (['完成', '部分完成', '失败'].includes(status)) handledAccountIds.add(account.id)
        const isCurrent = status === '执行中' || status === '失败' || status === '完成' || status === '部分完成'
        const candidatePlanReady = Boolean(batchCandidatePlans[String(account.id)])
        const previousAccountStage = selectionProgress.value?.accountId === account.id
          ? selectionProgress.value.stage : ''
        const taskStage = persistedAccounts.find((item) => item.accountId === account.id)?.stage ?? ''
        const displayedStage = status === '失败'
          ? `账号处理失败：${previousAccountStage || taskStage || '账号任务'}`
          : status === '排队中' ? '等待账号执行'
            : status === '执行中' ? (batchPhase === 'publish' ? '账号统一发布中' : '账号选品执行中') : `账号处理${status}`
        const stagePercent = ['完成', '部分完成'].includes(status) || (candidatePlanReady && ['排队中', '执行中'].includes(status))
          ? 100 : null
        selectionProgress.value = {
          ...selectionProgress.value!,
          state: 'running',
          accountId: account.id,
          accountName: account.name,
          accountIndex,
          accountTotal: phaseAccounts.length,
          completedAccounts: handledAccountIds.size,
          stage: displayedStage,
          message: status === '排队中'
            ? `账号 ${accountIndex}/${phaseAccounts.length} 已进入等待队列。`
            : status === '未执行'
              ? '前序账号未完成，本账号未发起平台请求；检查点已保留。'
              : isCurrent ? `账号 ${accountIndex}/${phaseAccounts.length}：${status}` : '',
          itemIndex: null,
          itemTotal: null,
          percent: stagePercent
        }
    }
    const resumePublicationAccounts = userInitiated && resumingExistingBatch ? activeTaskAccounts.filter((account) =>
      persistedAccounts.some((task) => task.accountId === account.id && task.state !== 'completed' &&
        batchPublicationProgress(task.completed ?? []).pending > 0)
    ) : []
    let resumeOutcomes: SelectionBatchOutcome[] = []
    if (resumePublicationAccounts.length) {
      batchPhase = 'resume_publication'
      livePublicationBatchId.value = batchId
      phaseAccounts = resumePublicationAccounts
      batchProgressPhase.value = 'account'
      await appendBatchLog({
        stage: '续发已加车商品', code: 'INFO_EXISTING_PUBLICATION_STARTED',
        message: `恢复原批次，先处理 ${resumePublicationAccounts.length} 个账号已确认加车的待发商品。`
      })
      resumeOutcomes = await runSequentialSelectionBatch(resumePublicationAccounts, runAccount, onBatchAccountStatus, null, true)
      selectionRoundInterrupted = resumeOutcomes.some((item) => item.status === '失败' || item.status === '未执行' ||
        String(item.message ?? '').includes('账号浏览器关闭失败')) || manualPausePending()
      batchPhase = 'select'
      livePublicationBatchId.value = null
      phaseAccounts = activeTaskAccounts
      handledAccountIds.clear()
      firstPassRunning = !allFirstSelectionPassesFinished()
    }
    if (!selectionRoundInterrupted) {
      if (selectedSourceBatchId && batchPayload.candidatePool && persistedAccounts.some((task) =>
        task.state !== 'completed' && activeTaskAccounts.some((account) => account.id === task.accountId))) {
        const checked = await runRecovery(['batch', 'pool-reuse', '--batch-id', batchId], {
          filterFingerprint: batchCandidatePoolFingerprint(snapshot),
          sourceBatchId: selectedSourceBatchId
        })
        if (typeof checked.error === 'string' && checked.error) throw new Error(checked.error)
        const summary = checked.pool as {
          sourceBatchIds?: string[]; importedCount?: number; recheckCount?: number
          discardedHistoryHints?: number; discardedHistoryRows?: number
        } | undefined
        if (summary?.sourceBatchIds?.length !== 1 || summary.sourceBatchIds[0] !== selectedSourceBatchId) {
          throw new Error('所选历史候选池无法核对，已保留原批次检查点。')
        }
        const imported = summary.importedCount ?? 0
        const discardedHints = summary.discardedHistoryHints ?? 0
        const discardedRows = summary.discardedHistoryRows ?? 0
        if (imported || discardedHints || discardedRows || summary.recheckCount) {
          const updated = requireRecoveryBatchResult(await runRecovery(['batch', 'latest']), batchId)
          recoveryBatch.value = updated
          showSavedPoolCheckpoint(updated)
          await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', '0'], {
            stage: '候选池恢复', code: 'INFO_SELECTED_POOL_REUSE_SCOPE_RESTORED',
            message: `从所选历史池补入 ${imported} 件候选，清理旧重核线索 ${discardedHints} 条、旧历史候选记录 ${discardedRows} 条。消费账号按当前商品详情选品。`,
            detail: `所选来源批次 ${selectedSourceBatchId}。账号加车、发布和商品占用继续按原检查点恢复。`
          })
        }
      }
      if (!await ensureConsumerPoolReady()) return
    }
    const resumePublication = !firstPassRunning && activeTaskAccounts.some(hasPendingPreparedVideo)
    const retryPreflightAccount = (account: AccountRow): boolean => {
      const task = persistedAccounts.find((item) => item.accountId === account.id)
      return Boolean(task?.legacyLoginUnconfirmed || (userInitiated && task && requiresManualAccountRecovery(task)))
    }
    const selectionAccounts = (selectionRoundInterrupted ? [] : resumePublication
      ? taskAccounts.filter((account) => retryPreflightAccount(account) || persistedAccounts.find((task) => task.accountId === account.id)
        ?.completed?.some((item) => hasBatchVideoToPrepare(item) || Boolean(item.publishQueueTaskId)))
      : firstPassRunning
      ? taskAccounts.filter((account) => {
        const task = persistedAccounts.find((item) => item.accountId === account.id)
        return task && (!firstSelectionPassFinished(task) || retryPreflightAccount(account))
      }) : taskAccounts).filter((account) =>
        !navigationDeferredAccounts.has(account.id) && !manualDeferredAccounts.has(account.id))
    const outcomes = await runSequentialSelectionBatch(
      selectionAccounts,
      async (account) => {
        try {
          const outcome = await runAccount(account)
          if (outcome.continueBatch === false || (outcome.status !== '完成' && outcome.continueBatch !== true) ||
              manualPausePending()) {
            selectionRoundInterrupted = true
            return outcome
          }
          const task = persistedAccounts.find((item) => item.accountId === account.id)!
          if (!firstSelectionPassFinished(task)) {
            await persistAccount(task, {
              sourcePoolState: {
                ...(task.sourcePoolState ?? { sources: {}, samePoolCount: 0 }),
                firstSelectionPassFinished: true
              }
            })
          }
          return outcome
        } catch (cause) {
          selectionRoundInterrupted = true
          throw cause
        }
      },
      onBatchAccountStatus,
      resumePriorityAccountId,
      true
    )
    for (const resumed of resumeOutcomes) {
      if (!outcomes.some((item) => item.accountId === resumed.accountId)) outcomes.push(resumed)
    }
    if (!selectionRoundInterrupted && !manualPausePending() && allFirstSelectionPassesFinished()) {
      const publishingAccounts = (userInitiated ? activeTaskAccounts : activeBatchAccounts).filter((account) => {
        if (navigationDeferredAccounts.has(account.id) || manualDeferredAccounts.has(account.id) || !hasPendingPreparedVideo(account)) return false
        const task = persistedAccounts.find((item) => item.accountId === account.id)
        if (task?.legacyLoginUnconfirmed && recoveryAccountIds && !recoveryAccountIds.has(account.id)) return false
        return userInitiated || requestedRefillAccountId === account.id ||
          toUserSelectionError(task?.error).classification !== 'BAIYING_NAVIGATION_BLOCKED'
      })
      if (publishingAccounts.length) {
        batchPhase = 'publish'
        livePublicationBatchId.value = batchId
        phaseAccounts = publishingAccounts
        handledAccountIds.clear()
        batchProgressPhase.value = 'account'
        await appendBatchLog({
          stage: '本批统一发布', code: 'INFO_BATCH_PUBLISH_STARTED',
          message: '本批全部启用账号已完成首轮选品或保存缺额，正在发布已准备的视频。'
        })
        const publication = await runSequentialSelectionBatch(publishingAccounts, runAccount, onBatchAccountStatus, null, true)
        selectionRoundInterrupted = publication.some((item) => item.status === '失败' || item.status === '未执行' ||
          String(item.message ?? '').includes('账号浏览器关闭失败')) || manualPausePending()
        for (const result of publication) {
          const index = outcomes.findIndex((item) => item.accountId === result.accountId)
          if (index < 0) outcomes.push(result)
          else outcomes[index] = result
        }
      }
    }
    if (!selectionRoundInterrupted && allFirstSelectionPassesFinished() && !manualPausePending() &&
        !activeBatchAccounts.some(hasPendingPreparedVideo) &&
        !outcomes.some((item) => item.status === '失败' || item.status === '未执行' ||
          String(item.message ?? '').includes('账号浏览器关闭失败'))) {
      const retryAccounts = activeTaskAccounts.filter((account) => !navigationDeferredAccounts.has(account.id) &&
        !manualDeferredAccounts.has(account.id) &&
        persistedAccounts.find((task) => task.accountId === account.id && task.state === 'needs_retry')
           ?.completed?.some((item) => item.publishCartRowRetryPending === true && item.publishSpeechModelWaiting !== true &&
            Date.parse(String(item.publishScheduleAt ?? '')) <= Date.now()))
      if (retryAccounts.length) {
        batchPhase = 'retry_cart_rows'
        livePublicationBatchId.value = batchId
        phaseAccounts = retryAccounts
        handledAccountIds.clear()
        await appendBatchLog({ stage: '批次末尾发布重试', code: 'INFO_BATCH_CART_ROW_RETRY_STARTED',
          message: '本批其他发布任务已处理，开始重试商品行变化的原队列任务。' })
        const retries = await runSequentialSelectionBatch(retryAccounts, runAccount, onBatchAccountStatus, null, true)
        selectionRoundInterrupted = retries.some((item) => item.status === '失败' || item.status === '未执行' ||
          String(item.message ?? '').includes('账号浏览器关闭失败')) || manualPausePending()
        for (const result of retries) {
          const index = outcomes.findIndex((item) => item.accountId === result.accountId)
          if (index < 0) outcomes.push(result)
          else outcomes[index] = result
        }
      }
    }
    if (!selectionRoundInterrupted && allFirstSelectionPassesFinished() && !manualPausePending() &&
        !outcomes.some((item) => item.status === '失败' ||
      String(item.message ?? '').includes('账号浏览器关闭失败'))) {
      for (const outcome of outcomes) {
        const task = persistedAccounts.find((item) => item.accountId === outcome.accountId)
        if (!task || task.state !== 'needs_retry' || outcome.status !== '部分完成' ||
            requiresManualAccountRecovery(task) ||
            String(outcome.message ?? '').startsWith(COLLECTOR_WAIT_NOTICE)) continue
        const previousRound = Math.max(0, Number(task.sourcePoolState?.refillRound ?? 0) || 0)
        const navigationBlocked = toUserSelectionError(task.error).classification === 'BAIYING_NAVIGATION_BLOCKED'
        const items = task.completed ?? []
        const target = Math.max(1, Math.min(10, Number(contexts.get(task.accountId)?.settings.candidateLimit ?? 5) || 5))
        const round = previousRound + 1
        if (round > MAX_SELECTION_REFILL_ROUNDS) {
          await persistAccount(task, {
            sourcePoolState: { ...(task.sourcePoolState ?? { sources: {}, samePoolCount: 0 }),
              refillRetryAt: undefined, refillStartFailures: undefined, refillWaitingForSpeechModel: undefined }
          })
          await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', String(task.accountId)], {
            stage: '批次末尾补齐', code: 'WARNING_ACCOUNT_REFILL_LIMIT_REACHED',
            message: '已达到自动补齐上限，原缺额和检查点已保留。', detail: task.error
          })
          continue
        }
        const minutes = selectionRefillDelayMinutes(round) ?? 60
        const waitingOnPublication = !navigationBlocked && remainingBatchPublishSlots(items, target) === 0 &&
          !items.some(hasBatchVideoToPrepare) && !items.some(hasPreparedBatchVideo)
        const now = Date.now()
        const futureSchedules = items.filter((item) => item.publishQueueStatus === 'scheduled' ||
          item.publishQueueStatus === 'uploaded_waiting_publish' || item.publishCartRowRetryPending === true)
          .map((item) => Date.parse(String(item.publishScheduleAt ?? '')))
          .filter((time) => Number.isFinite(time) && time > now)
        if (waitingOnPublication && !futureSchedules.length &&
            items.some((item) => item.publishCartRowRetryFailed === true) &&
            !items.some((item) => item.publishCartRowRetryPending === true)) {
          await persistAccount(task, {
            sourcePoolState: { ...(task.sourcePoolState ?? { sources: {}, samePoolCount: 0 }),
              refillRetryAt: undefined, refillStartFailures: undefined }
          })
          continue
        }
        const nextTime = waitingOnPublication && futureSchedules.length
          ? Math.min(...futureSchedules) : now + (waitingOnPublication ? Math.max(60, minutes) : minutes) * 60_000
        const retryAt = new Date(nextTime).toISOString()
        const saved = await runRecovery(['account', 'update', '--batch-id', batchId,
          '--account-id', String(task.accountId)], {
          sourcePoolState: { ...(task.sourcePoolState ?? { sources: {}, samePoolCount: 0 }),
            refillRound: round, refillStartFailures: undefined, refillRetryAt: retryAt,
            refillWaitingForSpeechModel: false }
        })
        Object.assign(task, saved.account as SelectionRecoveryAccount)
        await runRecovery(['log', 'append', '--batch-id', batchId, '--account-id', String(task.accountId)], {
          stage: '批次末尾补齐', code: 'INFO_ACCOUNT_REFILL_SCHEDULED',
          message: `账号发布缺额已保存；第 ${round} 轮续跑安排在 ${retryAt}。`,
          detail: task.error || '按原筛选条件、原账号和原商品检查点补齐。'
        })
      }
    }
    const finalBatchState = getSelectionBatchFinalState(persistedAccounts)
    const allComplete = finalBatchState === 'completed'
    const terminalFailed = finalBatchState === 'failed'
    await runRecovery(['batch', 'update', '--batch-id', batchId, '--state', finalBatchState])
    const succeeded = outcomes.filter((item) => item.status === '完成').length
    const partial = outcomes.filter((item) => item.status === '部分完成').length
    const failed = outcomes.filter((item) => item.status === '失败')
    const skipped = outcomes.filter((item) => item.status === '未执行').length
    const waiting = persistedAccounts.filter((item) => item.state !== 'completed').length
    const confirmedCartProductKeys = new Set<string>()
    for (const account of persistedAccounts) {
      for (const item of account.completed ?? []) {
        const productId = String(item.productId ?? '').trim()
        if (item.cartAdded === true && productId) confirmedCartProductKeys.add(`${account.accountId}:${productId}`)
      }
    }
    const confirmedCartProductCount = confirmedCartProductKeys.size
    await appendBatchLog({
      stage: '批次结果',
      code: allComplete ? 'SUCCESS_BATCH_COMPLETED' : terminalFailed ? 'ERROR_BATCH_FAILED' : 'WARNING_BATCH_NEEDS_RETRY',
      message: `本轮结束：确认加车 ${confirmedCartProductCount} 个商品；完成 ${succeeded} 个账号，部分完成 ${partial} 个，失败 ${failed.length} 个，未执行 ${skipped} 个；${allComplete ? '批次已完成。' : terminalFailed ? '本批次已失败结束，原因已记录。' : `还有 ${waiting} 个账号待恢复。`}`
    })
    const refillingAccount = persistedAccounts.find((item) =>
      item.state === 'needs_retry' && item.stage === 'candidate_refilling'
    )
    notice.value = (allComplete ? '批次完成。' : terminalFailed ? '本批次失败结束，原因已记录，可修正后启动新批次。' : '批次已保存，尚有 ' + waiting + ' 个账号任务待恢复。') +
      '本批次账号 ' + outcomes.length + ' 个：完成 ' + succeeded +
      ' 个，部分完成 ' + partial + ' 个，失败 ' + failed.length + ' 个，未执行 ' + skipped + ' 个。' +
      '确认加入选品车 ' + confirmedCartProductCount + ' 个商品。' +
      outcomes.map((item) => item.accountName + '：' + item.status).join('；')
    const collectorWait = outcomes.find((item) => String(item.message ?? '').startsWith(COLLECTOR_WAIT_NOTICE))?.message
    if (collectorWait || refillingAccount?.error) notice.value += '；' + (collectorWait || refillingAccount?.error)
    const rateLimitedAccount = persistedAccounts.find((item) =>
      item.state === 'needs_retry' &&
      isBaiyingCooldownClassification(toUserSelectionError(item.error).classification)
    )
    const accountSwitchFailure = persistedAccounts.find((item) =>
      (item.state === 'failed' || requiresManualAccountRecovery(item)) && [
        'ACCOUNT_SWITCH_CAPTCHA', 'ACCOUNT_SWITCH_LOGIN', 'ACCOUNT_SWITCH_DISCONNECT', 'LOGIN_OR_PAGE_STATE_UNCONFIRMED',
        'SEARCHBOX_ZERO_EXHAUSTED', 'SEARCHBOX_CONTROL_EXHAUSTED', 'ACCOUNT_PERMISSION'
      ].includes(String(toUserSelectionError(item.error).classification ?? ''))
    )
    const filterApplyFailure = persistedAccounts.find((item) =>
      item.state === 'failed' && toUserSelectionError(item.error).classification === 'CATEGORY_FILTER_APPLY_FAILED'
    )
    const quotaFailure = persistedAccounts.find((item) =>
      (item.state === 'failed' || item.state === 'needs_retry') &&
      item.stage === 'quota_check' && /配额|额度/.test(item.error)
    )
    const blockReason = freshPublishRecoveryBlock({ accounts: persistedAccounts })
    if (blockReason) {
      error.value = blockReason
    } else if (rateLimitedAccount) {
      if (rateLimitedAccount.sourcePoolState?.refillRetryAt) {
        error.value = ''
        notice.value += `；账号「${rateLimitedAccount.accountName}」已安排 ${rateLimitedAccount.sourcePoolState.refillRetryAt} 补齐。`
      } else {
        error.value = rateLimitedAccount.error
      }
    } else if (accountSwitchFailure) {
      error.value = accountSwitchFailure.error
    } else if (filterApplyFailure) {
      error.value = filterApplyFailure.error
    } else if (quotaFailure) {
      error.value = `账号「${quotaFailure.accountName}」：${quotaFailure.error}`
    } else if (refillingAccount && partial === 1 && !failed.length) {
      error.value = ''
    } else if (partial || failed.length) {
      error.value = '失败和跳过原因已按批次、账号和商品记录；请展开下方“选品过程日志”查看处理结果与技术细节。'
    }
    selectionProgress.value = {
      ...selectionProgress.value!,
      state: terminalFailed ? 'failed' : 'finished',
      accountId: null,
      accountName: '',
      accountIndex: outcomes.length,
      accountTotal: outcomes.length,
      completedAccounts: outcomes.filter((item) => item.status !== '未执行').length,
      stage: allComplete ? '选品流程已结束' : terminalFailed ? '选品批次失败结束' : '本轮处理结束，部分账号待恢复',
      message: `已处理 ${outcomes.filter((item) => item.status !== '未执行').length}/${outcomes.length} 个账号；确认加入选品车 ${confirmedCartProductCount} 个商品；完成 ${succeeded}，部分完成 ${partial}，失败 ${failed.length}，未执行 ${skipped}。${terminalFailed ? '本批次已结束，无待恢复任务。' : ''}`,
      itemIndex: null,
      itemTotal: null,
      percent: allComplete ? 100 : null,
      resultSummary: quotaFailure
        ? `本批次确认加入选品车 ${confirmedCartProductCount} 个商品；账号「${quotaFailure.accountName}」配额检查：${quotaFailure.error}`
        : `本批次确认加入选品车 ${confirmedCartProductCount} 个商品。`
    }
    const latestAfterRun = await runRecovery(['batch', 'latest'])
    if (latestAfterRun.batch) {
      recoveryBatch.value = latestAfterRun.batch as SelectionRecoveryBatch
    } else {
      const recentAfterRun = await runRecovery(['batch', 'recent'])
      recoveryBatch.value = recentAfterRun.batch as SelectionRecoveryBatch | null
    }
    if (recoveryBatch.value) showSavedPoolCheckpoint(recoveryBatch.value)
    else candidatePoolProgress.value = null
    if (!allComplete && !terminalFailed && await pauseBatchAtSafeBoundary(batchId, '手动暂停于当前账号收尾后')) return
    restoreSelectionCooldown(recoveryBatch.value)
    const batchAfterRun = recoveryBatch.value
    const readyPoolAfterRun = batchAfterRun?.payload.candidatePool as BatchCandidatePool | undefined
    const collectingPoolCanResume = batchAfterRun && readyPoolAfterRun && readyPoolAfterRun.status === 'collecting'
      ? await canResumePendingCandidatePool(batchAfterRun, readyPoolAfterRun) : false
    if (batchAfterRun && readyPoolAfterRun && !loginPreflight.value &&
        (collectingPoolCanResume || hasStaleReadyPoolAccount(batchAfterRun, readyPoolAfterRun))) {
      scheduleCandidatePoolResume(batchAfterRun, readyPoolAfterRun)
    }
    if (refillingAccount && candidatePoolResumeTimer === null && !error.value) {
      error.value = refillingAccount.error || '候选池待补充，自动续采未安排；请查看采集来源日志。'
    }
    if (runLogWarning.value) notice.value += '；' + runLogWarning.value
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
    refillFailure = error.value
    const lastProgress = selectionProgress.value
    selectionProgress.value = {
      ...lastProgress!,
      state: 'failed',
      stage: lastProgress?.stage ? `失败于：${lastProgress.stage}` : '批次准备或执行失败',
      message: error.value,
      stepIndex: lastProgress?.stepIndex ?? null,
      stepTotal: lastProgress?.stepTotal ?? null,
      stepUnit: lastProgress?.stepUnit ?? '',
      itemIndex: lastProgress?.itemIndex ?? null,
      itemTotal: lastProgress?.itemTotal ?? null,
      percent: lastProgress?.percent ?? null
    }
  } finally {
    const pendingAutoResume = cooldownAutoResumeIntent.value
    if (!manualPausePending() && requestedAutoResumeBatchId && pendingAutoResume?.batchId === requestedAutoResumeBatchId &&
      pendingAutoResume.accountId === requestedAutoResumeAccountId && pendingAutoResume.phase === 'starting') {
      if (loginPreflight.value) {
        cooldownAutoResumeIntent.value = { ...pendingAutoResume, phase: 'blocked' }
        traceSelectionCooldown('renderer_auto_resume_blocked', requestedAutoResumeBatchId, {
          accountId: requestedAutoResumeAccountId, reason: 'manual_login_or_verification_required'
        })
      } else {
        const attempts = pendingAutoResume.attempts + 1
        if (attempts <= MAX_COOLDOWN_AUTO_RESUME_START_RETRIES) {
          const delayMs = Math.min(8_000, 1_000 * (2 ** (attempts - 1)))
          const retryAt = Date.now() + delayMs
          cooldownAutoResumeIntent.value = {
            ...pendingAutoResume, attempts, phase: 'pending', deadline: retryAt, retryAt,
            awaitingExpiryAck: false
          }
          autoResumeAccountId.value = pendingAutoResume.accountId
          armSelectionCooldown(Math.ceil(delayMs / 1000), retryAt)
          traceSelectionCooldown('renderer_auto_resume_retry_scheduled', requestedAutoResumeBatchId, {
            accountId: pendingAutoResume.accountId, attempts, maxAttempts: MAX_COOLDOWN_AUTO_RESUME_START_RETRIES,
            retryAt, delayMs
          })
        } else {
          cooldownAutoResumeIntent.value = { ...pendingAutoResume, attempts, phase: 'blocked' }
          const message = '冷却自动续选多次未能进入批次执行；待恢复检查点仍保留，请查看日志中的启动失败原因。'
          notice.value = message
          notifyGlobal(message, 'error')
          traceSelectionCooldown('renderer_auto_resume_retry_exhausted', requestedAutoResumeBatchId, {
            accountId: pendingAutoResume.accountId, attempts, maxAttempts: MAX_COOLDOWN_AUTO_RESUME_START_RETRIES,
            error: error.value || selectionProgress.value?.message || ''
          })
        }
      }
    }
    if (manualPauseRequested.value && (!activeSelectionRunBatchId.value || recoveryBatch.value?.state === 'completed')) {
      manualPauseRequested.value = false
    }
    if (requestedRefillBatchId && requestedRefillAccountId !== null && requestedRefillDeadline && !manualPausePending()) {
      try {
        const latest = await finishUnchangedSelectionRefill(
          requestedRefillBatchId, requestedRefillAccountId, requestedRefillDeadline, refillFailure, refillAccountStarted
        )
        if (latest) recoveryBatch.value = latest
      } catch (cause) {
        refillScheduleConfirmed = false
        clearSelectionRefillTimer()
        error.value = '补齐计时更新失败，已停止自动补齐：' + conciseFailureMessage(cause)
      }
    }
    activeSelectionRunBatchId.value = null
    livePublicationBatchId.value = null
    busy.value = false
    if (refillScheduleConfirmed && !manualPausePending() && !selectionViewUnmounted) scheduleSelectionRefill(recoveryBatch.value)
  }
}

let selectionStartUserInitiated = false
const runSelectionBatchOnce = createSingleFlight(runSelectionBatch)

function discardUnsavedAccountPaths(): void {
  accountDraft.browserProfilePath = savedAccountPaths.browserProfilePath
  accountDraft.downloadPath = savedAccountPaths.downloadPath
  error.value = ''
}

async function startSelectionFromButton(mode: 'pool' | 'selection' = 'selection'): Promise<void> {
  selectionWorkflowMode.value = mode
  clearCandidatePoolResumeTimer()
  if (accountPathsHaveUnsavedChanges.value) {
    if (accountId.value === null) {
      error.value = '请先选择账号，再开始选品。'
      return
    }
    if (!await saveAccount()) return
  }
  if (manualPausePending() && !await clearManualSelectionPause()) return
  await startSelection(true)
}

async function startSelection(userInitiated = false, scheduled = false): Promise<boolean> {
  if (manualPausePending()) return false
  if (!userInitiated && !scheduled && (!sessionSelectionBatchId ||
      recoveryBatch.value?.batchId !== sessionSelectionBatchId)) return false
  const autoStartBatchId = automaticResumeBatchId
  const autoStartAccountId = automaticResumeAccountId
  const intent = cooldownAutoResumeIntent.value
  const automaticStartMatchesIntent = Boolean(autoStartBatchId && autoStartAccountId !== null && intent &&
    intent.batchId === autoStartBatchId && intent.accountId === autoStartAccountId && intent.phase === 'starting')
  const automaticResumeIsDue = Boolean(automaticStartMatchesIntent && intent &&
    Date.now() >= Math.max(intent.deadline, intent.retryAt ?? 0))
  const refillAccount = recoveryBatch.value?.accounts.find((account) =>
    account.accountId === automaticRefillAccountId && account.state === 'needs_retry')
  const refillDeadline = Date.parse(refillAccount?.sourcePoolState?.refillRetryAt ?? '')
  const automaticRefillIsDue = Boolean(automaticRefillBatchId === recoveryBatch.value?.batchId &&
    Number.isFinite(refillDeadline) && refillDeadline <= Date.now())
  const deferAutomaticResume = (reason: string): void => {
    if (!automaticStartMatchesIntent || !intent) return
    cooldownAutoResumeIntent.value = { ...intent, phase: 'pending' }
    automaticResumeBatchId = null
    automaticResumeAccountId = null
    traceSelectionCooldown('renderer_auto_resume_deferred', intent.batchId, {
      accountId: intent.accountId, reason, busy: busy.value,
      cooldownRemaining: selectionCooldownRemaining.value,
      deadline: intent.deadline, retryAt: intent.retryAt ?? null
    })
  }
  if (busy.value) {
    deferAutomaticResume('busy_before_start_selection')
    return false
  }
  if (scheduled) selectionWorkflowMode.value = 'selection'
  if (selectionCooldownRemaining.value > 0 && !automaticResumeIsDue && !automaticRefillIsDue) {
    deferAutomaticResume('cooldown_countdown_not_ready')
    return false
  }
  if (automaticResumeIsDue) selectionCooldownRemaining.value = 0
  void window.api.selectionCooldown.cancel().catch(() => undefined)
  clearAutoResumeTimer()
  selectionCooldownArmed.value = false
  selectionCooldownDeadline = null
  if (automaticResumeBatchId === null) {
    autoResumeAccountId.value = null
    cooldownAutoResumeIntent.value = null
  }
  if (selectionCooldownTimer !== null) window.clearInterval(selectionCooldownTimer)
  selectionCooldownTimer = null
  selectionStartUserInitiated = userInitiated
  const preparingPool = selectionWorkflowMode.value === 'pool'
  const runPromise = runSelectionBatchOnce()
  // runSelectionBatch 在首个 await 前同步设置 busy。若账号路径未保存等
  // 前置校验直接返回，不能把“定时已处理”误报成“已启动”。
  const started = busy.value
  await runPromise
  // 一轮已启动不等于下一轮已排期；集中补回普通结束/提前返回时丢失的续采安排。
  if (started && !manualPausePending() && !selectionViewUnmounted && !busy.value && candidatePoolResumeTimer === null) {
    const batch = recoveryBatch.value
    const pool = batch?.payload.candidatePool as BatchCandidatePool | undefined
    if (batch && batch.batchId === sessionSelectionBatchId && batch.state === 'needs_retry' &&
        pool?.status === 'collecting' && (preparingPool || !hasStartedSelectionConsumer(batch))) {
      if (error.value) candidatePoolResumeStatus.value = '本轮未完成：' + conciseFailureMessage(error.value) + '；检查点已保留。'
      else if (await canResumePendingCandidatePool(batch, pool)) scheduleCandidatePoolResume(batch, pool)
      else candidatePoolResumeStatus.value = '自动续采未安排：当前采集需要人工确认，请查看本轮来源日志。'
    }
  }
  if (preparingPool && started && !manualPausePending() && !selectionViewUnmounted &&
      !busy.value && !loginPreflight.value && !error.value && selectionWorkflowMode.value === 'pool') {
    const batch = recoveryBatch.value
    const pool = batch?.payload.candidatePool as BatchCandidatePool | undefined
    if (batch && batch.batchId === sessionSelectionBatchId && batch.state === 'needs_retry' &&
        !batchIsManuallyPaused(batch) && pool && pool.target > 0 &&
        pool.sourceState.autoResumeAllowed !== false && candidatePoolRateLimitDeadline(pool) <= Date.now() &&
        eligibleBatchPoolRows(pool).length >= pool.target) {
      recoverySelectionBatchId.value = batch.batchId
      recoverySelectedAccountIds.value = batch.accounts
        .filter((account) => account.state !== 'completed' && !requiresManualAccountRecovery(account))
        .map((account) => account.accountId)
      if (recoverySelectedAccountIds.value.length) {
        clearCandidatePoolResumeTimer()
        selectionWorkflowMode.value = 'selection'
        automaticPoolResumeBatchId = batch.batchId
        try {
          await startSelection()
        } finally {
          if (automaticPoolResumeBatchId === batch.batchId) automaticPoolResumeBatchId = null
        }
      }
    }
  }
  return started
}

async function loadDailySelectionSchedule(): Promise<void> {
  const schedule = await window.api.selectionSchedule.get()
  savedDailySelectionScheduleEnabled = schedule.enabled
  dailySelectionSchedule.enabled = schedule.enabled
  dailySelectionSchedule.time = schedule.time
  dailySelectionSchedule.launchAtLogin = schedule.launchAtLogin
  dailySelectionSchedule.canLaunchAtLogin = schedule.canLaunchAtLogin
}

async function saveDailySelectionSchedule(): Promise<void> {
  if (dailySelectionSchedule.saving) return
  dailySelectionSchedule.saving = true
  error.value = ''
  try {
    const result = await window.api.selectionSchedule.save({
      enabled: dailySelectionSchedule.enabled,
      time: dailySelectionSchedule.time,
      launchAtLogin: dailySelectionSchedule.enabled && dailySelectionSchedule.launchAtLogin
    })
    if (!result.ok || !result.schedule) throw new Error(result.error || '定时选品设置保存失败。')
    savedDailySelectionScheduleEnabled = result.schedule.enabled
    dailySelectionSchedule.enabled = result.schedule.enabled
    dailySelectionSchedule.time = result.schedule.time
    dailySelectionSchedule.launchAtLogin = result.schedule.launchAtLogin
    dailySelectionSchedule.canLaunchAtLogin = result.schedule.canLaunchAtLogin
    notice.value = result.schedule.enabled
      ? `每日定时选品已启用，每天 ${result.schedule.time} 按当前已保存设置开始。`
      : '每日定时选品已关闭。'
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
  } finally {
    dailySelectionSchedule.saving = false
  }
}

function delayScheduledRetry(milliseconds: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, milliseconds))
}

function scheduledLoginBlockReason(): string | null {
  const preflightAccounts = loginPreflight.value?.accounts ?? []
  for (const account of preflightAccounts) {
    const platforms = [
      { name: '百应', state: account.baiying.state, message: account.baiying.message },
      { name: '抖音创作者中心', state: account.creatorCenter.state, message: account.creatorCenter.message }
    ]
    const blocked = platforms.find((platform) =>
      platform.state === 'login_required' || platform.state === 'verification_required' ||
      /(?:需要登录|尚未登录|未登录|登录失效|LOGIN REQUIRED|NOT LOGGED IN|验证码|人工验证|安全验证|CAPTCHA|VERIFICATION REQUIRED)/i.test(platform.message)
    )
    if (blocked) return `账号「${account.accountName}」的${blocked.name}需要登录或完成验证。`
  }

  const pendingErrors = recoveryBatch.value?.accounts
    .filter((account) => account.state !== 'completed')
    .map((account) => account.error || '') ?? []
  const details = [error.value, selectionProgress.value?.stage, selectionProgress.value?.message, ...pendingErrors]
    .filter(Boolean).join('\n')
  const classification = toUserSelectionError(details).classification
  if (classification === 'ACCOUNT_SWITCH_LOGIN' || classification === 'ACCOUNT_SWITCH_CAPTCHA' ||
      /(?:需要登录|尚未登录|未登录|登录失效|LOGIN REQUIRED|NOT LOGGED IN|验证码|人工验证|安全验证|CAPTCHA|VERIFICATION REQUIRED)/i.test(details)) {
    return '百应或创作者中心需要登录或完成验证。'
  }
  return null
}

function scheduledRetryDelay(attempt: number): number {
  const exponent = Math.min(4, Math.max(0, attempt - 1))
  return Math.min(SCHEDULED_RETRY_MAX_DELAY_MS, SCHEDULED_RETRY_BASE_DELAY_MS * (2 ** exponent))
}

async function traceScheduledRun(
  due: SelectionScheduleDue,
  stage: string,
  attempt?: number,
  delayMs?: number
): Promise<void> {
  await window.api.selectionSchedule.trace({ date: due.date, stage, attempt, delayMs }).catch(() => undefined)
}

async function isScheduledSelectionEnabled(): Promise<boolean> {
  try {
    return (await window.api.selectionSchedule.get()).enabled
  } catch {
    // 读取主进程状态短暂失败时，以最近一次加载的已保存值为准；未保存的开关编辑不影响运行中任务。
    return savedDailySelectionScheduleEnabled
  }
}

async function waitForScheduledRetry(milliseconds: number): Promise<void> {
  scheduledRetryWaiting.value = true
  try {
    const deadline = Date.now() + milliseconds
    let nextScheduleCheck = 0
    while (Date.now() < deadline) {
      if (manualPausePending()) return
      if (Date.now() >= nextScheduleCheck) {
        if (!(await isScheduledSelectionEnabled())) return
        nextScheduleCheck = Date.now() + 5_000
      }
      if (scheduledLoginBlockReason()) return
      await delayScheduledRetry(Math.min(1_000, Math.max(1, deadline - Date.now())))
    }
  } finally {
    scheduledRetryWaiting.value = false
  }
}

async function handleScheduledSelectionStart(due: SelectionScheduleDue): Promise<void> {
  if (!selectionInitialized.value || handledScheduledStartDates.has(due.date)) return
  if (automaticScheduledStartActive) {
    if (due.date !== activeScheduledStartDate &&
        (!queuedScheduledStart || queuedScheduledStart.date < due.date)) {
      queuedScheduledStart = due
    }
    return
  }
  handledScheduledStartDates.add(due.date)
  automaticScheduledStartActive = true
  activeScheduledStartDate = due.date
  let outcome: 'completed' | 'login-blocked' | 'disabled' | 'manual-paused' | 'failed' | null = null
  let attempts = 0
  let currentRunStarted = false
  const initialBatch = recoveryBatch.value
  let currentRunBatchId = initialBatch && ['in_progress', 'needs_retry'].includes(initialBatch.state)
    ? initialBatch.batchId : null
  try {
    while (!outcome) {
      let attemptCounted = false
      try {
        if (manualPausePending()) {
          outcome = 'manual-paused'
          notice.value = '本批次已手动暂停；每日定时续做等待点击“继续选品”。'
          break
        }
        const publishRecoveryBlock = freshPublishRecoveryBlock(recoveryBatch.value)
        if (publishRecoveryBlock) {
          outcome = 'failed'
          notice.value = `每日自动选品已暂停，等待核查：${publishRecoveryBlock}`
          await traceScheduledRun(due, 'publish_recovery_blocked', attempts)
          break
        }
        const scheduleEnabled = await isScheduledSelectionEnabled()
        if (!scheduleEnabled) {
          outcome = 'disabled'
          notice.value = '每日定时选品已关闭；停止本次自动运行。'
          await traceScheduledRun(due, 'schedule_disabled', attempts)
          break
        }

        const loginBlock = scheduledLoginBlockReason()
        if (loginBlock) {
          outcome = 'login-blocked'
          notice.value = `每日自动选品已暂停：${loginBlock}完成登录或验证后，可在此页重新检查并继续。`
          await traceScheduledRun(due, 'login_blocked', attempts)
          notifyGlobal(notice.value, 'error')
          break
        }
        // unknown / 页面未就绪不是明确的未登录状态；清除旧预检结果并在下一轮重新检查。
        if (loginPreflight.value) loginPreflight.value = null

        if (currentRunStarted && currentRunBatchId !== null &&
            recoveryBatch.value?.batchId === currentRunBatchId && recoveryBatch.value.state === 'completed') {
          outcome = 'completed'
          notice.value = `每日定时选品已完成（${due.date} ${due.time}）。`
          await traceScheduledRun(due, 'run_completed', attempts)
          break
        }

        if (busy.value) {
          if (selectionProgress.value?.state === 'running' && selectionProgress.value.mode === 'batch') {
            currentRunStarted = true
            currentRunBatchId = recoveryBatch.value?.batchId ?? currentRunBatchId
            notice.value = `每日计划已到；当前批次正在执行，完成后会自动检查结果并接续未完成项。`
          } else {
            notice.value = `每日计划已到；客户端正在处理其他操作，空闲后会自动开始选品。`
          }
          await waitForScheduledRetry(1_000)
          continue
        }

        if (selectionCooldownRemaining.value > 0) {
          const remaining = selectionCooldownRemaining.value
          notice.value = `百应冷却中，约 ${remaining} 秒后自动继续；当前批次检查点会保留。`
          await waitForScheduledRetry(Math.min(5_000, Math.max(1_000, remaining * 1_000)))
          continue
        }

        attempts += 1
        attemptCounted = true
        await traceScheduledRun(due, 'attempt_started', attempts)
        error.value = ''
        notice.value = `每日计划 ${due.time}：正在运行选品流程（第 ${attempts} 次尝试）。`
        const started = await startSelection(false, true)
        if (freshPublishRecoveryBlock(recoveryBatch.value)) continue
        if (manualPausePending()) {
          outcome = 'manual-paused'
          notice.value = '本批次已手动暂停；每日定时续做等待点击“继续选品”。'
          break
        }
        if (started) {
          currentRunStarted = true
          const latestBatch = recoveryBatch.value
          if (latestBatch && (latestBatch.batchId !== initialBatch?.batchId || currentRunBatchId === latestBatch.batchId)) {
            currentRunBatchId = latestBatch.batchId
          }
        }

        const postRunLoginBlock = scheduledLoginBlockReason()
        if (postRunLoginBlock) {
          outcome = 'login-blocked'
          notice.value = `每日自动选品已暂停：${postRunLoginBlock}完成登录或验证后，可在此页重新检查并继续。`
          await traceScheduledRun(due, 'login_blocked', attempts)
          notifyGlobal(notice.value, 'error')
          break
        }
        if (started && currentRunBatchId !== null &&
            recoveryBatch.value?.batchId === currentRunBatchId && recoveryBatch.value.state === 'completed') {
          outcome = 'completed'
          notice.value = `每日定时选品已完成（${due.date} ${due.time}）。`
          await traceScheduledRun(due, 'run_completed', attempts)
          break
        }

        const delayMs = scheduledRetryDelay(attempts)
        const delaySeconds = Math.ceil(delayMs / 1_000)
        const reason = error.value || selectionProgress.value?.message || '流程尚未完成，待恢复检查点已保留'
        const retryMessage = `每日选品第 ${attempts} 次未完成：${reason}。检查点已保留，${delaySeconds} 秒后自动继续。`
        notice.value = retryMessage
        if (selectionProgress.value) {
          selectionProgress.value = {
            ...selectionProgress.value,
            state: 'running', stage: '等待定时自动续跑', message: retryMessage, percent: null
          }
        }
        await traceScheduledRun(due, 'retry_scheduled', attempts, delayMs)
        const retryBatchId = recoveryBatch.value?.batchId
        if (retryBatchId) {
          await runRecovery(['log', 'append', '--batch-id', retryBatchId, '--account-id', '0'], {
            stage: '定时自动续跑', code: 'INFO_SCHEDULED_AUTO_RETRY',
            message: `本次处理未完成，${delaySeconds} 秒后继续尝试（第 ${attempts} 次）。`,
            detail: error.value || selectionProgress.value?.message || ''
          }).catch(() => undefined)
        }
        if (attempts === 1 || attempts % 5 === 0) notifyGlobal(retryMessage, 'error')
        await waitForScheduledRetry(delayMs)
      } catch (cause) {
        if (manualPausePending()) {
          outcome = 'manual-paused'
          notice.value = '本批次已手动暂停；每日定时续做等待点击“继续选品”。'
          break
        }
        error.value = `每日定时选品本轮遇到错误：${String(cause instanceof Error ? cause.message : cause)}`
        const loginBlock = scheduledLoginBlockReason()
        if (loginBlock) {
          outcome = 'login-blocked'
          notice.value = `每日自动选品已暂停：${loginBlock}完成登录或验证后，可在此页重新检查并继续。`
          await traceScheduledRun(due, 'login_blocked', attempts)
          notifyGlobal(notice.value, 'error')
          break
        }
        if (!attemptCounted) attempts += 1
        const delayMs = scheduledRetryDelay(attempts)
        const retryMessage = `${error.value}；${Math.ceil(delayMs / 1_000)} 秒后自动重试，定时选品保持运行。`
        notice.value = retryMessage
        await traceScheduledRun(due, 'attempt_error', attempts, delayMs)
        await traceScheduledRun(due, 'retry_scheduled', attempts, delayMs)
        if (attempts === 1 || attempts % 5 === 0) notifyGlobal(retryMessage, 'error')
        await waitForScheduledRetry(delayMs)
      }
    }
  } finally {
    scheduledRetryWaiting.value = false
    automaticScheduledStartActive = false
    activeScheduledStartDate = null
    if (outcome === 'completed' || outcome === 'login-blocked' || outcome === 'disabled') {
      emit('scheduled-start-handled', due.date, outcome)
    } else {
      // 非终态不能消耗定时计划；清掉页面去重标记后由主进程再次投递。
      handledScheduledStartDates.delete(due.date)
      if (outcome) emit('scheduled-start-handled', due.date, outcome)
    }
    const queued = queuedScheduledStart
    queuedScheduledStart = null
    if (queued) void handleScheduledSelectionStart(queued)
  }
}

watch(busy, (value) => {
  if (!value) void resumeResourceWaitingSelection().catch((cause) => {
    runLogWarning.value = '页面资源恢复后的批次接续未完成：' + conciseFailureMessage(cause)
  })
})

watch(() => props.scheduledStart, (due) => {
  if (due) void handleScheduledSelectionStart(due)
})
watch(selectionInitialized, (ready) => {
  if (ready && props.scheduledStart) void handleScheduledSelectionStart(props.scheduledStart)
})

watch(accountId, () => {
  candidates.value = []
  categoryRecommendations.value = []
  previewAccountId.value = null
  candidateSelectionCustomized.value = false
  previewCandidatePool.value = null
  previewCandidatePoolCount.value = 0
})
watch([activeTab, accountId, editingAccountPublishTargets], ([tab, , editingTargets]) => {
  if (!editingTargets && selectionUiDataReady.value && (props.active || props.dialogOnly) && tab === '账号个性化') {
    readVisibleAccountSettings()
  }
})
watch([editingAccountPublishTargets, () => props.active], ([editingTargets, active]) => {
  if (editingTargets && active) void loadAccountPublishTargets()
}, { immediate: true })
watch([() => props.active, selectionInitialized], ([active, initialized]) => {
  if (active && initialized) void ensureSelectionUiData()
})

useAppRefresh(async () => {
  if ((!props.active && !(props.dialogOnly && selectionSettingsDialogOpen.value)) || busy.value) return
  await Promise.all([refreshSelectionAccounts(false), loadSavedLocalPools()])
})
onMounted(async () => {
  selectionViewUnmounted = false
  if (!props.dialogOnly) stopSelectionCooldownExpired = window.api.selectionCooldown.onExpired(onSelectionCooldownExpired)
  window.addEventListener('focus', handleSelectionViewVisibilityChange)
  document.addEventListener('visibilitychange', handleSelectionViewVisibilityChange)
  stopSelectionProgress = window.api.browser.onSelectionProgress((event) => {
    // 回执不能进入可合并的进度队列，否则后续提示会覆盖尚未显示的成功事件。
    recordLiveCartReceipt(event)
    queueSelectionProgressUpdate(() => {
      const current = selectionProgress.value
      if (!current || current.state !== 'running') return
      if (current.accountId !== null && current.accountId !== event.accountId) return
      const productProgress = Boolean(event.productId) || event.stage === '核验并处理选中商品' || event.stage === '选中商品处理结果已返回'
      const itemPercent = productProgress && Number.isInteger(event.index) && Number.isInteger(event.total) && (event.total ?? 0) > 0
        ? Math.floor(Math.max(0, Math.min(event.total ?? 0, (event.index ?? 0) - 1)) * 100 / (event.total ?? 1))
        : null
      reportSelectionProgress(event.accountId, liveConsumerStage(event.stage), {
        state: 'running',
        message: event.message ?? '',
        stepIndex: productProgress ? null : event.index ?? null,
        stepTotal: productProgress ? null : event.total ?? null,
        stepUnit: productProgress ? '' : event.unit ?? '',
        itemIndex: productProgress ? event.index ?? null : null,
        itemTotal: productProgress ? event.total ?? null : null,
        percent: event.percent ?? itemPercent,
        indeterminate: event.indeterminate === true
      })
    })
  })
  stopAutoPublishProgress = window.api.publish.onProgress((event) => {
    const batch = recoveryBatch.value
    if (event.queueId && event.accountId && batch?.batchId === sessionSelectionBatchId &&
        event.classification === 'BROWSER_PAGE_LIMIT' &&
        (event as unknown as Record<string, unknown>).resourceAutoResume === true &&
        batch.accounts.some((account) => account.accountId === event.accountId &&
          account.completed?.some((item) => item.publishQueueTaskId === event.queueId))) {
      resourceRecoveryQueues.set(event.queueId, { batchId: batch.batchId, accountId: event.accountId, ready: false })
    }
    const resourceWait = event.queueId ? resourceRecoveryQueues.get(event.queueId) : undefined
    if (resourceWait && event.accountId === resourceWait.accountId && event.state === 'succeeded' && event.stage === '发布成功') {
      resourceWait.ready = true
      void resumeResourceWaitingSelection().catch((cause) => {
        runLogWarning.value = '页面资源恢复后的批次接续未完成：' + conciseFailureMessage(cause)
      })
    }
    queueSelectionProgressUpdate(() => {
      const current = selectionProgress.value
      if (!current || current.state !== 'running' || current.accountId !== event.accountId ||
        activeAutoPublishQueueId === null || activeAutoPublishQueueId !== event.queueId) return
      reportSelectionProgress(event.accountId ?? current.accountId!, event.stage, {
        state: 'running',
        message: event.message || event.stage,
        itemIndex: current.itemIndex,
        itemTotal: current.itemTotal,
        percent: typeof event.percent === 'number' ? event.percent : null,
        indeterminate: event.indeterminate === true
      })
    })
  })
  busy.value = true
  try {
    defaultDownloadRoot.value = await window.api.dir.getDownloadDir()
    await Promise.all([loadDailySelectionSchedule(), loadGlobal(), loadAccounts()])
    if (props.active || props.dialogOnly) await ensureSelectionUiData()
    await loadRecoveryStatus()
  } catch (cause) {
    error.value = String(cause instanceof Error ? cause.message : cause)
  } finally {
    busy.value = false
    selectionInitialized.value = true
  }
})

onUnmounted(() => {
  selectionViewUnmounted = true
  resourceRecoveryQueues.clear()
  savedPoolItemsRequest += 1
  stopSelectionProgress?.()
  stopAutoPublishProgress?.()
  stopSelectionCooldownExpired?.()
  window.removeEventListener('focus', handleSelectionViewVisibilityChange)
  document.removeEventListener('visibilitychange', handleSelectionViewVisibilityChange)
  stopSelectionCooldownTicker()
  if (selectionProgressFlushTimer !== null) window.clearTimeout(selectionProgressFlushTimer)
  selectionProgressFlushTimer = null
  pendingSelectionProgressUpdate = null
  clearAutoResumeTimer()
  clearCandidatePoolResumeTimer()
  clearSelectionRefillTimer()
})

</script>

<template>
  <section v-if="props.dialogOnly" class="account-settings-mask" @click.self="closeDialog">
    <div class="account-settings-dialog" role="dialog" aria-modal="true" :aria-label="`选品设置 — ${accounts.find((item) => item.id === accountId)?.name ?? '账号'}`">
      <header class="account-settings-head">
        <div>
          <h2>选品设置 — {{ accounts.find((item) => item.id === accountId)?.name ?? '账号' }}</h2>
          <p>可以沿用通用类目策略、自动推荐或手动指定类目；此处还可调整筛选条件、路径和每日限额。</p>
        </div>
        <div class="account-settings-head-actions">
          <button class="btn" :disabled="busy || accountId === null" @click="openAccountBaiying">打开百应</button>
          <button class="btn" :disabled="busy || accountId === null" @click="refreshAccountCategories">刷新类目</button>
          <button class="btn" :disabled="busy" aria-label="关闭选品设置" @click="closeDialog">×</button>
        </div>
      </header>
      <div class="account-settings-body">
        <p v-if="notice" class="notice">{{ selectionNoticePresentation.userMessage }}</p>
        <details v-if="notice && selectionNoticePresentation.diagnostic" class="selection-diagnostic">
          <summary>查看诊断详情</summary><pre>{{ selectionNoticePresentation.diagnostic }}</pre>
        </details>
        <p v-if="error" class="error">{{ selectionErrorPresentation.userMessage }}</p>
        <details v-if="error && selectionErrorPresentation.diagnostic" class="selection-diagnostic">
          <summary>查看诊断详情</summary><pre>{{ selectionErrorPresentation.diagnostic }}</pre>
        </details>
        <p class="hint">账号可沿用通用模式，或单独切换到品类模式；品类模式保留原来的自动推荐和手动类目筛选。</p>
        <section class="card">
          <div class="section-title">
            <h2>类目选择</h2>
            <span class="muted">账号可单独覆盖通用设置</span>
          </div>
          <div class="category-mode-options" role="group" aria-label="账号选品模式">
            <label><input v-model="accountDraft.selectionMode" type="radio" name="account-selection-mode" value="inherit" :disabled="busy"> 沿用默认类目设置</label>
            <label><input v-model="accountDraft.selectionMode" type="radio" name="account-selection-mode" value="general" :disabled="busy"> 全部类目（可排除）</label>
            <label><input v-model="accountDraft.selectionMode" type="radio" name="account-selection-mode" value="category" :disabled="busy"> 按类目选品</label>
          </div>
          <p v-if="accountDraft.selectionMode === 'inherit'" class="hint">当前通用模式：{{ global.selectionMode === 'category' ? '品类模式' : '通用数据模式（全部类目，排除 ' + selectedCategoryCount(global.excludedCategorySelection) + ' 个类目）' }}。</p>
          <p v-else-if="accountDraft.selectionMode === 'general'" class="hint">该账号使用通用数据模式，并应用本账号设置中的 {{ selectedCategoryCount(accountDraft.excludedCategorySelection) }} 个排除类目。</p>
          <p v-else class="hint">该账号使用品类模式；下方排除类目会在选定的品类范围内继续生效。</p>
          <details v-if="accountDraft.selectionMode !== 'inherit'" class="category-picker">
            <summary>排除类目（本账号）· 已选 {{ selectedCategoryCount(accountDraft.excludedCategorySelection) }} 项</summary>
            <p class="hint">可为当前账号勾选多个类目。点“展开下级”浏览子类目。全选、反选和清空只影响当前列显示的类目。排除三级时按其二级父类目整支排除。</p>
            <div class="category-grid">
              <div v-for="(group, index) in [level1Options, accountExcludedLevel2Options, accountExcludedLevel3Options]" :key="index" class="category-level">
                <label>{{ ['排除一级类目', '排除二级类目', '排除三级类目'][index] }}</label>
                <div class="category-options">
                  <div v-for="item in group" :key="item.id" class="category-option">
                    <label>
                    <input
                      type="checkbox"
                      :checked="accountDraft.excludedCategorySelection[(['level1', 'level2', 'level3'][index] as CategoryLevel)].includes(item.id)"
                      :disabled="busy"
                      @change="toggleExcludedCategory(item.id, (['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', ($event.target as HTMLInputElement).checked)"
                    >
                    <span>{{ item.name }}</span>
                    </label>
                    <button v-if="index < 2" type="button" :disabled="busy" @click="showExcludedCategoryChildren(item.id, (['level1', 'level2'][index] as CategoryLevel), 'account')">展开下级</button>
                  </div>
                  <div v-if="!group.length" class="category-empty">{{ index === 0 ? '登录百应后等待类目捕获' : '请在上一级点击“展开下级”' }}</div>
                </div>
                <div class="mini-actions">
                  <button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'all')">全选</button>
                  <button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'invert')">反选</button>
                  <button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'clear')">清空</button>
                </div>
              </div>
            </div>
          </details>
          <template v-if="accountDraft.selectionMode === 'category' || (accountDraft.selectionMode === 'inherit' && global.selectionMode === 'category')">
          <div class="category-mode-options" role="group" aria-label="账号品类筛选策略">
            <label><input v-model="accountDraft.categoryMode" type="radio" name="account-category-mode" value="inherit" :disabled="busy"> 沿用通用设置</label>
            <label><input v-model="accountDraft.categoryMode" type="radio" name="account-category-mode" value="auto" :disabled="busy"> 自动推荐</label>
            <label><input v-model="accountDraft.categoryMode" type="radio" name="account-category-mode" value="manual" :disabled="busy"> 手动选择类目</label>
          </div>
          <p v-if="accountDraft.categoryMode === 'inherit'" class="hint">
            当前沿用通用设置：{{ global.selectionMode !== 'category' ? '通用数据模式，排除 ' + selectedCategoryCount(global.excludedCategorySelection) + ' 个类目' : global.categoryMode === 'manual' ? '手动筛选 ' + selectedCategoryCount(global.categorySelection) + ' 个类目' : '按百应当前可见高分商品自动推荐重点类目' }}。
          </p>
          <p v-else-if="accountDraft.categoryMode === 'auto'" class="hint">系统只分析热点趋势、联盟榜单等当前可见商品，并自动推荐重点类目。</p>
          <template v-else>
            <p class="hint">勾选的一级、二级或三级类目均可作为范围；程序只筛当前可见商品，不会按类目搜索或翻页。已选 {{ selectedCategoryCount(accountDraft.categorySelection) }} 项。</p>
          <div class="category-grid">
            <div v-for="(group, index) in [level1Options, accountLevel2Options, accountLevel3Options]" :key="index" class="category-level">
              <label>{{ ['一级类目', '二级类目', '三级类目'][index] }}</label>
              <div class="category-options">
                <label v-for="item in group" :key="item.id" class="category-option">
                  <input
                    type="checkbox"
                    :checked="accountDraft.categorySelection[(['level1', 'level2', 'level3'][index] as CategoryLevel)].includes(item.id)"
                    :disabled="busy"
                    @change="toggleCategory(item.id, (['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', ($event.target as HTMLInputElement).checked)"
                  >
                  <span>{{ item.name }}</span>
                </label>
                <div v-if="!group.length" class="category-empty">{{ index === 0 ? '暂无本地类目；登录百应后刷新' : '请先选择上一级类目' }}</div>
              </div>
              <div class="mini-actions">
                <button :disabled="busy || !group.length" @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'all')">全选</button>
                <button :disabled="busy || !group.length" @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'invert')">反选</button>
                <button :disabled="busy" @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'clear')">清空</button>
              </div>
            </div>
          </div>
          </template>
          </template>
        </section>
        <section class="card">
          <h2>此账号的本批发布目标</h2>
          <div class="form-grid">
            <label>本批发布条数
              <input
                :value="accountPublishTargetOverride ?? ''" type="number" min="1" max="10" step="1"
                :placeholder="'默认 ' + global.candidateLimit + ' 条'" :disabled="busy"
                @input="accountPublishTargetOverride = ($event.target as HTMLInputElement).value === '' ? null : ($event.target as HTMLInputElement).valueAsNumber"
              >
            </label>
          </div>
          <p class="hint">留空时继承默认发布目标 {{ global.candidateLimit }} 条。</p>
        </section>
        <section class="card">
          <h2>此账号的每日发布上限</h2>
          <label class="check-row account-filter-toggle">
            <input v-model="accountDraft.dailyQuotaOverride.enabled" type="checkbox" :disabled="busy">
            单独设置此账号的每日限额
          </label>
          <div class="form-grid">
            <label>每日发布条数<input v-model.number="accountDraft.dailyQuotaOverride.perAccountVideos" type="number" min="1" :disabled="busy || !accountDraft.dailyQuotaOverride.enabled"></label>
          </div>
          <p class="hint">关闭时继承每日发布 {{ global.quota.perAccountVideos }} 条。额度用于排期和发布，已加车商品按原任务续做。</p>
        </section>
        <section class="card">
          <label class="check-row account-filter-toggle">
            <input type="checkbox" :checked="accountFilterOverridesEnabled" :disabled="busy" @change="setAccountFilterOverrides(($event.target as HTMLInputElement).checked)">
            为此账号单独配置选品筛选条件
          </label>
          <p class="hint">关闭时继承通用筛选条件。屏蔽词始终全局生效，执行设置保持通用。</p>
          <SelectionFilterEditor
            v-if="accountFilterOverridesEnabled"
            v-model="accountFilterDraft"
            title="账号选品条件"
            :filter-groups="filterGroups"
            :feature-options="featureOptions"
            :rank-category-options="quotaCategoryOptions"
            :filter-catalog-updated-at="filterCatalogUpdatedAt"
            :disabled="busy"
            :show-target="false"
            :show-sync="true"
            :syncing="busy"
            @sync="refreshFilterCatalog"
          />
          <p v-else class="account-inherit-state">当前账号继承通用筛选设置。</p>
        </section>
        <section class="card">
          <h2>账号路径</h2>
          <label class="path-field">视频保存位置<div><input v-model="accountDraft.downloadPath" :disabled="busy" placeholder="留空使用软件默认位置"><button class="btn" :disabled="busy" @click="chooseDownloadPath">选择文件夹</button><button class="btn" :disabled="busy" @click="accountDraft.downloadPath = ''">恢复默认</button></div></label>
          <details class="compact-help browser-profile-advanced" :open="Boolean(accountDraft.browserProfilePath) || undefined"><summary>浏览器登录资料（{{ accountDraft.browserProfilePath ? '已自定义' : '使用默认' }}，一般无需修改）</summary>
            <label class="path-field">浏览器登录资料文件夹<div><input v-model="accountDraft.browserProfilePath" :disabled="busy" placeholder="留空使用软件默认位置"><button class="btn" :disabled="busy" @click="chooseProfilePath">选择文件夹</button><button class="btn" :disabled="busy" @click="accountDraft.browserProfilePath = ''">恢复默认</button></div></label>
            <p class="hint">这里不是视频保存位置。自定义文件夹必须包含 Chrome 的 Default 文件夹；不确定时请点“恢复默认”。</p>
          </details>
          <p v-if="accountPathsHaveUnsavedChanges" class="hint warning">路径有未保存修改；新批次仍会使用上次保存的目录。点击下方“保存”后才生效；已有素材不会移动，已开始处理的恢复批次沿用原路径。</p>
          <p class="hint warning">百应、抖音授权与账号自动操作共用该账号 profile。自定义目录必须包含 Default；路径变更后先保存，再刷新类目或打开授权。账号下载目录与其他账号隔离。</p>
        </section>
      </div>
      <footer class="account-settings-foot">
        <button class="btn" :disabled="busy" @click="closeDialog">取消</button>
        <button class="btn primary" :disabled="busy || !accountSettingsReady" @click="saveAccount">{{ busy ? '保存中…' : '保存' }}</button>
      </footer>
    </div>
  </section>

  <section v-else-if="props.active && !selectionUiDataReady" class="selection-page">
    <p class="hint">正在读取选品设置…</p>
  </section>
  <section v-else-if="props.active" class="selection-page">
    <Teleport to="body">
      <div v-if="selectionSettingsDialogOpen" class="selection-settings-dialog-backdrop" @click="closeSelectionSettingsDialog" @keydown.esc.window.stop="closeSelectionSettingsDialog"></div>
    </Teleport>
    <header class="page-head" data-workspace-section="selection-progress">
      <div>
        <h1>开始选品</h1>
        <p>
          候选池 {{ candidatePoolProgress?.count ?? activeQuotaPool?.rows.length ?? 0 }} / {{ candidatePoolProgress?.target || activeQuotaPool?.target || global.candidatePoolTarget }} 件
          <template v-if="selectionProgress?.accountName"> · {{ selectionProgress.accountName }}</template>
          <template v-if="selectionProgress?.stage"> · {{ selectionProgress.stage }}</template>
          <template v-if="candidatePoolNextReadAt"> · 下次采集 {{ new Date(candidatePoolNextReadAt).toLocaleTimeString() }}</template>
        </p>
      </div>
      <div class="head-actions">
        <button class="btn" type="button" :disabled="busy || manualPauseSaving || scheduledRetryWaiting || selectionCooldownRemaining > 0" @click="startSelectionFromButton('pool')">准备候选池（慢速）</button>
        <button class="btn" type="button" data-workspace-section-trigger="selection-daily selection-accounts" data-workspace-section-stage="0" @click="selectionDetailsOpen = true">批次与定时</button>
        <button class="btn" type="button" :disabled="busy" data-workspace-section-trigger="selection-settings" data-workspace-section-stage="0" @click="openSelectionSettingsDialog">选品设置</button>
        <button v-if="(busy && selectionProgress?.mode === 'batch' && selectionProgress?.state === 'running') || (!busy && recoveryBatch?.state === 'needs_retry') || manualPausePending()" class="btn selection-pause-action" type="button" :disabled="manualPausePending() || manualPauseSaving" @click="requestManualSelectionPause">
          {{ manualPausePending() ? (busy ? '正在安全暂停…' : '已暂停选品') : '暂停选品' }}
        </button>
        <button v-if="recoveryBatch?.state === 'needs_retry'" class="btn selection-end-action" type="button" :disabled="busy || scheduledRetryWaiting || manualPauseSaving" @click="abandonStaleBatch">结束上一批次</button>
        <button class="btn primary" :disabled="busy || manualPauseSaving || scheduledRetryWaiting || selectionCooldownRemaining > 0 || (recoveryBatch?.state === 'needs_retry' && selectedRecoveryAccounts.length === 0)" @click="startSelectionFromButton('selection')">
          {{ selectionCooldownRemaining > 0 ? `冷却中（${selectionCooldownRemaining} 秒）` : accountPathsHaveUnsavedChanges ? '保存设置并开始选品' : recoveryBatch?.state === 'needs_retry' ? '继续选品' : '开始选品' }}
        </button>
      </div>
    </header>
    <div v-if="manualPausePending()" class="selection-manual-pause-banner" role="status">
      {{ busy ? '已请求安全暂停。当前操作返回并保存检查点后，会关闭账号浏览器并停止下一步。' : '本批次已手动暂停；冷却和每日计划不会自动续做。点击“继续选品”恢复。' }}
    </div>
    <div v-if="accountPathsHaveUnsavedChanges" class="selection-path-warning" role="status">
      <span>账号路径有改动。点击上方按钮会先保存，再开始选品；如果路径填错，可撤销本次修改。</span>
      <button class="btn" type="button" :disabled="busy" @click="discardUnsavedAccountPaths">撤销路径修改</button>
    </div>
    <p v-if="error" class="error selection-top-feedback" role="alert">{{ selectionErrorPresentation.userMessage }}</p>
    <p v-else-if="notice" class="notice selection-top-feedback" role="status">{{ selectionNoticePresentation.userMessage }}</p>
    <div class="selection-list-toolbar" role="group" aria-label="候选商品列表">
      <button class="btn" type="button" :class="{ active: selectionListView === 'current' }" :aria-pressed="selectionListView === 'current'"
        data-workspace-section-trigger="selection-pools" data-workspace-section-stage="0" @click="showSelectionList('current')">当前候选</button>
      <button class="btn" type="button" aria-haspopup="dialog" @click="openAccountSelection()">账号选品与补品</button>
      <button class="btn" type="button" :class="{ active: selectionListView === 'history' }" :aria-pressed="selectionListView === 'history'" @click="showSelectionList('history')">历史池</button>
      <button v-if="selectionListView === 'preview' || candidates.length" class="btn" type="button" :class="{ active: selectionListView === 'preview' }"
        :aria-pressed="selectionListView === 'preview'" @click="showSelectionList('preview')">预览（{{ candidates.length }}）</button>
      <button class="btn selection-preview-action" type="button" :disabled="busy" @click="previewSettingsCandidates">预览候选</button>
    </div>
    <div class="selection-list-region" data-workspace-section="selection-pools">
        <section v-if="selectionListView === 'current'" class="card selection-list-panel" aria-label="当前批次候选池商品">
          <BatchFilterSummary v-if="recoveryBatch" :batch="recoveryBatch" />
          <label class="active-pool-search">搜索商品 ID 或名称
            <input v-model="activePoolSearch" type="search" placeholder="输入商品 ID 或名称">
          </label>
          <p v-if="!activePoolFilteredItems.length" class="selection-list-empty">{{ activePoolSearch ? '没有找到匹配的商品。' : '当前批次还没有已保存的候选商品。' }}</p>
          <ul
            v-else ref="activePoolList" class="saved-pool-items active-pool-items"
            :style="{ '--active-pool-row-height': activePoolRowHeight + 'px' }"
            aria-label="本页候选商品" tabindex="0" @scroll.passive="onActivePoolScroll"
          >
            <li
              v-if="activePoolWindow.start" class="active-pool-spacer" aria-hidden="true"
              :style="{ height: activePoolWindow.start * activePoolRowHeight + 'px' }"
            ></li>
            <li
              v-for="(item, index) in activePoolWindow.items" :key="item.productId" class="active-pool-row"
              :aria-posinset="activePoolWindow.start + index + 1" :aria-setsize="activePoolPageItems.length"
            >
              <ProductSummary compact details :product-id="item.productId" :title="item.title" :cover-url="item.coverUrl"
                :source="localPoolSourceLabels[item.sourceKey ?? ''] ?? item.sourceKey ?? '来源未采集'"
                :metrics="candidateSummaryMetrics(item)" @details="openCandidateDetails(item, $event)" />
            </li>
            <li
              v-if="activePoolWindow.trailingRows" class="active-pool-spacer" aria-hidden="true"
              :style="{ height: activePoolWindow.trailingRows * activePoolRowHeight + 'px' }"
            ></li>
          </ul>
          <ProductListPageSize label="当前候选" :size="activePoolPageSize" :page="activePoolPage" :total="activePoolFilteredItems.length" show-range @update:size="applyActivePoolPageSize" @update:page="activePoolPage = $event" />
        </section>
        <section v-if="selectionListView === 'history'" class="card saved-local-pools selection-list-panel" aria-label="本机已有候选池">
          <div class="selection-history-tools">
            <button v-if="savedPoolBrowserBatchId" class="btn" type="button" @click="closeSavedPoolBrowser">返回历史批次</button>
            <button v-else class="btn" type="button" :disabled="busy || savedLocalPoolLoading" @click="loadSavedLocalPools">刷新候选池</button>
            <button v-if="savedPoolBrowserBatchId" class="btn" type="button" aria-haspopup="dialog"
              @click="openAccountSelection(savedPoolBrowserBatchId)">本批账号选品与补品</button>
            <form v-if="savedPoolBrowserBatchId" class="saved-pool-search" @submit.prevent="loadSavedPoolItems(1)">
              <input v-model="savedPoolSearch" type="search" aria-label="按商品 ID 或名称搜索候选池" placeholder="搜索商品 ID 或名称">
              <button class="btn" type="submit" :disabled="savedPoolItemsLoading">搜索</button>
            </form>
          </div>
          <div v-if="!savedPoolBrowserBatchId" class="selection-list-scroll" tabindex="0" aria-label="历史候选批次">
          <p v-if="savedLocalPoolLoading" class="hint">正在读取本机候选池…</p>
          <p v-else-if="!savedLocalPools.length" class="hint">本机还没有已保存商品的候选池。</p>
          <article v-for="pool in savedLocalPools.slice(0, 3)" :key="pool.batchId" class="saved-local-pool">
            <div class="saved-local-pool-heading">
              <div>
                <strong>{{ pool.status === 'ready' ? '原池曾达标' : '原池采集中' }} · 历史保存 {{ pool.count + pool.pendingRevalidationCount }} 件 / 原目标 {{ pool.target }} 件</strong>
                <span>原池当前计数 {{ pool.count }} 件 · 24 小时内采集 {{ pool.recentCount }} 件 · {{ pool.mode === 'quota' ? '按来源与类目配额' : '总数目标' }}</span>
                <small>佣金 {{ pool.minimumCommissionRate ?? '不限' }}%–{{ pool.maximumCommissionRate ?? '不限' }}% · 排除类目 {{ pool.excludedCategoryCount }} 项</small>
                <small>采集于 {{ pool.capturedAt ? new Date(pool.capturedAt).toLocaleString('zh-CN') : '时间未知' }} · 原批次 {{ pool.batchId }}</small>
              </div>
              <button class="btn primary" type="button" :disabled="busy || savedLocalPoolLoading || pool.count + pool.pendingRevalidationCount < 1 || ['in_progress', 'needs_retry'].includes(recoveryBatch?.state ?? '')" @click="useSavedLocalPool(pool)">使用此池继续选品</button>
            </div>
            <div class="saved-local-pool-meter" :aria-label="`原批次已存 ${pool.count} 件，原目标 ${pool.target} 件`">
              <span :style="{ width: `${Math.min(100, Math.round(pool.count / Math.max(1, pool.target) * 100))}%` }"></span>
            </div>
            <div class="saved-local-pool-sources">
              <div v-for="(count, source) in pool.sourceCounts" :key="source">
                <span>{{ localPoolSourceLabels[source] ?? source }} {{ count }} 件</span>
                <div class="saved-local-pool-source-meter"><span :style="{ width: `${localPoolSourcePercent(pool, count)}%` }"></span></div>
              </div>
            </div>
            <details v-if="pool.duplicateBatches.length" class="saved-pool-duplicates">
              <summary>同商品池的其他历史批次（{{ pool.duplicateBatches.length }}）</summary>
              <ul>
                <li v-for="duplicate in pool.duplicateBatches" :key="duplicate.batchId">
                  {{ duplicate.capturedAt ? new Date(duplicate.capturedAt).toLocaleString('zh-CN') : '时间未知' }} · 批次 {{ duplicate.batchId }}
                </li>
              </ul>
            </details>
            <button class="btn" type="button" @click="openSavedPoolBrowser(pool)">
              查看全部 {{ pool.count + pool.pendingRevalidationCount }} 件已存商品
            </button>
          </article>
          </div>
          <template v-else>
            <div :key="[savedPoolPage, savedPoolPageSize, savedPoolAppliedSearch].join(':')" class="selection-list-scroll" tabindex="0" aria-label="历史候选商品">
                <p v-if="savedPoolItemsLoading" class="hint" role="status">正在读取商品…</p>
                <p v-if="savedPoolItemsError" class="error" role="alert">{{ savedPoolItemsError }}</p>
                <p v-if="!savedPoolItemsLoading && !savedPoolItemsError && !savedPoolItems.length" class="hint">没有找到匹配的商品。</p>
                <ul v-if="savedPoolItems.length" class="saved-pool-items">
                  <li v-for="item in savedPoolItems" :key="item.productId" class="product-list-lazy-row">
                    <ProductSummary compact details :product-id="item.productId" :title="item.title" :cover-url="item.coverUrl"
                      :source="(localPoolSourceLabels[item.sourceKey ?? ''] ?? item.sourceKey ?? '来源未采集') + (item.revalidationPending ? ' · 待重核' : '')"
                      :metrics="candidateSummaryMetrics(item)" @details="openCandidateDetails(item, $event)" />
                  </li>
                </ul>
            </div>
            <ProductListPageSize label="历史候选" :size="savedPoolPageSize" :page="savedPoolPage" :total="savedPoolTotal" :disabled="savedPoolItemsLoading" @update:size="savedPoolPageSize = $event; loadSavedPoolItems(1)" @update:page="loadSavedPoolItems" />
          </template>
        </section>
        <section v-if="selectionListView === 'preview'" id="candidate-pool" class="card selection-list-panel" aria-label="预览候选商品">
          <p v-if="!candidates.length" class="selection-list-empty">{{ busy ? '正在读取候选商品…' : '暂无预览商品。点击「预览候选」读取。' }}</p>
          <div v-else ref="previewList" class="selection-list-scroll" tabindex="0" aria-label="预览候选商品列表">
          <div v-if="categoryRecommendations.length" class="category-recommendations">
            <strong>系统重点类目推荐</strong>
            <span v-for="item in categoryRecommendations.slice(0, 3)" :key="item.categoryId" class="category-recommendation">
              {{ categoryName(item.categoryId) }}（{{ item.categoryId }}） · 高分商品 {{ item.highScoreCount }} 个 · 平均分 {{ item.averageScore }}
            </span>
            <details v-if="categoryRecommendations.length > 3" class="category-recommendation-more">
              <summary>查看其余 {{ categoryRecommendations.length - 3 }} 个推荐类目</summary>
              <span v-for="item in categoryRecommendations.slice(3)" :key="item.categoryId" class="category-recommendation">
                {{ categoryName(item.categoryId) }}（{{ item.categoryId }}） · 高分商品 {{ item.highScoreCount }} 个 · 平均分 {{ item.averageScore }}
              </span>
            </details>
          </div>
          <div v-for="candidate in visibleCandidates" :key="candidate.productId" class="candidate-row product-list-lazy-row">
            <input type="checkbox" :checked="candidate.selected" disabled>
            <div class="candidate-main">
              <ProductSummary details :product-id="candidate.productId" :title="candidate.title" :cover-url="candidate.coverUrl"
                :source="candidateSourceLabels(candidate)" :metrics="candidateSummaryMetrics(candidate)"
                @details="openCandidateDetails(candidate, $event)">
                <small>{{ candidate.trendRising ? '走势上升' : '走势未确认上升' }}</small>
                <small v-if="candidate.detailCapturedAt || candidate.analysisScore !== undefined || candidate.unifiedScore !== undefined">
                  统一分：{{ candidateDetailValue(candidate.unifiedScore ?? candidate.analysisScore, '/100') }}<span v-if="candidate.hotOrRankBoost">（热点/榜单加权 +{{ candidate.hotOrRankBoost }}）</span><span v-if="candidate.businessPriorityBoost">（经营推荐加权 +{{ candidate.businessPriorityBoost }}）</span>
                  · 数据覆盖 {{ candidate.analysisCoverage ?? 0 }}/{{ candidate.analysisMetricCount ?? 0 }} 项 · {{ candidate.analysisStatus ?? '已分析' }}<span v-if="candidate.status"> · {{ candidate.status }}</span>
                </small>
                <details v-if="candidate.analysisReasons?.length" class="candidate-analysis" @click.stop><summary>查看数据分析依据</summary><small>{{ candidate.analysisReasons.join('；') }}</small></details>
                <small v-if="candidate.categoryStatus === '类目未知'" class="warning">类目未知；通用数据模式可按数据门槛参与，品类推荐不计入</small>
                <small v-if="candidate.publicationLock" class="warning">{{ productPublishLockLabel(candidate.publicationLock) }}</small>
              </ProductSummary>
            </div>
            <button class="btn candidate-detail-action" type="button" @click="openCandidateDetails(candidate, $event)">查看详情</button>
          </div>
          </div>
          <ProductListPageSize label="预览候选" v-bind="previewPager" @update:size="previewPage.setSize" @update:page="previewPage.setPage" />
        </section>
    </div>

    <Teleport to="body">
      <dialog ref="accountSelectionDialog" class="selection-info-dialog account-selection-dialog"
        aria-labelledby="account-selection-heading" @close="closeAccountSelection">
        <header class="section-title">
          <h2 id="account-selection-heading">账号选品与补品</h2>
          <div class="account-selection-actions">
            <button class="btn" type="button" :disabled="accountSelectionLoading" @click="readAccountSelectionReport">刷新明细</button>
            <form method="dialog"><button class="btn" type="submit" autofocus>关闭</button></form>
          </div>
        </header>
        <div class="selection-info-content">
          <p v-if="accountSelectionBatchId" class="hint">批次 {{ accountSelectionBatchId }}</p>
          <p v-if="accountSelectionLoading" class="hint" role="status">正在读取账号选品记录…</p>
          <p v-if="accountSelectionError" class="error" role="alert">{{ accountSelectionError }}</p>
          <p v-if="!accountSelectionLoading && !accountSelectionError && !accountSelectionRows.length" class="hint">
            {{ accountSelectionBatchId ? '此批次尚无账号选品记录。' : '本机尚无选品批次。' }}
          </p>
          <div v-if="accountSelectionRows.length" class="account-selection-table">
            <table aria-label="账号选品汇总">
              <thead><tr><th>账号</th><th>本批目标</th><th>确认加车</th><th>剩余缺额</th><th>补位加车 / 候选</th><th>商品明细</th></tr></thead>
              <tbody>
                <tr v-for="account in accountSelectionRows" :key="account.id" :class="{ 'account-selection-active': account.id === accountSelectionExpandedId }">
                  <th scope="row">{{ account.name }}</th>
                  <td>{{ account.target ?? '未记录' }}</td>
                  <td>{{ account.cartCount }}</td>
                  <td>{{ account.missing ?? '未记录' }}</td>
                  <td>{{ account.refillCount ? `${account.refillConfirmed} / ${account.refillCount} 件` : '无逐件记录' }}</td>
                  <td><button class="btn" type="button" :aria-expanded="account.id === accountSelectionExpandedId"
                    @click="toggleAccountSelection(account.id)">{{ account.id === accountSelectionExpandedId ? '收起' : '展开' }}</button></td>
                </tr>
              </tbody>
            </table>
          </div>
          <section v-if="expandedAccountSelection" class="account-selection-details" aria-label="选中账号的商品明细">
            <h3>{{ expandedAccountSelection.name }} · 商品明细</h3>
            <p v-if="expandedAccountSelection.unlistedCartCount" class="hint">历史记录额外确认加车 {{ expandedAccountSelection.unlistedCartCount }} 件，未保存对应商品明细。</p>
            <p v-if="expandedAccountSelection.lastReplacementNotice" class="hint">最近一次登记补位记录 · {{ expandedAccountSelection.lastReplacementNotice }}</p>
            <p v-if="expandedAccountSelection.lastRefillSchedule" class="hint">最近一次补品安排 · {{ expandedAccountSelection.lastRefillSchedule }}</p>
            <p v-if="!expandedAccountSelection.items.length" class="hint">此账号尚无逐商品明细。</p>
            <template v-else>
              <div class="account-selection-table">
                <table aria-label="逐商品选品结果">
                  <thead><tr><th>商品</th><th>选品阶段</th><th>处理结果</th></tr></thead>
                  <tbody>
                    <tr v-for="item in accountSelectionPageItems" :key="item.productId" class="product-list-lazy-row">
                      <td><strong>{{ item.title || '未记录名称' }}</strong><small>商品 ID {{ item.productId }}</small></td>
                      <td>{{ item.origin ?? '未记录' }}</td>
                      <td><strong>{{ item.status }}</strong><small v-if="item.reason">{{ item.reason }}</small></td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <ProductListPageSize label="账号商品明细" v-bind="accountSelectionPager"
                @update:size="accountSelectionPage.setSize" @update:page="accountSelectionPage.setPage" />
            </template>
          </section>
        </div>
      </dialog>
      <div v-if="selectionDetailsOpen" class="selection-settings-dialog-backdrop selection-info-mask" @click.self="selectionDetailsOpen = false" @keydown.esc.window.stop="selectionDetailsOpen = false">
        <section class="selection-info-dialog" role="dialog" aria-modal="true" aria-label="批次详情与定时选品">
          <header class="section-title"><h2>批次详情与定时</h2><button class="btn" type="button" @click="selectionDetailsOpen = false">关闭</button></header>
          <div class="selection-info-content">
            <p v-if="error" class="error" role="alert">{{ selectionErrorPresentation.userMessage }}</p>
            <p v-else-if="notice" class="notice" role="status">{{ selectionNoticePresentation.userMessage }}</p>
            <details v-if="error && selectionErrorPresentation.diagnostic" class="selection-diagnostic">
              <summary>查看错误详情</summary><pre>{{ selectionErrorPresentation.diagnostic }}</pre>
            </details>
            <details class="client-advanced" data-workspace-section="selection-daily">
              <summary>每日定时选品：{{ dailySelectionSchedule.enabled ? `已开启，每天 ${dailySelectionSchedule.time}` : '未开启' }}</summary>
            <section class="daily-selection-schedule" aria-label="每日定时选品">
              <div class="daily-selection-copy">
                <strong>每日定时选品</strong>
                <span>{{ dailySelectionSchedule.enabled ? `每天 ${dailySelectionSchedule.time} 为所有启用账号启动当前自动流程` : '关闭中；启用后按每天设定时间自动开始' }}</span>
                <small>客户端运行期间到点自动启动。错过时间的旧批次保留，点击“继续选品”接续。用户手动暂停、未登录或需要验证时等待处理。</small>
              </div>
              <label class="daily-schedule-toggle">
                <input v-model="dailySelectionSchedule.enabled" type="checkbox" :disabled="dailySelectionSchedule.saving" @change="!dailySelectionSchedule.enabled && (dailySelectionSchedule.launchAtLogin = false)">
                启用
              </label>
              <label class="daily-schedule-time">开始时间
                <input v-model="dailySelectionSchedule.time" type="time" :disabled="dailySelectionSchedule.saving || !dailySelectionSchedule.enabled">
              </label>
              <label v-if="dailySelectionSchedule.canLaunchAtLogin" class="daily-schedule-toggle">
                <input v-model="dailySelectionSchedule.launchAtLogin" type="checkbox" :disabled="dailySelectionSchedule.saving || !dailySelectionSchedule.enabled">
                随 Windows 登录启动
              </label>
              <span v-else class="daily-schedule-login-hint" title="在安装版客户端中可启用开机启动">需保持客户端运行；安装版可设置随 Windows 登录启动</span>
              <button class="btn" :disabled="dailySelectionSchedule.saving" @click="saveDailySelectionSchedule">
                {{ dailySelectionSchedule.saving ? '保存中…' : '保存定时' }}
              </button>
            </section>
            </details>
            <details v-if="accounts.length || selectionManualAccounts.length" class="account-statuses" data-workspace-section="selection-accounts">
              <summary>账号选品状态（{{ accounts.length }}）</summary>
              <p v-if="selectionManualLoadError" role="alert">暂时无法读取待人工处理账号。</p>
              <div v-else-if="selectionManualAccounts.length" class="selection-manual-accounts">
                <div v-for="account in selectionManualAccounts" :key="account.accountId">
                  <strong>{{ account.accountName }} · 待人工处理</strong>
                  <span>{{ account.reasons.join('；') }}</span>
                  <button class="btn" type="button" :disabled="busy || Boolean(openingLoginTarget)" @click="openSelectionManualAccount(account, 'baiying')">打开百应</button>
                  <button class="btn" type="button" :disabled="busy || Boolean(openingLoginTarget)" @click="openSelectionManualAccount(account, 'creatorCenter')">打开创作者中心</button>
                </div>
              </div>
              <span v-for="account in accounts" :key="account.id">{{ account.name }}：{{ accountStatuses[account.id] }}</span>
            </details>
            <section v-if="selectionCooldownArmed" class="selection-cooldown" role="status" aria-live="polite">
              <strong>百应暂时限流</strong>
              <p v-if="selectionCooldownRemaining > 0 && autoResumeAccountId !== null">已暂停后续百应请求，约 {{ selectionCooldownRemaining }} 秒后将从本机保存的检查点自动继续选品。</p>
              <p v-else-if="selectionCooldownRemaining > 0">百应请求暂缓约 {{ selectionCooldownRemaining }} 秒，到期后可手动继续选品。</p>
              <p v-else-if="autoResumeAccountId !== null">冷却已结束，正在从保存的检查点自动继续；也可手动点击“继续选品”。</p>
              <p v-else>冷却已结束，可点击“继续选品”。</p>
            </section>
            <section v-if="showCandidatePoolProgress" class="selection-progress-card selection-pool-progress" :class="{ finished: batchStageProgress?.started, failed: batchProgressPhase === 'pool' && selectionProgress?.state === 'failed' }" aria-live="polite">
              <div class="selection-progress-head">
                <strong>第一阶段 · 共享候选池</strong>
                <span v-if="batchStageProgress?.admitted">已达到 {{ CANDIDATE_POOL_START_PERCENT }}% 启动门槛</span>
                <span v-else-if="batchStageProgress?.started">本批已进入选品</span>
                <span v-else-if="selectionProgress?.state === 'running'">采集与复用检查中</span>
                <span v-else>检查点待续</span>
              </div>
              <div class="selection-progress-overall">
                <strong>{{ candidatePoolProgressPercent === null ? '待读取' : `${candidatePoolProgressPercent}%` }}</strong>
                <span>已保存 {{ candidatePoolProgress?.count ?? '待读取' }}/{{ candidatePoolProgress?.target || '待读取' }} 件
                  <template v-if="!batchStageProgress?.started"> · {{ CANDIDATE_POOL_START_PERCENT }}% 可手动开始，准备至完整目标后自动开始选品</template>
                </span>
              </div>
              <p v-if="candidatePoolNextReadAt" class="selection-progress-message">下一次列表采集：{{ new Date(candidatePoolNextReadAt).toLocaleTimeString() }}；间隔至少{{ Math.ceil(CANDIDATE_POOL_READ_INTERVAL_MS / 1000) }}秒，可安全暂停。</p>
              <div class="selection-progress-track" role="progressbar"
                :aria-valuenow="candidatePoolProgressPercent ?? undefined" :aria-valuemin="0" :aria-valuemax="100"
                :aria-valuetext="`候选池已保存 ${candidatePoolProgress?.count ?? '待读取'}/${candidatePoolProgress?.target || '待读取'} 件`">
                <span v-if="candidatePoolProgressPercent === null && selectionProgress?.state === 'running'" class="selection-progress-indeterminate"></span>
                <span v-else-if="candidatePoolProgressPercent !== null" class="selection-progress-fill" :style="{ width: `${candidatePoolProgressPercent}%` }"></span>
                <span v-if="candidatePoolStartGate" class="selection-pool-gate-marker" aria-hidden="true" :style="{ left: `${CANDIDATE_POOL_START_PERCENT}%` }"></span>
              </div>
              <p v-if="candidatePoolStartGate && !batchStageProgress?.started" class="selection-progress-message">
                手动选品开工线 {{ candidatePoolStartGate.threshold }} 件
                <template v-if="candidatePoolStartGate.remaining !== null"> · {{ candidatePoolStartGate.remaining > 0 ? `还差 ${candidatePoolStartGate.remaining} 件` : '已达手动启动门槛' }}</template>
              </p>
              <p v-if="candidatePoolResumeStatus" class="selection-progress-message">{{ candidatePoolResumeStatus }}</p>
              <p v-if="batchProgressPhase === 'pool' && selectionProgress?.stage" class="selection-progress-message">
                {{ selectionProgress.stage }}<span v-if="selectionProgress.message"> · {{ selectionProgressPresentation.userMessage }}</span>
              </p>
              <details v-if="candidatePoolProgress?.pendingListRows?.length" class="selection-progress-details">
                <summary>待补列表证据 {{ candidatePoolProgress.pendingListRows.length }} 件，未计入有效候选</summary>
                <div style="max-height: 180px; overflow: auto">
                  <p v-for="item in candidatePoolProgress.pendingListRows" :key="item.productId">
                    {{ item.title }}（{{ item.productId }}） · {{ item.missingReasons.join('、') }}
                  </p>
                </div>
              </details>
              <div v-if="candidatePoolSourceProgress.length" class="selection-pool-source-progress">
                <span v-for="source in candidatePoolSourceProgress" :key="source.key">
                  {{ source.label }}：{{ source.enabled ? (source.target === null ? `${source.collected} 件` : `${source.collected}/${source.target} 件`) : '已关闭' }}
                </span>
              </div>
              <details v-if="candidatePoolProgress?.mode === 'quota' && candidatePoolProgress?.quotaProgress.length" class="selection-progress-details">
                <summary>查看来源与类目配额</summary>
                <ul class="selection-pool-quota-progress">
                  <li v-for="quota in candidatePoolProgress?.quotaProgress ?? []" :key="quota.ruleId">
                    {{ candidatePoolProgressRuleLabel(quota.ruleId) }}：{{ quota.collected }}/{{ quota.effectiveTarget ?? quota.target }} 件，缺 {{ quota.deficit }} 件
                    <small v-if="quota.transferredIn || quota.transferredOut">（原配额 {{ quota.target }}，转入 {{ quota.transferredIn ?? 0 }}、转出 {{ quota.transferredOut ?? 0 }}）</small>
                  </li>
                </ul>
              </details>
              <details v-if="batchProgressPhase === 'pool' && selectionProgress?.message && selectionProgressPresentation.diagnostic" class="selection-diagnostic">
                <summary>查看诊断详情</summary><pre>{{ selectionProgressPresentation.diagnostic }}</pre>
              </details>
            </section>
            <section v-if="batchStageProgress?.started" class="batch-stage-progress" aria-label="本批分阶段进度">
              <div class="batch-stage-overview">
                <div>
                  <h2>第二阶段 · 账号选品</h2>
                  <p><strong>{{ batchStageProgress.finished }}/{{ batchStageProgress.tasks.length }}</strong> 个账号结束首轮</p>
                </div>
                <div>
                  <h2>第三阶段 · 抖音发布</h2>
                  <p><strong>{{ batchStageProgress.published }}/{{ batchStageProgress.target }}</strong> 件已记录发布回执</p>
                  <small>{{ batchStageProgress.publicationStatus }}</small>
                </div>
              </div>
              <div class="batch-stage-table">
                <table aria-label="本批各账号选品与发布数量">
                  <thead><tr><th>账号</th><th>当前步骤 / 首轮状态</th><th>确认加车</th><th>已备视频</th><th>确认发布</th></tr></thead>
                  <tbody>
                    <tr v-for="task in batchStageProgress.tasks" :key="task.id"
                      :class="{ current: batchStageProgress.running && selectionProgress?.accountId === task.id, 'collector-login-lost': isCollectorLoginLost(task.id) }">
                      <th scope="row">{{ task.name }}</th>
                      <td>{{ isCollectorLoginLost(task.id) ? '采集登录已掉线，下一轮跳过' : task.liveStage || (task.state === 'failed' ? '待处理' : task.firstPassFinished ? '首轮已结束' :
                        batchStageProgress.done ? '未完成' : batchStageProgress.paused || task.state === 'needs_retry' ? '待恢复' :
                          batchStageProgress.running && task.state === 'in_progress' ? '选品中' :
                            task.state === 'in_progress' ? '待恢复' : '等待开始') }}</td>
                      <td>{{ task.cart }}/{{ task.target }} 件</td>
                      <td>{{ task.prepared }} 件</td>
                      <td>{{ task.published }}/{{ task.target }} 件</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </section>
            <section v-if="selectionProgress && (selectionProgress.mode === 'preview' || (batchProgressPhase === 'account' && (!candidatePoolProgress || batchStageProgress?.started)))" class="selection-progress-card" :class="selectionProgressNeedsRecovery ? 'needs-retry' : selectionProgress.state" aria-live="polite">
              <div class="selection-progress-head">
                <strong>{{ selectionProgress.mode === 'preview' ? '候选预览进度' : batchStageProgress?.publishing ? '本轮发布执行详情' : '本轮执行详情' }}</strong>
                <span v-if="selectionProgress.accountId !== null">
                  已处理 {{ selectionProgress.completedAccounts }}/{{ selectionProgress.accountTotal }} 个账号 · 当前 {{ selectionProgress.accountName }}（{{ selectionProgress.accountIndex }}/{{ selectionProgress.accountTotal }}）
                </span>
                <span v-else-if="selectionProgress.accountTotal > 0">
                  已处理账号 {{ selectionProgress.completedAccounts }}/{{ selectionProgress.accountTotal }}
                </span>
              </div>
              <div class="selection-progress-overall">
                <strong>{{ selectionProgressNeedsRecovery ? '待恢复' : selectionProgress.state === 'failed' ? '本轮失败' : selectionWorkflowPercent === null ? selectionProgress.state === 'running' ? '执行中' : '本轮待续' : `${selectionWorkflowPercent}%` }}</strong>
                <span>{{ selectionProgress.stage }}<template v-if="!selectionProgressNeedsRecovery && selectionProgress.state !== 'failed' && selectionWorkflowPercent !== null && selectionProgress.mode === 'batch'"> · 步骤估算</template></span>
              </div>
              <div v-if="!selectionProgressNeedsRecovery && selectionProgress.state !== 'failed'" class="selection-progress-track" role="progressbar"
                :aria-valuenow="selectionWorkflowPercent ?? undefined" :aria-valuemin="0" :aria-valuemax="100"
                :aria-valuetext="selectionWorkflowPercent === null ? selectionProgress.state === 'running' ? '账号阶段执行中' : '账号阶段本轮结束，仍需核对检查点' : `当前账号流程估算 ${selectionWorkflowPercent}%`">
                <span v-if="selectionWorkflowPercent === null && selectionProgress.state === 'running'" class="selection-progress-indeterminate"></span>
                <span v-else-if="selectionWorkflowPercent !== null" class="selection-progress-fill" :style="{ width: `${selectionWorkflowPercent}%` }"></span>
              </div>
              <p v-if="selectionProgress.resultSummary" class="selection-progress-result">{{ selectionProgress.resultSummary }}</p>
              <div class="selection-progress-meta">
                <strong v-if="selectionProgressNeedsRecovery">检查点已保存</strong>
                <strong v-else-if="selectionProgress.itemTotal !== null">当前商品 {{ selectionProgress.itemIndex ?? 0 }}/{{ selectionProgress.itemTotal }}</strong>
                <span v-else-if="selectionProgress.state !== 'failed'">阶段 {{ selectionWorkflowStageIndex + 1 }}/{{ selectionWorkflowSteps.length }}</span>
              </div>
              <details class="selection-progress-details">
                <summary>查看完整流程与详情（{{ selectionWorkflowSteps.length }} 个阶段）</summary>
                <ol class="selection-progress-steps" aria-label="选品完整流程">
                  <li v-for="(step, index) in selectionWorkflowStepStates" :key="step.key" :class="step.status">
                    <span class="selection-progress-step-marker">{{ step.status === 'completed' ? '✓' : index + 1 }}</span>
                    <strong>{{ step.label }}</strong>
                    <span class="selection-progress-step-status">{{ step.statusText }}</span>
                  </li>
                </ol>
                <div class="selection-progress-meta">
                  <strong v-if="selectionWorkflowStagePercent !== null">本阶段 {{ selectionWorkflowStagePercent }}%</strong>
                  <span v-else-if="selectionProgress.state === 'running'">当前阶段执行中，平台暂未提供精确比例</span>
                  <span v-if="selectionProgress.stepTotal !== null && selectionProgress.stepTotal !== undefined">
                    {{ selectionProgress.stepUnit === '秒' ? '已等待' : '阶段计数' }}
                    {{ selectionProgress.stepIndex ?? 0 }}/{{ selectionProgress.stepTotal }}{{ selectionProgress.stepUnit ? ` ${selectionProgress.stepUnit}` : '' }}
                  </span>
                  <span v-if="selectionProgress.itemTotal !== null">当前商品 {{ selectionProgress.itemIndex ?? 0 }}/{{ selectionProgress.itemTotal }}</span>
                </div>
                <small>{{ candidatePoolProgress && selectionProgress.mode === 'batch' ? '当前账号百分比按阶段权重估算；候选池已存数量以上方落盘结果为准。' : '流程百分比按阶段权重估算；商品计数和可用的阶段比例来自实时回报。' }}</small>
                <p v-if="selectionProgress.message" class="selection-progress-message">{{ selectionProgressPresentation.userMessage }}</p>
                <details v-if="selectionProgress.message && selectionProgressPresentation.diagnostic" class="selection-diagnostic">
                  <summary>查看诊断详情</summary><pre>{{ selectionProgressPresentation.diagnostic }}</pre>
                </details>
              </details>
            </section>

            <details v-if="notice && selectionNoticePresentation.diagnostic" class="selection-diagnostic">
              <summary>查看诊断详情</summary><pre>{{ selectionNoticePresentation.diagnostic }}</pre>
            </details>
            <section v-if="recoveryBatch?.state === 'needs_retry'" class="recovery-card">
              <div>
                <strong>有待恢复批次：{{ recoveryBatch.batchId }}</strong>
                <p>本次只恢复勾选账号；未勾选账号保留原检查点和队列状态，已完成账号自动跳过。</p>
                <div class="recovery-account-list">
                  <label v-for="account in pendingRecoveryAccounts" :key="account.accountId" class="recovery-account-option">
                    <input
                      type="checkbox"
                      :checked="recoverySelectedAccountIds.includes(account.accountId)"
                      :disabled="busy"
                      @change="setRecoveryAccountSelected(account.accountId, ($event.target as HTMLInputElement).checked)"
                    >
                    <span>{{ account.accountName }}（ID {{ account.accountId }}）</span>
                    <small>{{ recoveryAccountStageLabel(account) }}</small>
                  </label>
                  <span
                    v-for="account in completedRecoveryAccounts"
                    :key="account.accountId"
                    class="recovery-account-completed"
                  >{{ account.accountName }}（ID {{ account.accountId }}）：已完成，跳过</span>
                </div>
                <div class="recovery-account-actions">
                  <button class="btn" :disabled="busy || pendingRecoveryAccounts.length === 0" @click="selectAllPendingRecoveryAccounts">全选待恢复账号</button>
                  <button class="btn" :disabled="busy || recoverySelectedAccountIds.length === 0" @click="clearPendingRecoveryAccountSelection">清除勾选</button>
                  <span class="hint">已选 {{ selectedRecoveryAccounts.length }} / {{ pendingRecoveryAccounts.length }} 个待恢复账号</span>
                </div>
              </div>
            </section>
            <details v-if="!dialogOnly" class="card failure-log-card">
              <summary>选品过程日志{{ recoveryBatch ? ` · 最近批次 ${recoveryBatch.batchId}` : '' }}</summary>
              <div class="section-title">
                <button class="btn" type="button" @click="selectionDetailsOpen = false; emit('navigate', '选品日志')">查看选品日志</button>
              </div>
              <div v-if="recoveryBatch" class="run-log-summary">
                <strong>最近批次 {{ recoveryBatch.batchId }}</strong>
                <span>{{ visibleRunLogs.length }} 条记录</span>
                <span class="log-count-info">进度 {{ visibleRunLogCounts.info }}</span>
                <span class="log-count-success">成功 {{ visibleRunLogCounts.success }}</span>
                <span class="log-count-warning">跳过 / 提醒 {{ visibleRunLogCounts.warning }}</span>
                <span class="log-count-error">失败 {{ visibleRunLogCounts.error }}</span>
                <span class="hint">{{ ['in_progress', 'needs_retry'].includes(recoveryBatch.state) ? '批次处理中或待恢复' : '最近批次已结束' }} · 日志保存在本机</span>
              </div>
              <p v-else class="hint">每次选品批次和商品处理记录都会保存在本机，可按账号、状态和日期查看历史详情。</p>
            </details>

          </div>
        </section>
      </div>
    </Teleport>

    <details v-if="selectionSettingsDialogOpen" class="client-advanced selection-settings-advanced selection-settings-advanced--dialog" open>
      <summary @click.prevent>选品设置</summary>
      <button class="selection-settings-dialog-close" type="button" aria-label="关闭选品设置" :disabled="busy" @click="closeSelectionSettingsDialog">×</button>
      <div class="selection-settings-dialog-content" data-workspace-section="selection-settings">
      <p v-if="error" class="error selection-settings-dialog-feedback" role="alert">{{ selectionErrorPresentation.userMessage }}</p>
      <p v-else-if="notice" class="notice selection-settings-dialog-feedback" role="status">{{ selectionNoticePresentation.userMessage }}</p>
      <div class="advanced-actions">
        <button class="btn" type="button" :disabled="busy" @click="refreshSelectionAccounts()">刷新账号（{{ accounts.length }}）</button>
      </div>
    <div class="tabs settings-scope" role="group" aria-label="设置适用范围">
      <button type="button" :class="{ active: activeTab === '通用设置' }" :aria-pressed="activeTab === '通用设置'" :disabled="busy" @click="changeSettingsScope('通用设置')">默认设置</button>
      <button type="button" :class="{ active: activeTab === '账号个性化' }" :aria-pressed="activeTab === '账号个性化'" :disabled="busy" @click="changeSettingsScope('账号个性化')">按账号设置</button>
      <label v-if="activeTab === '账号个性化' && !editingAccountPublishTargets" class="settings-account-scope">
        账号
        <select v-model.number="accountId" class="account-select" :disabled="busy">
          <option :value="null" disabled>请选择账号</option>
          <option v-for="account in selectionScopeAccounts" :key="account.id" :value="account.id">{{ account.name }}{{ account.status === 'active' ? '' : '（已停用）' }}</option>
        </select>
      </label>
    </div>

    <p class="hint">{{ activeTab === '通用设置' ? '默认设置：这里是当前编辑内容，修改后须保存，用于新批次。' : '账号设置：修改后须保存，用于该账号的新批次；未单独配置的条件继承默认设置。' }}
      已有批次续跑沿用本批保存的条件，不会因这里保存而重筛旧候选。要使用新条件，请先结束旧批次再新建。
    </p>
    <BatchFilterSummary v-if="recoveryBatch" :batch="recoveryBatch" />
    <nav class="settings-jumps" aria-label="选品设置分组">
      <button v-for="section in settingsSections" :key="section.key" class="btn" type="button"
        :class="{ active: settingsSection === section.key }" :aria-pressed="settingsSection === section.key" :disabled="busy"
        @click="showSettingsSection(section.key)">{{ section.label }}</button>
    </nav>

    <div class="body-layout">
      <div ref="settingsScrollRef" class="settings-scroll">
        <section v-if="settingsSection === 'target'" class="card settings-target-card">
          <h2>本批发布目标</h2>
          <template v-if="activeTab === '通用设置'">
            <div class="form-grid">
              <label>每账号本批发布目标（条）
                <input :value="global.candidateLimit" type="number" min="1" max="10" step="1" :disabled="busy"
                  @input="global.candidateLimit = Number(($event.target as HTMLInputElement).value)">
              </label>
            </div>
            <p class="hint">以抖音确认发布成功的条数为准。单个账号可在「按账号设置」中使用独立目标。</p>
          </template>
          <template v-else>
            <p class="hint">默认每账号 {{ global.candidateLimit }} 条。这里设置的是新建批次的抖音确认发布目标。</p>
            <p v-if="accountPublishTargetsLoading" class="hint" role="status">正在读取各账号发布目标…</p>
            <div v-else-if="accountPublishTargetsError" class="account-publish-target-read-error">
              <p class="error" role="alert">{{ accountPublishTargetsError }}</p>
              <button class="btn" type="button" :disabled="busy" @click="loadAccountPublishTargets">重试读取</button>
            </div>
            <div v-else-if="accountPublishTargetRows.length" class="account-publish-target-scroll">
              <table class="account-publish-target-table" aria-label="各账号本批发布目标">
                <thead>
                  <tr><th scope="col">账号</th><th scope="col">设置方式</th><th scope="col">发布目标（条）</th><th scope="col">操作</th></tr>
                </thead>
                <tbody>
                  <tr v-for="{ account, draft } in accountPublishTargetRows" :key="account.id">
                    <th scope="row">
                      {{ account.name }}<small v-if="account.status !== 'active'" class="hint">（已停用）</small>
                    </th>
                    <td>
                      <select :value="draft.target === null ? 'default' : 'override'" :disabled="busy"
                        :aria-label="account.name + '的发布目标设置方式'"
                        @change="draft.target = ($event.target as HTMLSelectElement).value === 'default' ? null : draft.savedTarget ?? global.candidateLimit">
                        <option value="default">继承默认</option>
                        <option value="override">单独设置</option>
                      </select>
                    </td>
                    <td>
                      <span v-if="draft.target === null">{{ global.candidateLimit }}</span>
                      <input v-else :value="Number.isNaN(draft.target) ? '' : draft.target"
                        type="number" min="1" max="10" step="1" :disabled="busy"
                        :aria-label="account.name + '的本批发布目标（条）'"
                        @input="draft.target = ($event.target as HTMLInputElement).valueAsNumber">
                    </td>
                    <td><button class="btn" type="button" :disabled="busy" @click="editAccountFiltersFromTarget(account.id)">编辑筛选</button></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="hint">暂无可设置的账号。</p>
          </template>
        </section>

        <template v-if="activeTab === '通用设置'">
          <section v-if="settingsSection === 'filters'" id="global-mode" class="card">
            <div class="section-title"><h2>选品类目</h2><button class="btn" @click="browserVisible = !browserVisible">{{ browserVisible ? '隐藏百应登录入口' : '显示百应登录入口' }}</button></div>
            <p class="hint">选择全部类目或指定类目，也可以排除不想选的类目。</p>
            <div class="category-mode-options" role="group" aria-label="通用选品模式">
              <label><input v-model="global.selectionMode" type="radio" name="global-selection-mode" value="general" :disabled="busy"> 全部类目（可排除）</label>
              <label><input v-model="global.selectionMode" type="radio" name="global-selection-mode" value="category" :disabled="busy"> 按类目选品</label>
            </div>
            <template v-if="global.selectionMode === 'general'">
              <details class="category-picker">
                <summary>排除类目（可选）· 已选 {{ selectedCategoryCount(global.excludedCategorySelection) }} 项</summary>
                <p class="hint">可勾选多个类目。点“展开下级”浏览子类目。全选、反选和清空只影响当前列显示的类目。排除三级时按其二级父类目整支排除。</p>
              <div class="category-grid">
                <div v-for="(group, index) in [level1Options, excludedLevel2Options, excludedLevel3Options]" :key="index" class="category-level">
                  <label>{{ ['排除一级类目', '排除二级类目', '排除三级类目'][index] }}</label>
                  <div class="category-options">
                    <div v-for="item in group" :key="item.id" class="category-option">
                      <label>
                      <input
                        type="checkbox"
                        :checked="global.excludedCategorySelection[(['level1', 'level2', 'level3'][index] as CategoryLevel)].includes(item.id)"
                        :disabled="busy"
                        @change="toggleExcludedCategory(item.id, (['level1', 'level2', 'level3'][index] as CategoryLevel), 'global', ($event.target as HTMLInputElement).checked)"
                      >
                      <span>{{ item.name }}</span>
                      </label>
                      <button v-if="index < 2" type="button" :disabled="busy" @click="showExcludedCategoryChildren(item.id, (['level1', 'level2'][index] as CategoryLevel), 'global')">展开下级</button>
                    </div>
                    <div v-if="!group.length" class="category-empty">{{ index === 0 ? '登录百应后等待类目捕获' : '请在上一级点击“展开下级”' }}</div>
                  </div>
                  <div class="mini-actions">
                    <button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'global', 'all')">全选</button>
                    <button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'global', 'invert')">反选</button>
                    <button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'global', 'clear')">清空</button>
                  </div>
                </div>
              </div>
              </details>
            </template>
            <template v-if="global.selectionMode === 'category'">
            <div class="category-mode-options" role="group" aria-label="通用类目策略">
              <label><input v-model="global.categoryMode" type="radio" name="global-category-mode" value="auto" :disabled="busy"> 自动推荐（默认）</label>
              <label><input v-model="global.categoryMode" type="radio" name="global-category-mode" value="manual" :disabled="busy"> 手动选择类目</label>
            </div>
            <p v-if="global.categoryMode === 'auto'" class="hint">系统只分析百应当前可见商品，按高分商品数量和平均分推荐重点末级类目并自动加车。</p>
            <template v-else>
              <p class="hint">勾选的一级、二级或三级类目均可作为范围。手动范围只筛当前可见商品，不会按类目搜索或翻页。已选 {{ selectedCategoryCount(global.categorySelection) }} 项。</p>
            <div class="category-grid">
              <div v-for="(group, index) in [level1Options, level2Options, level3Options]" :key="index" class="category-level">
                <label>{{ ['一级类目', '二级类目', '三级类目'][index] }}</label>
                <div class="category-options">
                  <label v-for="item in group" :key="item.id" class="category-option">
                    <input
                      type="checkbox"
                      :checked="global.categorySelection[(['level1', 'level2', 'level3'][index] as CategoryLevel)].includes(item.id)"
                      :disabled="busy"
                      @change="toggleCategory(item.id, (['level1', 'level2', 'level3'][index] as CategoryLevel), 'global', ($event.target as HTMLInputElement).checked)"
                    >
                    <span>{{ item.name }}</span>
                  </label>
                  <div v-if="!group.length" class="category-empty">{{ index === 0 ? '登录百应后等待类目捕获' : '请先选择上一级类目' }}</div>
                </div>
                <div class="mini-actions">
                  <button :disabled="busy || !group.length" @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'global', 'all')">全选</button>
                  <button :disabled="busy || !group.length" @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'global', 'invert')">反选</button>
                  <button :disabled="busy" @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'global', 'clear')">清空</button>
                </div>
              </div>
            </div>
            </template>
            <p class="hint">品类模式沿用现有自动推荐或手动限定逻辑；账号历史用过的末级类目会强制排除。跨账号商品 ID 始终全局互斥。</p>
            </template>
          </section>

          <section v-if="settingsSection === 'advanced'" id="global-path" class="card">
            <div class="section-title">
              <h2>默认视频保存目录</h2>
              <button class="btn" :disabled="busy" @click="chooseGlobalDownloadPath">选择下载目录</button>
            </div>
            <label class="path-field global-download-path">当前默认目录
              <input :value="defaultDownloadRoot || '正在读取…'" readonly>
            </label>
            <details class="compact-help"><summary>路径规则</summary><p class="hint">选择后立即保存。账号独立下载路径优先；未设置时在通用目录下按账号、日期和商品分层。已有素材不会移动。</p></details>
          </section>

          <section v-if="settingsSection === 'filters'" id="global-filters" class="card">
            <p v-if="commissionRuleMigrationRequired" class="warning">旧设置把佣金率当上限；请核对现在显示的最低佣金率并保存默认设置，旧批次不会自动改写。</p>
            <SelectionFilterEditor
              v-model="globalFilterSettings"
              title="商品筛选条件"
              section="filters"
              :show-target="false"
              :disabled="busy"
              :filter-groups="filterGroups"
              :feature-options="featureOptions"
              :rank-category-options="quotaCategoryOptions"
              :filter-catalog-updated-at="filterCatalogUpdatedAt"
              :show-sync="true"
              :syncing="busy"
              @sync="refreshFilterCatalog"
            >
              <template #actions>
                <button class="btn" type="button" :disabled="busy" @click="bannedWordsDialogOpen = true">编辑标题屏蔽词</button>
              </template>
            </SelectionFilterEditor>
          </section>

          <section v-if="settingsSection === 'pool'" id="candidate-collector-pool" class="card">
            <h2>候选池采集设置</h2>
            <fieldset class="settings-collector-list">
              <legend>采集账号（已选 {{ global.candidateCollectorAccountIds.length }} 个）</legend>
              <label
                v-for="account in selectionScopeAccounts"
                :key="account.id"
                :class="{ 'collector-login-lost': isCollectorLoginLost(account.id) }"
              >
                <input v-model="global.candidateCollectorAccountIds" type="checkbox" :value="account.id" :disabled="busy || (!global.candidateCollectorAccountIds.includes(account.id) && account.status !== 'active')">
                {{ account.name }}（ID {{ account.id }}）
                <small v-if="isCollectorLoginLost(account.id)">登录态已掉线，下一轮跳过</small>
              </label>
            </fieldset>
            <div class="form-grid">
              <label>每账号候选配额（件）
                <input v-model.number="global.candidateCollectorShareLimit" type="number" min="1" step="1" :disabled="busy">
              </label>
            </div>
            <p class="hint">
              新批次按账号顺序准备：每个账号采满本配额后再切换下一个，直到总目标满。配额默认 {{ CANDIDATE_COLLECTOR_SHARE_LIMIT }}，可改为任意正整数；开新批次时写入快照。
              <span v-if="global.candidateCollectorAccountIds.length">已选 {{ global.candidateCollectorAccountIds.length }} 个账号 × 每账号 {{ global.candidateCollectorShareLimit || CANDIDATE_COLLECTOR_SHARE_LIMIT }} = {{ global.candidateCollectorAccountIds.length * (Number(global.candidateCollectorShareLimit) > 0 ? Number(global.candidateCollectorShareLimit) : CANDIDATE_COLLECTOR_SHARE_LIMIT) }} 件参考容量；总目标更大时仍按账号顺序继续采，不恢复均分。</span>
              受阻账号缺额仍可由后续正常账号补选，计入原账号配额。
            </p>
            <SelectionFilterEditor v-model="globalFilterSettings" title="候选采集来源" section="sources"
              :filter-groups="filterGroups" :feature-options="featureOptions" :rank-category-options="quotaCategoryOptions"
              :disabled="busy" />
            <h3 class="settings-subheading">候选池采集数量</h3>
            <div class="candidate-quota-modes" role="group" aria-label="候选池数量设置方式">
              <button type="button" class="btn" :class="{ active: global.candidatePoolMode === 'total' }" :aria-pressed="global.candidatePoolMode === 'total'" :disabled="busy" @click="global.candidatePoolMode = 'total'">仅设置总数</button>
              <button type="button" class="btn" :class="{ active: global.candidatePoolMode === 'quota' }" :aria-pressed="global.candidatePoolMode === 'quota'" :disabled="busy" @click="global.candidatePoolMode = 'quota'">分别设置来源与类目数量</button>
            </div>
            <p v-if="quotaEditError" class="warning" role="alert">{{ quotaEditError }}</p>
            <div class="form-grid">
              <label v-if="global.candidatePoolMode === 'total'">候选池目标（件）<input v-model.number="global.candidatePoolTarget" type="number" min="1" max="2000" step="1" :disabled="busy"></label>
            </div>
            <p v-if="global.candidatePoolMode === 'total'" class="hint">当前仅设总数，不限定各来源占比。需要分别填写三来源数量时，请点击上方“分别设置来源与类目数量”。</p>
            <template v-if="global.candidatePoolMode === 'quota'">
              <p class="hint">先填写各来源合计，再分配其中的类目数量。例：热点共 30 件，可分为指定类目 10 件、其他允许类目 20 件；细分类目不会增加来源合计。来源目标为 0 时不分配，需先移除该来源的指定类目。</p>
              <div class="candidate-quota-sources">
                <section v-for="source in quotaSources" :key="source.key" class="candidate-quota-source">
                  <div class="candidate-quota-source-head"><strong>{{ source.label }}</strong><span class="hint">{{ global.sources[source.enabledKey] ? '已启用' : '已停用' }}</span></div>
                  <label>来源合计（件）<input type="number" min="0" max="2000" step="1" :value="sourceQuotaTarget(source.key)" :disabled="busy" @change="setSourceQuotaTarget(source.key, $event.target as HTMLInputElement)"></label>
                  <p class="hint">指定类目 {{ sourceQuotaTarget(source.key) - sourceQuotaRemainder(source.key) }} 件 · 其他允许类目 {{ sourceQuotaRemainder(source.key) }} 件</p>
                  <p v-if="!global.sources[source.enabledKey] && sourceQuotaTarget(source.key) > 0" class="warning">来源已停用；请重新启用，或先移除类目并将来源合计设为 0。</p>
                  <button class="btn" type="button" :disabled="busy || !global.sources[source.enabledKey]" :aria-expanded="quotaEditorSource === source.key" @click="quotaEditorSource = quotaEditorSource === source.key ? null : source.key">{{ quotaEditorSource === source.key ? '收起类目分配' : '细分该来源的类目数量' }}</button>
                  <template v-if="quotaEditorSource === source.key">
                  <label>分配到类目<select v-model="quotaAddDraft[source.key].categoryPath" :disabled="busy || !global.sources[source.enabledKey]">
                    <option value="">{{ quotaCategoryOptionsForSource(source.key).length ? '选择具体类目' : '暂无类目，请先同步类目目录' }}</option>
                    <option v-for="category in quotaCategoryOptionsForSource(source.key)" :key="category.path.join('|')" :value="category.path.join('|')">{{ category.label }}</option>
                  </select></label>
                  <div class="candidate-quota-add-options">
                    <label v-if="source.key === 'allianceRank'">榜单<select v-model="quotaAddDraft[source.key].rankBoard" :disabled="busy"><option>爆款榜</option><option>趋势榜</option><option>带货榜</option><option>常销榜</option></select></label>
                    <label>类目件数<input v-model.number="quotaAddDraft[source.key].target" type="number" min="1" :max="sourceQuotaRemainder(source.key) || 1" step="1" :disabled="busy"></label>
                  </div>
                  <button class="btn" type="button" :disabled="busy || !global.sources[source.enabledKey] || sourceQuotaRemainder(source.key) < 1" @click="addQuotaRule(source.key)">添加{{ source.label }}类目配额</button>
                  </template>
                  <small class="hint">{{ source.key === 'hotSpot' ? '热点仅支持一级类目。' : '支持一级、二级、三级类目。' }}余量不足时先增加来源合计；排除类目仍不可选入配额。</small>
                </section>
              </div>
              <p class="hint">三来源合计：{{ quotaPoolTarget }} 件（最多 2000 件）。下方可修改类目数量；其他允许类目的余量自动调整。</p>
              <p class="hint">依次读取选品广场、热点趋势和联盟榜单，每轮保存后再继续。重复商品归入先出现且仍缺额的规则；指定品类规则可排在来源余量规则前。各来源配额分别记录。共享池有效候选达到 {{ CANDIDATE_POOL_START_PERCENT }}% 后，按账号顺序选品。全批首轮选品结束后统一发布。排除类目及统一筛选条件始终生效，热点、榜单正常读取后的缺额由相同类目范围的广场补足，待补证商品不计入门槛。</p>
              <div v-for="(rule, index) in global.candidatePoolQuotas" :key="rule.id" class="form-grid candidate-quota-rule">
                <div class="candidate-quota-rule-title"><strong>规则 {{ index + 1 }} · {{ quotaSourceLabel(rule.sourceKey) }}</strong><small>{{ rule.categoryPath.length ? '指定类目 · 包含在来源合计中' : '来源余量 · 随类目数量自动调整' }}</small></div>
                <label v-if="rule.sourceKey === 'allianceRank'">榜单<select v-model="rule.rankBoard" :disabled="busy">
                  <option>爆款榜</option><option>趋势榜</option><option>带货榜</option><option>常销榜</option>
                </select></label>
                <label v-if="rule.categoryPath.length">类目<select :value="rule.categoryPath.join('|')" :disabled="busy" @change="setQuotaCategory(rule, ($event.target as HTMLSelectElement).value)">
                  <option disabled value="">选择具体类目</option>
                  <option v-for="category in quotaCategoryOptionsForSource(rule.sourceKey)" :key="category.path.join('|')" :value="category.path.join('|')">{{ category.label }}（{{ category.id }}）</option>
                </select></label>
                <label v-else>类目范围<input value="该来源的其他允许类目" readonly></label>
                <label>目标件数<input type="number" min="1" max="2000" step="1" :value="rule.target" :readonly="!rule.categoryPath.length" :disabled="busy" @change="setQuotaTarget(rule, $event.target as HTMLInputElement)"></label>
                <div><button type="button" :disabled="busy || index === 0" @click="moveQuotaRule(index, -1)">上移</button>
                  <button type="button" :disabled="busy || index === global.candidatePoolQuotas.length - 1" @click="moveQuotaRule(index, 1)">下移</button>
                  <button v-if="rule.categoryPath.length" type="button" :disabled="busy" @click="removeQuotaRule(rule)">删除类目</button></div>
              </div>
              <div v-if="activeQuotaPool?.mode === 'quota'">
                <p v-for="progress in activeQuotaPool.quotaProgress" :key="progress.ruleId" class="hint">
                  {{ quotaProgressLabel(progress.ruleId) }}：{{ progress.collected }}/{{ progress.effectiveTarget ?? progress.target }}，原配额 {{ progress.target }}，转入 {{ progress.transferredIn ?? 0 }}、转出 {{ progress.transferredOut ?? 0 }}，缺 {{ progress.deficit }} 件
                </p>
                <p v-for="(transfer, index) in activeQuotaPool.quotaTransfers ?? []" :key="`${transfer.fromRuleId}-${transfer.toRuleId}-${index}`" class="hint">
                  缺额转移：{{ quotaProgressLabel(transfer.fromRuleId) }} → {{ quotaProgressLabel(transfer.toRuleId) }}，{{ transfer.count }} 件
                </p>
              </div>
            </template>
          </section>

          <section v-if="settingsSection === 'advanced'" id="global-quota" class="card">
            <h2>客户端发布排期上限</h2>
            <div class="form-grid">
              <label>同账号同商品每日上限（条）<input v-model.number="global.quota.perProductVideos" type="number" min="1" :disabled="busy"></label>
              <label>每账号每日上限（条）<input v-model.number="global.quota.perAccountVideos" type="number" min="1" :disabled="busy"></label>
            </div>
            <p class="hint">这里决定客户端每天安排多少条。超过当天可用额度的任务会顺延。</p>
            <details class="compact-help settings-legacy-options">
              <summary>旧版执行选项</summary>
              <div class="form-grid">
                <label>置顶发布时间<input v-model="global.execution.pinTime" type="time" :disabled="busy"></label>
                <label>随机间隔下限（分钟）<input v-model.number="global.execution.randomIntervalMin" type="number" min="0" :disabled="busy"></label>
                <label>随机间隔上限（分钟）<input v-model.number="global.execution.randomIntervalMax" type="number" min="0" :disabled="busy"></label>
              </div>
            </details>
          </section>
        </template>

        <template v-else>
          <div v-if="['pool', 'filters', 'advanced'].includes(settingsSection) && accountId !== null && !accountSettingsReady" class="card">
            <p class="hint" role="status">{{ readingSettingsAccountId === accountId ? '正在读取账号设置…' : '请先读取账号设置。' }}</p>
            <button v-if="readingSettingsAccountId !== accountId" class="btn" type="button" :disabled="busy"
              @click="readVisibleAccountSettings">重新读取账号设置</button>
          </div>
          <template v-else>
          <section v-if="settingsSection === 'pool'" class="card">
            <h2>此账号的来源条件</h2>
            <p class="hint">共享候选池的采集账号和总数在「默认设置 → 候选池设置」中调整。</p>
            <SelectionFilterEditor v-if="accountId !== null && accountFilterOverridesEnabled"
              v-model="accountFilterDraft" title="候选来源" section="sources"
              :filter-groups="filterGroups" :feature-options="featureOptions" :rank-category-options="quotaCategoryOptions"
              :disabled="busy" />
            <p v-else class="hint">此账号继承默认来源条件。可在「商品筛选」开启单独筛选。</p>
          </section>
          <section v-if="settingsSection === 'filters' && accountId !== null" id="account-mode" class="card">
            <h2>此账号的选品类目</h2>
            <p class="hint">账号可继承通用数据/品类模式，也可单独切换；切换为单独模式后，可在下方配置本账号排除类目。</p>
            <div class="category-mode-options" role="group" aria-label="账号选品模式">
              <label><input v-model="accountDraft.selectionMode" type="radio" name="account-selection-mode-settings" value="inherit" :disabled="busy"> 沿用默认类目设置</label>
              <label><input v-model="accountDraft.selectionMode" type="radio" name="account-selection-mode-settings" value="general" :disabled="busy"> 全部类目（可排除）</label>
              <label><input v-model="accountDraft.selectionMode" type="radio" name="account-selection-mode-settings" value="category" :disabled="busy"> 按类目选品</label>
            </div>
            <p v-if="accountDraft.selectionMode === 'inherit'" class="hint">当前通用模式：{{ global.selectionMode === 'category' ? '品类模式' : '通用数据模式（全部类目，排除 ' + selectedCategoryCount(global.excludedCategorySelection) + ' 个类目）' }}。</p>
            <p v-else-if="accountDraft.selectionMode === 'general'" class="hint">该账号使用通用数据模式，并应用本账号设置中的 {{ selectedCategoryCount(accountDraft.excludedCategorySelection) }} 个排除类目。</p>
            <p v-else class="hint">该账号使用品类模式；下方排除类目会在选定的品类范围内继续生效。</p>
            <details v-if="accountDraft.selectionMode !== 'inherit'" class="category-picker">
              <summary>排除类目（本账号）· 已选 {{ selectedCategoryCount(accountDraft.excludedCategorySelection) }} 项</summary>
            <p class="hint">可为当前账号勾选多个类目。点“展开下级”浏览子类目。全选、反选和清空只影响当前列显示的类目。排除三级时按其二级父类目整支排除。</p>
              <div class="category-grid">
                <div v-for="(group, index) in [level1Options, accountExcludedLevel2Options, accountExcludedLevel3Options]" :key="index" class="category-level">
                  <label>{{ ['排除一级类目', '排除二级类目', '排除三级类目'][index] }}</label>
                  <div class="category-options">
                    <div v-for="item in group" :key="item.id" class="category-option">
                      <label>
                      <input
                        type="checkbox"
                        :checked="accountDraft.excludedCategorySelection[(['level1', 'level2', 'level3'][index] as CategoryLevel)].includes(item.id)"
                        :disabled="busy"
                        @change="toggleExcludedCategory(item.id, (['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', ($event.target as HTMLInputElement).checked)"
                      >
                      <span>{{ item.name }}</span>
                      </label>
                      <button v-if="index < 2" type="button" :disabled="busy" @click="showExcludedCategoryChildren(item.id, (['level1', 'level2'][index] as CategoryLevel), 'account')">展开下级</button>
                    </div>
                  <div v-if="!group.length" class="category-empty">{{ index === 0 ? '登录百应后等待类目捕获' : '请在上一级点击“展开下级”' }}</div>
                  </div>
                  <div class="mini-actions"><button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'all')">全选</button><button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'invert')">反选</button><button :disabled="busy || !group.length" @click="excludedCategoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'clear')">清空</button></div>
                </div>
              </div>
            </details>
            <template v-if="accountDraft.selectionMode === 'category' || (accountDraft.selectionMode === 'inherit' && global.selectionMode === 'category')">
            <div class="category-mode-options" role="group" aria-label="账号品类筛选策略">
              <label><input v-model="accountDraft.categoryMode" type="radio" name="account-category-mode-settings" value="inherit" :disabled="busy"> 沿用通用设置</label>
              <label><input v-model="accountDraft.categoryMode" type="radio" name="account-category-mode-settings" value="auto" :disabled="busy"> 自动推荐</label>
              <label><input v-model="accountDraft.categoryMode" type="radio" name="account-category-mode-settings" value="manual" :disabled="busy"> 手动选择类目</label>
            </div>
            <p v-if="accountDraft.categoryMode === 'inherit'" class="hint">
              当前沿用通用设置：{{ global.selectionMode !== 'category' ? '通用数据模式，排除 ' + selectedCategoryCount(global.excludedCategorySelection) + ' 个类目' : global.categoryMode === 'manual' ? '手动筛选 ' + selectedCategoryCount(global.categorySelection) + ' 个类目' : '按百应当前可见高分商品自动推荐重点类目' }}。
            </p>
            <p v-else-if="accountDraft.categoryMode === 'auto'" class="hint">此账号会按百应当前可见高分商品自动推荐重点类目。</p>
            <template v-else>
              <p class="hint">勾选的一级、二级或三级类目均可作为范围；只筛当前可见商品，不会按类目搜索或翻页。已选 {{ selectedCategoryCount(accountDraft.categorySelection) }} 项。</p>
            <div class="category-grid">
              <div v-for="(group, index) in [level1Options, accountLevel2Options, accountLevel3Options]" :key="index" class="category-level">
                <label>{{ ['一级类目', '二级类目', '三级类目'][index] }}</label>
                <div class="category-options">
                  <label v-for="item in group" :key="item.id" class="category-option">
                    <input
                      type="checkbox"
                      :checked="accountDraft.categorySelection[(['level1', 'level2', 'level3'][index] as CategoryLevel)].includes(item.id)"
                      @change="toggleCategory(item.id, (['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', ($event.target as HTMLInputElement).checked)"
                    >
                    <span>{{ item.name }}</span>
                  </label>
                  <div v-if="!group.length" class="category-empty">{{ index === 0 ? '登录百应后等待类目捕获' : '请先选择上一级类目' }}</div>
                </div>
                <div class="mini-actions"><button @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'all')">全选</button><button @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'invert')">反选</button><button @click="categoryAction((['level1', 'level2', 'level3'][index] as CategoryLevel), 'account', 'clear')">清空</button></div>
              </div>
            </div>
            </template>
            </template>
          </section>
          <p v-if="settingsSection === 'advanced' && accountId === null" class="card hint">请选择要设置的账号。</p>
          <section v-if="settingsSection === 'advanced' && accountId !== null" id="account-quota" class="card">
            <h2>此账号的每日发布上限</h2>
            <label class="check-row account-filter-toggle">
              <input v-model="accountDraft.dailyQuotaOverride.enabled" type="checkbox" :disabled="busy">
              单独设置此账号的每日限额
            </label>
            <div class="form-grid">
              <label>每日发布条数<input v-model.number="accountDraft.dailyQuotaOverride.perAccountVideos" type="number" min="1" :disabled="busy || !accountDraft.dailyQuotaOverride.enabled"></label>
            </div>
            <p class="hint">关闭时继承每日发布 {{ global.quota.perAccountVideos }} 条。额度用于排期和发布，已加车商品按原任务续做。</p>
          </section>
          <section v-if="settingsSection === 'filters'" id="account-filters" class="card">
            <label v-if="accountId !== null" class="check-row account-filter-toggle">
              <input type="checkbox" :checked="accountFilterOverridesEnabled" :disabled="busy"
                @change="setAccountFilterOverrides(($event.target as HTMLInputElement).checked)">
              为此账号单独设置商品筛选和来源条件
            </label>
            <SelectionFilterEditor v-if="accountId !== null && accountFilterOverridesEnabled"
              v-model="accountFilterDraft" title="此账号的商品筛选条件" section="filters" :show-target="false"
              :filter-groups="filterGroups" :feature-options="featureOptions" :rank-category-options="quotaCategoryOptions"
              :filter-catalog-updated-at="filterCatalogUpdatedAt" :disabled="busy"
              :show-sync="true" :syncing="busy" @sync="refreshFilterCatalog" />
            <template v-else>
              <h2>此账号的商品筛选条件</h2>
              <p class="hint">{{ accountId === null ? '请选择要设置的账号。' : '当前继承默认商品筛选和来源条件。' }}</p>
            </template>
          </section>
          <section v-if="settingsSection === 'advanced' && accountId !== null" id="account-path" class="card">
            <div class="section-title"><h2>此账号的视频与浏览器目录</h2><button class="btn" :disabled="busy" @click="resetAccountPaths">恢复两个路径默认值</button></div>
            <label class="path-field">视频保存位置<div><input v-model="accountDraft.downloadPath" placeholder="留空使用软件默认位置"><button class="btn" @click="chooseDownloadPath">选择文件夹</button><button class="btn" @click="accountDraft.downloadPath = ''">恢复默认</button></div></label>
            <details class="compact-help browser-profile-advanced" :open="Boolean(accountDraft.browserProfilePath) || undefined"><summary>浏览器登录资料（{{ accountDraft.browserProfilePath ? '已自定义' : '使用默认' }}，一般无需修改）</summary>
              <label class="path-field">浏览器登录资料文件夹<div><input v-model="accountDraft.browserProfilePath" placeholder="留空使用软件默认位置"><button class="btn" @click="chooseProfilePath">选择文件夹</button><button class="btn" @click="accountDraft.browserProfilePath = ''">恢复默认</button></div></label>
              <p class="hint">这里不是视频保存位置。自定义文件夹必须包含 Chrome 的 Default 文件夹；不确定时请点“恢复默认”。</p>
            </details>
            <p v-if="accountPathsHaveUnsavedChanges" class="hint warning">路径有未保存修改；新批次仍会使用上次保存的目录。点击“保存账号设置”后才生效；已有素材不会移动，已开始处理的恢复批次沿用原路径。</p>
          </section>
          </template>
        </template>

      </div>

      <aside v-if="browserVisible" class="browser-panel">
        <BrowserPane default-target="baiying" :profile-key="browserProfileKey" :profile-path="accountDraft.browserProfilePath || undefined" />
      </aside>
    </div>
      <footer class="selection-settings-dialog-footer">
        <span>保存用于新批次；已有批次沿用本批保存条件</span>
        <div>
          <button class="btn" type="button" :disabled="busy" @click="closeSelectionSettingsDialog">关闭</button>
          <button class="btn primary" type="button" :disabled="selectionSettingsSaveDisabled" @click="saveSelectionSettingsAndClose">
            {{ selectionSettingsSaveLabel }}
          </button>
        </div>
      </footer>
      </div>
    </details>
    <Teleport to="body">
      <section v-if="candidateDetails" class="candidate-detail-mask" @click.self="closeCandidateDetails" @keydown.esc.window.stop="closeCandidateDetails">
        <div class="candidate-detail-dialog" role="dialog" aria-modal="true" aria-labelledby="candidate-detail-title">
          <header class="candidate-detail-head">
            <div><h2 id="candidate-detail-title">候选商品详情</h2><p>本机已保存的信息；消费账号仍须按精确商品 ID 核验后才能加车。</p></div>
            <button ref="candidateDetailsCloseButton" class="btn" type="button" aria-label="关闭候选商品详情" @click="closeCandidateDetails">关闭</button>
          </header>
          <div class="candidate-detail-body">
            <section v-for="group in candidateDetailGroups" :key="group.title" class="candidate-detail-group">
              <h3>{{ group.title }}</h3>
              <dl class="candidate-detail-fields">
                <div v-for="field in group.fields" :key="field.label"><dt>{{ field.label }}</dt><dd>{{ field.value }}</dd></div>
              </dl>
            </section>
          </div>
        </div>
      </section>
    </Teleport>
    <Teleport to="body">
      <section
        v-if="bannedWordsDialogOpen"
        class="banned-words-mask"
        @click.self="bannedWordsDialogOpen = false"
        @keydown.esc.window.stop="bannedWordsDialogOpen = false"
      >
        <div class="banned-words-dialog" role="dialog" aria-modal="true" aria-labelledby="banned-words-title">
          <header class="banned-words-head">
            <h2 id="banned-words-title">屏蔽词</h2>
            <button class="btn" type="button" aria-label="关闭屏蔽词" @click="bannedWordsDialogOpen = false">×</button>
          </header>
          <p class="hint">商品名称包含任一词即排除；屏蔽词全局生效。封建迷信相关词由系统强制保留，其他屏蔽词可编辑。</p>
          <p class="hint">原型中的达人、账号和店铺名称已加入默认词表。当前按名称包含匹配；「小明、与辉、朱朱、亮亮、安安」等短词可能误排正常商品，可在列表中删除。</p>
          <textarea v-model="bannedWordsText" class="ban-words" spellcheck="false" aria-label="全局屏蔽词列表" :disabled="busy"></textarea>
          <section class="banned-words-suggestions" aria-label="商城推荐标题候选词">
            <div class="banned-words-suggestion-head">
              <strong>可选的商城标题过滤词</strong>
              <button class="btn" type="button" :disabled="busy" @click="appendOptionalMallTitleBannedWords">加入未添加项</button>
            </div>
            <p class="hint">参考抖音商城推荐标题规范：{{ OPTIONAL_MALL_TITLE_BANNED_WORDS.join('、') }}。这些词不默认屏蔽，也不代表平台禁售；加入后会按商品名称包含规则全局排除，编辑完成仍需保存默认设置。</p>
          </section>
          <footer class="banned-words-foot">
            <span class="hint">关闭后仍需点击页面底部「保存默认设置」使修改生效。</span>
            <button class="btn primary" type="button" @click="bannedWordsDialogOpen = false">完成</button>
          </footer>
        </div>
      </section>
    </Teleport>
    <Teleport to="body">
      <section
        v-if="loginPreflight"
        class="login-preflight-mask"
        @click.self="!loginPreflight.checking && (loginPreflight = null)"
        @keydown.esc.window.stop="!loginPreflight.checking && (loginPreflight = null)"
      >
        <div class="login-preflight-dialog" role="dialog" aria-modal="true" aria-labelledby="login-preflight-title">
          <header class="login-preflight-head">
            <div>
              <h2 id="login-preflight-title">选品前请确认账号登录</h2>
              <p v-if="loginPreflight.batchId">先处理当前账号的登录状态；批次已保存，其他账号浏览器不会提前启动。</p>
              <p v-else>每个执行账号都需要分别登录百应和抖音创作者中心。两站任一未确认时，不会创建或恢复选品批次。</p>
            </div>
            <button class="btn" type="button" aria-label="关闭登录检查" :disabled="loginPreflight.checking" @click="loginPreflight = null">×</button>
          </header>
          <p v-if="loginPreflight.checking" class="login-preflight-progress">{{ loginPreflight.batchId ? '正在检查当前账号的百应和创作者中心登录状态，请稍候。' : '正在逐个检查账号的两站登录状态，请稍候。' }}</p>
          <p v-else-if="loginPreflightReady(loginPreflight.accounts)" class="login-preflight-success">{{ loginPreflight.batchId ? '当前账号的百应和创作者中心均已确认。点击「继续选品」后会从当前账号继续。' : '每个账号的百应和创作者中心均已自动或手动确认。点击「继续选品」后将进入选品流程。' }}</p>
          <p v-else class="login-preflight-warning">{{ loginPreflight.batchId ? '批次已保存，当前账号尚未执行选品，后续账号也未启动。请先打开未登录的平台完成登录/验证，再点击「重新检查登录状态」。' : '尚未创建或修改批次。请先打开未登录的平台完成登录/验证，再点击「重新检查登录状态」。' }}显示“需要登录”或“需要人工验证”时必须重新检查通过，不能跳过。</p>
          <div class="login-preflight-list">
            <article v-for="item in loginPreflight.accounts" :key="item.accountId" class="login-preflight-account">
              <strong>{{ item.accountName }}（ID {{ item.accountId }}）</strong>
              <div class="login-preflight-platform">
                <span>
                  <b>百应</b>
                  <em :class="['login-state', item.manualBaiyingConfirmed ? 'logged_in' : item.baiying.state]">{{ item.manualBaiyingConfirmed ? '已手动确认' : loginStateLabel(item.baiying.state) }}</em>
                  <small>{{ item.baiying.message }}</small>
                </span>
                <div class="login-preflight-actions">
                  <button class="btn" type="button" :disabled="loginPreflight.checking || openingLoginTarget !== null" @click="openPreflightLogin(item, 'baiying')">
                    {{ openingLoginTarget === `${item.accountId}:baiying` ? '正在打开…' : '打开百应登录' }}
                  </button>
                  <button
                    v-if="item.baiying.state === 'unknown'"
                    class="btn mini"
                    type="button"
                    :disabled="loginPreflight.checking || !!item.contextError || !(item.resolvedProfilePath || item.profilePath)"
                    @click="toggleManualLoginConfirmation(item, 'baiying')"
                  >{{ item.manualBaiyingConfirmed ? '已确认（撤销）' : '我已确认登录' }}</button>
                </div>
              </div>
              <div class="login-preflight-platform">
                <span>
                  <b>抖音创作者中心</b>
                  <em :class="['login-state', item.manualCreatorCenterConfirmed ? 'logged_in' : item.creatorCenter.state]">{{ item.manualCreatorCenterConfirmed ? '已手动确认' : loginStateLabel(item.creatorCenter.state) }}</em>
                  <small>{{ item.creatorCenter.message }}</small>
                </span>
                <div class="login-preflight-actions">
                  <button class="btn" type="button" :disabled="loginPreflight.checking || openingLoginTarget !== null" @click="openPreflightLogin(item, 'creatorCenter')">
                    {{ openingLoginTarget === `${item.accountId}:creatorCenter` ? '正在打开…' : '打开创作者中心登录' }}
                  </button>
                  <button
                    v-if="item.creatorCenter.state === 'unknown'"
                    class="btn mini"
                    type="button"
                    :disabled="loginPreflight.checking || !!item.contextError || !(item.resolvedProfilePath || item.profilePath)"
                    @click="toggleManualLoginConfirmation(item, 'creatorCenter')"
                  >{{ item.manualCreatorCenterConfirmed ? '已确认（撤销）' : '我已确认登录' }}</button>
                </div>
              </div>
            </article>
          </div>
          <footer class="login-preflight-foot">
            <button class="btn" type="button" :disabled="loginPreflight.checking" @click="recheckSelectionLogins">
              {{ loginPreflight.checking ? '正在检查…' : '重新检查登录状态' }}
            </button>
            <button
              v-if="loginPreflightReady(loginPreflight.accounts)"
              class="btn primary"
              type="button"
              :disabled="loginPreflight.checking || busy"
              @click="continueAfterLoginPreflight"
            >继续选品</button>
            <button v-else class="btn" type="button" :disabled="loginPreflight.checking" @click="loginPreflight = null">稍后处理</button>
          </footer>
        </div>
      </section>
    </Teleport>
  </section>
</template>

<style scoped>
.candidate-quota-modes{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}.candidate-quota-modes .btn.active{border-color:var(--brand);background:var(--brand-soft);color:var(--brand)}
.candidate-quota-sources{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:10px}.candidate-quota-source{display:flex;flex-direction:column;gap:8px;min-width:0;padding:12px;border:1px solid var(--border);border-radius:var(--radius-control);background:var(--bg-panel)}
.candidate-quota-source-head{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}.candidate-quota-source-head>strong{font-size:13px}.candidate-quota-source>label,.candidate-quota-add-options>label{display:flex;flex-direction:column;gap:5px;color:var(--text-muted);font-size:12px}.candidate-quota-source-head>label{display:flex;align-items:center;gap:5px;font-size:12px;color:var(--text-muted)}
.candidate-quota-source input[type=number],.candidate-quota-source select{width:100%;min-width:0;height:32px;box-sizing:border-box;padding:0 8px;border:1px solid var(--border);border-radius:var(--radius-control);background:var(--bg-panel);color:var(--text);font:inherit}.candidate-quota-source .hint{margin:0;font-size:12px}.candidate-quota-add-options{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.candidate-quota-rule{padding:10px;border:1px solid var(--border);border-radius:var(--radius-control)}.candidate-quota-rule-title{display:flex;flex-direction:column;gap:5px;justify-content:center;font-size:12px}.candidate-quota-rule-title small{color:var(--text-muted)}.candidate-quota-rule input[readonly]{color:var(--text-muted);background:var(--bg-app)}
@media(max-width:900px){.candidate-quota-sources{grid-template-columns:1fr}}
.account-settings-mask { position: fixed; inset: 0; z-index: 1200; display: grid; place-items: center; overflow: auto; padding: 16px; background: rgb(15 23 42 / 46%); }
.account-settings-dialog { display: flex; flex: 0 1 auto; flex-direction: column; width: min(1120px, 96vw); height: min(92vh, 900px); max-height: calc(100vh - 32px); min-height: 0; overflow: hidden; border: 1px solid var(--border); border-radius: 10px; background: var(--bg-panel); box-shadow: 0 18px 56px rgb(15 23 42 / 24%); }
.account-settings-head, .account-settings-foot { display: flex; align-items: center; justify-content: space-between; gap: 14px; padding: 15px 18px; border-bottom: 1px solid var(--border); }
.account-settings-head, .account-settings-foot { flex: 0 0 auto; }
.account-settings-head h2 { margin: 0; font-size: 18px; }
.account-settings-head p { margin: 4px 0 0; color: var(--text-muted); font-size: 12px; }
.account-settings-head-actions { display: flex; flex-wrap: wrap; gap: 7px; }
.account-settings-body { flex: 1 1 auto; height: 0; min-height: 0; overflow-x: hidden; overflow-y: auto; overscroll-behavior: contain; scrollbar-gutter: stable; padding: 14px 18px; }
.account-settings-body > .card { margin-top: 10px; }
.account-settings-foot { justify-content: flex-end; border-top: 1px solid var(--border); border-bottom: 0; }
.account-settings-dialog .category-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.account-filter-toggle { margin-bottom: 7px; color: var(--text); font-size: 13px; }
.account-inherit-state { margin: 10px 0 0; padding: 9px 11px; border-radius: 6px; background: var(--bg-placeholder); color: var(--text-muted); font-size: 12px; }
.account-settings-dialog .filter-editor { padding-top: 12px; border-top: 1px solid var(--border); }
.account-settings-dialog .category-options { max-height: 210px; overflow-y: auto; }
.account-settings-dialog .path-field > div { display: flex; gap: 7px; }
.account-settings-dialog .path-field input { flex: 1; min-width: 120px; }
.account-settings-dialog .path-field button { white-space: nowrap; }
.selection-page { display: flex; flex: 1 1 auto; flex-direction: column; width: 100%; height: 100%; min-width: 0; min-height: 0; gap: 7px; overflow: hidden; color: var(--text); }
.selection-page > :not(.selection-list-region) { flex-shrink: 0; }
.selection-list-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.selection-list-toolbar .active { color: var(--brand); border-color: var(--brand); background: var(--brand-soft); }
.selection-preview-action { margin-left: auto; }
.selection-list-region { display: flex; flex: 1 1 auto; min-width: 0; min-height: 0; overflow: hidden; }
.selection-list-region .selection-list-panel { display: flex; flex: 1 1 auto; flex-direction: column; gap: 7px; min-width: 0; min-height: 0; margin: 0; overflow: hidden; }
.selection-list-panel > :not(.selection-list-scroll):not(.active-pool-items) { flex-shrink: 0; }
.selection-list-scroll, .selection-list-panel > .active-pool-items { flex: 1 1 auto; min-height: 0; overflow: auto; overscroll-behavior: contain; scrollbar-gutter: stable; }
.selection-list-panel > .active-pool-items { max-height: none; margin: 0; }
.selection-list-scroll .saved-pool-items { max-height: none; overflow: visible; }
.selection-list-empty { margin: auto; padding: 12px; color: var(--text-muted); }
.selection-history-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.selection-history-tools .saved-pool-search { margin: 0; }
.selection-info-mask { display: grid; place-items: center; padding: 16px; }
.selection-info-dialog { box-sizing: border-box; display: flex; flex-direction: column; gap: 8px; width: min(1040px, 100%); max-height: calc(100vh - 32px); min-height: 0; padding: 14px; overflow: hidden; border-radius: var(--radius); background: var(--bg-panel); box-shadow: var(--shadow-float); }
.selection-info-dialog > header { flex: 0 0 auto; }
.selection-info-dialog > header h2 { margin: 0; font-size: 17px; }
.selection-info-content { display: flex; flex-direction: column; gap: 8px; min-height: 0; overflow: auto; overscroll-behavior: contain; }
.selection-info-content > * { flex-shrink: 0; }
.account-selection-dialog { width: min(1040px, calc(100vw - 32px)); color: var(--text); border: 1px solid var(--border); }
.account-selection-dialog:not([open]) { display: none; }
.account-selection-dialog::backdrop { background: rgb(0 0 0 / 38%); }
.account-selection-actions { display: flex; gap: 8px; }
.account-selection-table { overflow-x: auto; border: 1px solid var(--border); border-radius: var(--radius); }
.account-selection-table table { width: 100%; border-collapse: collapse; }
.account-selection-table th, .account-selection-table td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; }
.account-selection-table thead th, .account-selection-table td:nth-child(2) { white-space: nowrap; }
.account-selection-table tbody tr:last-child > * { border-bottom: 0; }
.account-selection-table small { display: block; margin-top: 2px; color: var(--text-muted); }
.account-selection-active { background: var(--bg-soft, #edf5ff); }
.account-selection-details h3 { margin: 8px 0; font-size: 14px; }
.selection-path-warning { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-shrink: 0; margin: 0; padding: 10px 12px; border: 1px solid #e8cf96; border-radius: var(--radius); background: #fff8e9; color: #74511c; font-size: 12px; line-height: 1.5; }
.selection-path-warning .btn { flex-shrink: 0; }
.selection-top-feedback { flex-shrink: 0; margin: 0; line-height: 1.5; }
.client-advanced { flex-shrink: 0; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); box-shadow: var(--shadow-card); }
.client-advanced > summary { cursor: pointer; padding: 12px 14px; color: var(--text); font-size: 13px; font-weight: 600; }
.client-advanced[open] > summary { border-bottom: 1px solid var(--border); }
.client-advanced .daily-selection-schedule { margin: 10px; }
.selection-settings-advanced .advanced-actions { display: flex; gap: 8px; padding: 10px 12px 0; }
.selection-settings-advanced .tabs { margin: 10px 12px 0; }
.selection-settings-advanced[open] { display: flex; flex: 1 1 0; flex-direction: column; min-height: 0; overflow: hidden; }
.selection-settings-advanced[open] > summary, .selection-settings-advanced[open] > .selection-settings-dialog-content > .advanced-actions, .selection-settings-advanced[open] > .selection-settings-dialog-content > .tabs { flex: 0 0 auto; }
.selection-settings-advanced[open] > .selection-settings-dialog-content { display: flex; flex: 1 1 0; flex-direction: column; min-height: 0; overflow: hidden; }
.selection-settings-advanced .body-layout { flex: 1 1 0; min-height: 0; max-height: none; padding: 10px 12px 12px; }
.selection-settings-dialog-backdrop { position: fixed; inset: 0; z-index: 1199; background: rgb(15 23 42 / 48%); backdrop-filter: blur(1px); }
.selection-settings-advanced--dialog { position: fixed; z-index: 1200; top: 50%; left: 50%; width: min(1680px, calc(100vw - 32px)); height: min(92vh, 900px); max-width: none; max-height: calc(100vh - 20px); min-height: 0; margin: 0; transform: translate(-50%, -50%); border-radius: 12px; box-shadow: 0 24px 72px rgb(15 23 42 / 30%); }
.selection-settings-advanced--dialog[open] { flex: none; }
.selection-settings-advanced--dialog > summary { flex: 0 0 auto; padding: 17px 58px 16px 20px; font-size: 17px; }
.selection-settings-advanced--dialog > .selection-settings-dialog-content { position: absolute; inset: 58px 0 0; display: flex; flex-direction: column; min-height: 0; overflow: hidden; }
.selection-settings-dialog-feedback { flex: 0 0 auto; margin: 8px 18px 0; }
.selection-settings-dialog-close { position: absolute; z-index: 2; top: 10px; right: 14px; width: 34px; height: 34px; border: 1px solid var(--border); border-radius: 7px; background: var(--bg-panel); color: var(--text-muted); font-size: 22px; line-height: 1; }
.selection-settings-dialog-close:hover { border-color: var(--brand); color: var(--brand); }
.selection-settings-advanced--dialog .advanced-actions { flex: 0 0 auto; padding: 8px 18px 0; }
.selection-settings-advanced--dialog .advanced-actions > button:first-child { display: none; }
.selection-settings-advanced--dialog .tabs { flex: 0 0 auto; margin: 8px 18px 0; }
.selection-settings-advanced--dialog .body-layout { flex: 1 1 auto; height: 0; min-height: 0; padding: 8px 18px 12px; }
.selection-settings-advanced--dialog .settings-scroll { flex: 1 1 auto; width: 100%; height: 100%; min-height: 0; }
.selection-settings-advanced--dialog .browser-panel { display: none; }
.selection-settings-dialog-footer { flex: 0 0 auto; display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 18px; border-top: 1px solid var(--border); background: var(--bg-panel); color: var(--text-muted); font-size: 12px; }
.selection-settings-dialog-footer > div { display: flex; gap: 8px; }
.page-head { position: relative; z-index: 3; display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 4px 0; background: var(--bg-app); }
.head-actions { display: flex; gap: 8px; flex-wrap: wrap; }
.selection-pause-action, .selection-end-action { min-height: 36px; padding: 7px 14px; font-weight: 700; }
.selection-pause-action { border-color: #d97706; background: #fff4dd; color: #824900; }
.selection-pause-action:hover:not(:disabled) { border-color: #b45309; background: #ffebbd; }
.selection-end-action { border-color: #dc2626; background: #fff1f1; color: #991b1b; }
.selection-end-action:hover:not(:disabled) { border-color: #b91c1c; background: #ffe0e0; }
.selection-manual-pause-banner { margin: 8px 0; padding: 11px 13px; border: 1px solid #d97706; border-radius: var(--radius); background: #fff8e8; color: #704b00; font-size: 12px; font-weight: 600; line-height: 1.5; }
.daily-selection-schedule { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; padding: 11px 14px; border: 1px solid #cfdef8; border-radius: var(--radius); background: linear-gradient(110deg, #f5f9ff, #ffffff); font-size: 12px; box-shadow: var(--shadow-card); }
.daily-selection-copy { display: flex; flex-direction: column; gap: 3px; min-width: 190px; margin-right: auto; }
.daily-selection-copy span, .daily-schedule-login-hint { color: var(--text-muted); }
.daily-schedule-toggle, .daily-schedule-time { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.daily-schedule-time input { min-height: 30px; border: 1px solid var(--border); border-radius: 5px; padding: 3px 6px; color: var(--text); background: var(--bg-panel); }
.daily-schedule-login-hint { max-width: 210px; }
.page-head h1 { margin: 0; font-size: 20px; }
.page-head p, .hint { margin: 5px 0 0; color: var(--text-muted); font-size: 12px; line-height: 1.55; }
.tabs { display: flex; gap: 6px; border-bottom: 1px solid var(--border); }
.tabs button { padding: 8px 12px; border: 0; border-bottom: 2px solid transparent; background: transparent; color: var(--text-muted); }
.tabs button.active { border-bottom-color: var(--brand); color: var(--brand); }
.tabs .account-state { margin-left: auto; cursor: default; }
.account-statuses { color: var(--text-muted); font-size: 12px; }
.account-statuses summary { width: fit-content; cursor: pointer; }
.account-statuses span { display: inline-flex; margin: 7px 14px 0 0; }
.selection-manual-accounts > div { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 8px; }
.selection-manual-accounts span { margin: 0; }
.global-download-path { margin-top: 10px; }
.selection-progress-card { padding: 11px 13px; border: 1px solid #93c5fd; border-radius: var(--radius); background: var(--brand-soft); color: #1e3a8a; }
.selection-progress-card.finished { border-color: #86efac; background: #f0fdf4; color: #166534; }
.selection-progress-card.needs-retry { border-color: #f0c36d; background: #fff8e8; color: #704b00; }
.selection-progress-card.failed { border-color: #fecaca; background: #fef2f2; color: #991b1b; }
.selection-cooldown { margin: 10px 0; padding: 11px 13px; border: 1px solid #f0c36d; border-radius: var(--radius); background: #fff8e8; color: #704b00; }
.selection-cooldown p { margin: 5px 0 0; font-size: 12px; }
.selection-diagnostic { margin: 4px 0 8px; color: var(--text-muted); font-size: 11px; }
.selection-diagnostic summary { cursor: pointer; }
.selection-diagnostic pre { max-height: 180px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
.selection-progress-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.selection-progress-head span, .selection-progress-card small, .selection-progress-message { color: var(--text-muted); font-size: 11px; }
.selection-pool-progress { margin-bottom: 8px; }
.batch-stage-progress { margin-bottom: 8px; overflow: hidden; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); }
.batch-stage-overview { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; padding: 12px 14px; }
.batch-stage-overview h2 { margin: 0 0 5px; color: var(--text); font-size: 14px; }
.batch-stage-overview p { margin: 0 0 2px; color: var(--text-muted); font-size: 12px; }
.batch-stage-overview strong { margin-right: 4px; color: var(--brand); font-size: 18px; font-variant-numeric: tabular-nums; }
.batch-stage-overview small { color: var(--text-muted); font-size: 11px; }
.batch-stage-table { overflow-x: auto; }
.batch-stage-table table { width: 100%; border-collapse: collapse; font-size: 12px; }
.batch-stage-table th, .batch-stage-table td { padding: 7px 14px; border-top: 1px solid var(--border); text-align: left; white-space: nowrap; }
.batch-stage-table thead { background: var(--bg-app); color: var(--text-muted); }
.batch-stage-table tbody th { color: var(--text); font-weight: 600; }
.batch-stage-table .current { background: var(--brand-soft); }
.selection-pool-source-progress { display: flex; flex-wrap: wrap; gap: 6px 14px; margin-top: 9px; color: var(--text-muted); font-size: 12px; }
.selection-pool-quota-progress { display: grid; gap: 5px; margin: 7px 0 0; padding-left: 19px; color: var(--text); font-size: 12px; }
.selection-progress-overall { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; margin-top: 8px; }
.selection-progress-overall strong { flex: 0 0 auto; font-size: 24px; line-height: 1; }
.selection-progress-overall span { min-width: 0; overflow: hidden; color: var(--text-muted); font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
.selection-progress-track { position: relative; height: 7px; margin-top: 8px; overflow: hidden; border-radius: 999px; background: rgba(59, 130, 246, .16); }
.selection-progress-fill { display: block; height: 100%; border-radius: inherit; background: var(--brand); transition: width .2s ease; }
.selection-pool-gate-marker { position: absolute; inset-block: 0; width: 2px; background: var(--text-muted); }
.selection-progress-card.failed .selection-progress-fill { background: #dc2626; }
.selection-progress-indeterminate { position: absolute; inset: 0 auto 0 0; width: 35%; border-radius: inherit; background: var(--brand); animation: selection-progress-slide 1.2s ease-in-out infinite alternate; }
.selection-progress-steps { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 5px 8px; margin: 9px 0 0; padding: 0; list-style: none; }
.selection-progress-steps li { display: flex; align-items: center; min-width: 0; gap: 7px; padding: 5px 7px; border: 1px solid rgba(100, 116, 139, .16); border-radius: 6px; color: var(--text-muted); background: rgba(255, 255, 255, .48); font-size: 11px; }
.selection-progress-steps li.running { border-color: #93c5fd; color: var(--brand); background: rgba(219, 234, 254, .7); }
.selection-progress-steps li.completed { color: #15803d; }
.selection-progress-steps li.failed { border-color: #fca5a5; color: #b91c1c; background: rgba(254, 226, 226, .6); }
.selection-progress-step-marker { display: inline-flex; flex: 0 0 19px; width: 19px; height: 19px; align-items: center; justify-content: center; border-radius: 50%; background: rgba(100, 116, 139, .12); font-size: 10px; font-weight: 700; }
.selection-progress-steps li.running .selection-progress-step-marker { background: #dbeafe; }
.selection-progress-steps li.completed .selection-progress-step-marker { background: #dcfce7; }
.selection-progress-steps li.failed .selection-progress-step-marker { background: #fee2e2; }
.selection-progress-steps li strong { min-width: 0; font-weight: 600; }
.selection-progress-step-status { margin-left: auto; flex: 0 0 auto; font-size: 10px; opacity: .8; }
.selection-progress-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 5px 12px; margin-top: 6px; color: var(--text-muted); font-size: 11px; }
.selection-progress-meta strong { color: inherit; font-size: 13px; }
.selection-progress-message { margin: 6px 0 0; line-height: 1.45; }
.selection-progress-result { margin: 7px 0 0; color: var(--text-muted); font-size: 12px; font-weight: 600; line-height: 1.45; }
.selection-progress-card.failed .selection-progress-result { color: #991b1b; }
.selection-progress-details { margin-top: 7px; color: var(--text-muted); font-size: 11px; }
.selection-progress-details > summary, .category-recommendation-more > summary { width: fit-content; cursor: pointer; }
.selection-progress-details[open] > summary { margin-bottom: 4px; }
@keyframes selection-progress-slide { from { transform: translateX(-20%); } to { transform: translateX(210%); } }
.body-layout { display: flex; flex: 1; min-height: 0; gap: 10px; }
.settings-scroll { flex: 1; min-width: 0; min-height: 0; overflow: auto; overscroll-behavior-y: contain; overflow-anchor: none; scrollbar-gutter: stable; padding: 1px 4px 12px 1px; scroll-padding-top: 48px; }
.settings-jumps { display: flex; flex: 0 0 auto; flex-wrap: wrap; gap: 6px; margin: 0 12px; padding: 7px 2px; border-bottom: 1px solid var(--border); background: var(--bg-app); }
.settings-jumps .active { border-color: var(--brand); background: var(--brand-soft); color: var(--brand); font-weight: 600; }
.settings-scope { flex-wrap: wrap; align-items: center; }
.settings-target-card .form-grid { grid-template-columns: minmax(0, 1fr); max-width: 260px; }
.account-publish-target-scroll { overflow-x: auto; }
.account-publish-target-table {
  width: 100%;
  min-width: 420px;
  border-collapse: collapse;
  font-size: 13px;
}
.account-publish-target-table th, .account-publish-target-table td {
  padding: 6px 10px;
  border-bottom: 1px solid var(--border);
  text-align: left;
}
.account-publish-target-table thead { background: var(--bg-app); color: var(--text-muted); }
.account-publish-target-table tbody tr:last-child > * { border-bottom: 0; }
.account-publish-target-table select, .account-publish-target-table input {
  box-sizing: border-box;
  min-height: 30px;
  padding: 3px 7px;
  border: 1px solid var(--border);
  border-radius: var(--radius-control);
  background: var(--bg-panel);
  color: var(--text);
}
.account-publish-target-table input { width: 70px; }
.account-publish-target-table :is(select, input):focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
.account-publish-target-read-error { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.settings-account-scope { display: inline-flex; align-items: center; gap: 8px; min-width: 0; max-width: 100%; }
.settings-account-scope select { min-width: 0; max-width: 100%; }
.settings-collector-list { display: flex; flex-wrap: wrap; gap: 8px 16px; min-width: 0; margin: 0 0 14px; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius-control); }
.settings-collector-list legend, .settings-subheading { color: var(--text); font-size: 13px; font-weight: 600; }
.settings-subheading { margin: 16px 0 8px; }
.settings-legacy-options .form-grid { margin-top: 10px; }
.settings-jumps .btn { flex: 0 0 auto; min-height: 28px; padding: 0 10px; white-space: nowrap; font-size: 12px; }
.browser-panel { width: 43%; min-width: 0; min-height: 0; padding: 10px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); }
.card { margin-bottom: 10px; padding: 14px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); box-shadow: var(--shadow-card); }
.card h2 { margin: 0 0 10px; font-size: 15px; }
.section-title { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.category-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-top: 12px; }
.category-picker { margin-top: 12px; padding: 9px 10px; border: 1px solid var(--border); border-radius: var(--radius); }
.category-picker summary, .compact-help summary { cursor: pointer; color: var(--text); font-size: 12px; font-weight: 600; }
.filter-card > summary { cursor: pointer; color: var(--text); font-size: 15px; font-weight: 600; }
.filter-card[open] > summary { margin-bottom: 12px; }
.account-filter-details { margin-top: 9px; }
.compact-help { margin-top: 8px; }
.browser-profile-advanced { padding: 9px 11px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); }
.browser-profile-advanced .hint { margin: 8px 0 0; }
.category-mode-options { display: flex; flex-wrap: wrap; gap: 8px 18px; margin-top: 10px; }
.category-mode-options label { display: inline-flex; align-items: center; gap: 6px; color: var(--text); font-size: 13px; cursor: pointer; }
.category-mode-options input { margin: 0; accent-color: var(--brand); }
.category-level { min-width: 0; }
.category-plan { display: flex; flex-direction: column; gap: 5px; margin-top: 10px; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); font-size: 12px; }
.category-plan.conflict { border-color: #d98b26; background: #fff8ed; }
.category-plan strong { color: var(--text); }
.category-plan p { margin: 0; line-height: 1.55; }
.category-plan-error { color: #9b5410; }
.category-plan details { color: var(--text-muted); }
.category-plan summary { cursor: pointer; }
.category-plan ol { max-height: 220px; margin: 6px 0 0; padding-left: 24px; overflow: auto; line-height: 1.55; }
.category-level > label, .form-grid label, .path-field { display: flex; flex-direction: column; gap: 5px; color: var(--text-muted); font-size: 12px; }
.category-options { width: 100%; height: 132px; box-sizing: border-box; overflow: auto; padding: 5px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); }
.category-option { display: flex !important; flex-direction: row !important; align-items: center; gap: 7px !important; min-height: 24px; padding: 2px 4px; border-radius: 4px; color: var(--text) !important; cursor: pointer; content-visibility: auto; contain-intrinsic-size: auto 28px; }
.category-option > label { display: flex; align-items: center; gap: 7px; flex: 1; min-width: 0; cursor: pointer; }
.category-option > button { border: 0; background: transparent; color: var(--brand); font-size: 11px; white-space: nowrap; cursor: pointer; }
.category-option:hover { background: var(--brand-soft); }
.category-option input { margin: 0; }
.category-empty { padding: 8px 4px; color: var(--text-muted); font-size: 12px; }
.mini-actions { display: flex; gap: 4px; margin-top: 5px; }
.mini-actions button, .pool-list button { padding: 3px 7px; border: 1px solid var(--border); border-radius: 4px; background: var(--bg-panel); color: var(--text); font-size: 11px; }
.registry-config-summary { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.registry-config-heading { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.registry-config-heading h2 { margin: 0; font-size: 14px; }
.registry-online, .registry-offline { display: inline-flex; align-items: center; min-height: 20px; padding: 1px 8px; border-radius: 10px; font-size: 11px; }
.registry-online { background: #e7f6ee; color: #087443; }
.registry-offline { background: var(--bg-placeholder); color: var(--text-muted); }
.registry-config-note { margin: 6px 0 0; color: var(--text-muted); font-size: 11px; }
.registry-config-fields { margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--border); }
.registry-config-fields .form-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); margin-top: 0; }
.registry-config-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin-top: 8px; }
.registry-config-detail { min-width: 0; color: var(--text-muted); font-size: 11px; overflow-wrap: anywhere; }
.form-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-top: 10px; }
.form-grid input, .form-grid select, .path-field input, .account-select { width: 100%; height: 32px; box-sizing: border-box; padding: 0 8px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); color: var(--text); }
.form-grid.textareas { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.form-grid textarea { min-height: 92px; padding: 8px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); color: var(--text); font: 12px/1.45 Consolas, monospace; }
.platform-filter-section { margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--border); }
.platform-filter-section h3 { margin: 0 0 8px; font-size: 13px; }
.platform-filter-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
.platform-filter-field { display: flex; flex-direction: column; gap: 5px; min-width: 0; color: var(--text-muted); font-size: 12px; }
.platform-filter-field > select { width: 100%; height: 32px; box-sizing: border-box; padding: 0 8px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); color: var(--text); }
.platform-filter-multi, .platform-filter-chips { display: flex; flex-wrap: wrap; gap: 5px 10px; }
.platform-filter-multi .check-row { margin: 0; font-size: 12px; }
.filter-chip { display: inline-flex; align-items: center; gap: 5px; padding: 5px 9px; border: 1px solid var(--border); border-radius: 16px; color: var(--text); cursor: pointer; }
.filter-chip:has(input:checked) { border-color: var(--brand); background: var(--brand-soft); }
.candidate-row { display: flex; align-items: flex-start; gap: 8px; padding: 7px 2px; border-top: 1px solid var(--border); content-visibility: auto; contain-intrinsic-size: auto 120px; }
.candidate-row > input { margin-top: 3px; }
.candidate-main { flex: 1; min-width: 0; }
.candidate-detail-action { flex: 0 0 auto; align-self: center; }
.candidate-main { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.candidate-main small { color: var(--text-muted); font-size: 11px; }
.candidate-analysis { color: var(--text-muted); font-size: 11px; }
.candidate-analysis summary { cursor: pointer; }
.candidate-analysis small { display: block; margin-top: 4px; line-height: 1.5; }
.check-row { display: flex; align-items: center; gap: 7px; margin-top: 10px; font-size: 13px; }
.pool-list { margin: 0; padding-left: 22px; }
.pool-list li { display: flex; justify-content: space-between; max-width: 420px; padding: 5px 0; }
.pool-list li span:last-child { display: flex; gap: 4px; }
.ban-words { width: 100%; min-height: 120px; margin-top: 8px; padding: 8px; box-sizing: border-box; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); color: var(--text); font: 12px/1.5 Consolas, monospace; }
.banned-words-trigger { display: flex; justify-content: flex-start; }
.banned-words-mask { position: fixed; inset: 0; z-index: 1300; display: grid; place-items: center; padding: 24px; background: rgb(15 23 42 / 46%); }
.banned-words-dialog { display: flex; flex-direction: column; width: min(680px, 94vw); max-height: 88vh; overflow: auto; padding: 18px; border: 1px solid var(--border); border-radius: 10px; background: var(--bg-panel); box-shadow: 0 18px 56px rgb(15 23 42 / 24%); }
.banned-words-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.banned-words-head h2 { margin: 0; font-size: 18px; }
.banned-words-dialog .ban-words { height: 48vh; min-height: 220px; max-height: 58vh; margin-top: 10px; resize: vertical; }
.banned-words-suggestions { margin-top: 12px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-placeholder); }
.banned-words-suggestion-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.banned-words-suggestions p { margin: 7px 0 0; }
.banned-words-foot { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 12px; }
.login-preflight-mask { position: fixed; inset: 0; z-index: 1400; display: grid; place-items: center; padding: 22px; background: rgb(15 23 42 / 48%); }
.login-preflight-dialog { display: flex; flex-direction: column; width: min(760px, 96vw); max-height: 88vh; overflow: hidden; padding: 18px; border: 1px solid var(--border); border-radius: 10px; background: var(--bg-panel); box-shadow: 0 18px 56px rgb(15 23 42 / 28%); }
.login-preflight-head, .login-preflight-foot { display: flex; align-items: flex-start; justify-content: space-between; gap: 14px; }
.login-preflight-head h2 { margin: 0; font-size: 18px; }
.login-preflight-head p, .login-preflight-warning, .login-preflight-progress, .login-preflight-success { margin: 6px 0 0; color: var(--text-muted); font-size: 12px; line-height: 1.5; }
.login-preflight-warning { padding: 9px 11px; border-radius: 6px; background: #fff7ed; color: #9a3412; }
.login-preflight-progress { padding: 9px 11px; border-radius: 6px; background: var(--brand-soft); }
.login-preflight-success { padding: 9px 11px; border-radius: 6px; background: #f0fdf4; color: #166534; }
.login-preflight-list { min-height: 0; overflow: auto; margin-top: 10px; }
.login-preflight-account { margin-top: 8px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 7px; }
.login-preflight-platform { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 8px; }
.login-preflight-actions { display: flex; flex: 0 0 auto; align-items: center; justify-content: flex-end; gap: 6px; }
.login-preflight-platform > span { display: grid; grid-template-columns: auto auto; align-items: center; justify-content: start; gap: 3px 8px; min-width: 0; }
.login-preflight-platform small { grid-column: 1 / -1; color: var(--text-muted); font-size: 11px; line-height: 1.4; }
.login-state { padding: 2px 7px; border-radius: 999px; font-size: 11px; font-style: normal; }
.login-state.logged_in { background: #dcfce7; color: #166534; }
.login-state.login_required, .login-state.verification_required { background: #fee2e2; color: #991b1b; }
.collector-login-lost { color: #9ca3af !important; opacity: 0.72; filter: grayscale(1); }
.settings-collector-list label.collector-login-lost small { display: inline; margin-left: 6px; color: #9ca3af; }
.login-state.unknown, .login-state.checking { background: #f1f5f9; color: #475569; }
.login-preflight-foot { align-items: center; justify-content: flex-end; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); }
.path-field { margin-top: 12px; }
.path-field div { display: flex; gap: 6px; }
.path-field input { flex: 1; min-width: 0; }
.warning { color: #a56a00; }
.source-badges { color: var(--brand); }
.category-recommendations { display: flex; flex-direction: column; gap: 5px; margin: 8px 0 12px; padding: 10px 12px; border-radius: var(--radius); background: var(--surface-muted); }
.category-recommendation-more { display: flex; flex-direction: column; gap: 5px; }
.category-recommendation { font-size: 12px; color: var(--text-muted); }
.save-row { display: flex; gap: 8px; padding-bottom: 10px; }
.btn { min-height: 30px; padding: 0 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); color: var(--text); }
.btn.primary { border-color: var(--brand); background: var(--brand); color: #fff; }
.btn:disabled { opacity: .5; }
.notice, .error { padding: 8px 10px; border-radius: var(--radius); font-size: 12px; }
.notice { background: var(--brand-soft); color: var(--text); }
.error { background: #fdecea; color: #b73b2f; }
.recovery-card { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; margin: 8px 0; padding: 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); }
.saved-local-pools { margin: 10px 0; }
.saved-local-pools > .hint { margin: 7px 0; }
.saved-local-pool { margin-top: 9px; padding: 10px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); }
.saved-local-pool-heading { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }
.saved-local-pool-heading > div { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.saved-local-pool-heading span, .saved-local-pool-heading small { color: var(--text-muted); }
.saved-local-pool-heading small { overflow-wrap: anywhere; }
.saved-local-pool-meter, .saved-local-pool-source-meter { height: 8px; overflow: hidden; border-radius: 99px; background: var(--border); }
.saved-local-pool-meter { margin: 10px 0; }
.saved-local-pool-meter > span, .saved-local-pool-source-meter > span { display: block; height: 100%; border-radius: inherit; background: var(--brand); }
.saved-local-pool-sources { display: flex; flex-wrap: wrap; gap: 8px; }
.saved-local-pool-sources > div { min-width: 130px; flex: 1 1 130px; font-size: 12px; color: var(--text-muted); }
.saved-local-pool-source-meter { height: 5px; margin-top: 4px; }
.saved-pool-duplicates { margin-top: 9px; color: var(--text-muted); font-size: 12px; }
.saved-pool-duplicates summary { cursor: pointer; }
.saved-pool-duplicates ul { margin: 6px 0 0; padding-left: 20px; }
.saved-local-pool > .btn { margin-top: 8px; }
.active-pool-search { display: flex; flex-direction: column; gap: 6px; max-width: 380px; margin-top: 12px; color: var(--text-muted); font-size: 12px; }
.active-pool-search input { min-height: 32px; padding: 5px 9px; border: 1px solid var(--border); border-radius: var(--radius-control); background: var(--bg-panel); color: var(--text); }
.saved-pool-search { display: flex; gap: 8px; }
.saved-pool-search input { flex: 1; min-width: 0; min-height: 32px; padding: 5px 9px; border: 1px solid var(--border); border-radius: var(--radius-control); background: var(--bg-app); color: var(--text); }
.active-pool-search input:focus-visible, .saved-pool-search input:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
.saved-pool-items { list-style: none; margin: 10px 0 0; padding: 0; max-height: 320px; overflow: auto; }
.saved-pool-items li + li { border-top: 1px solid var(--border); }
.active-pool-items { overflow-anchor: none; }
.active-pool-items > .active-pool-spacer { border: 0; }
.active-pool-items > .active-pool-row {
  box-sizing: border-box;
  height: var(--active-pool-row-height);
  border: 0;
  border-bottom: 1px solid var(--border);
}
.candidate-detail-mask { position: fixed; inset: 0; z-index: 1400; display: grid; place-items: center; padding: 16px; background: rgb(29 29 31 / 40%); }
.candidate-detail-dialog { display: flex; flex-direction: column; width: min(860px, 100%); max-height: min(90vh, 900px); overflow: hidden; border: 1px solid var(--border); border-radius: 20px; background: var(--bg-panel); color: var(--text); box-shadow: var(--shadow-float); }
.candidate-detail-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 14px; padding: 17px 19px 12px; border-bottom: 1px solid var(--border); }
.candidate-detail-head h2 { margin: 0; font-size: 19px; }
.candidate-detail-head p { margin: 6px 0 0; color: var(--text-muted); font-size: 12px; line-height: 1.5; }
.candidate-detail-body { display: grid; gap: 12px; overflow: auto; padding: 16px 19px 20px; }
.candidate-detail-group { padding: 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-app); }
.candidate-detail-group h3 { margin: 0 0 10px; font-size: 14px; }
.candidate-detail-fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 18px; margin: 0; }
.candidate-detail-fields > div { min-width: 0; }
.candidate-detail-fields dt { margin-bottom: 3px; color: var(--text-muted); font-size: 11px; }
.candidate-detail-fields dd { margin: 0; font-size: 12px; line-height: 1.5; overflow-wrap: anywhere; }
.recovery-card p { margin: 5px 0 0; color: var(--muted); font-size: 12px; }
.recovery-account-list { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 10px; }
.recovery-account-option, .recovery-account-completed { display: inline-flex; align-items: center; gap: 6px; min-height: 30px; padding: 4px 8px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--bg-panel); color: var(--text); font-size: 12px; }
.recovery-account-option input { margin: 0; }
.recovery-account-option small { color: var(--text-muted); }
.recovery-account-completed { color: var(--text-muted); }
.recovery-account-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; margin-top: 9px; }
.failure-log-card { margin-bottom: 10px; }
.failure-log-card > summary { cursor: pointer; font-size: 12px; font-weight: 600; }
.failure-log-card .section-title { margin-top: 10px; }
.run-log-summary { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; margin: 4px 0 8px; color: var(--text-muted); font-size: 12px; }
.run-log-summary strong { color: var(--text); }
.log-count-success { color: #087443; }
.log-count-warning { color: #9a6700; }
.log-count-error { color: #a33125; }
.run-log-history-note { margin: 0 0 8px; }
.failure-log-entry { padding: 10px 0; border-top: 1px solid var(--border); }
.failure-log-meta { display: flex; justify-content: space-between; gap: 12px; color: var(--text-muted); font-size: 11px; }
.failure-log-meta strong { min-width: 0; overflow-wrap: anywhere; color: var(--text); font-size: 12px; }
.run-log-action { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; margin-top: 6px; color: var(--text-muted); font-size: 11px; }
.run-log-action strong { color: var(--text); font-size: 12px; }
.run-log-level { display: inline-flex; align-items: center; min-height: 20px; padding: 1px 7px; border-radius: 10px; font-size: 10px; }
.run-log-level.is-success { background: #e7f6ee; color: #087443; }
.run-log-level.is-info { background: var(--brand-soft); color: var(--brand); }
.run-log-level.is-warning { background: #fff4dc; color: #9a6700; }
.run-log-level.is-error { background: #fdecea; color: #a33125; }
.run-log-message { margin: 5px 0; font-size: 12px; line-height: 1.5; overflow-wrap: anywhere; }
.run-log-message.is-success { color: #087443; }
.run-log-message.is-info { color: var(--text); }
.run-log-message.is-warning { color: #8a5b00; }
.run-log-message.is-error { color: #a33125; }
.run-log-product-id { display: block; margin: 3px 0 5px; color: var(--text-muted); font-size: 11px; }
.failure-log-entry details { color: var(--text-muted); font-size: 11px; }
.failure-log-entry summary { cursor: pointer; }
.failure-log-entry pre { max-height: 240px; margin: 6px 0 0; padding: 8px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; border-radius: var(--radius); background: var(--bg-app); font: 11px/1.45 Consolas, monospace; }
@media (max-width: 1150px) {
  .browser-panel { width: 38%; min-width: 0; }
  .form-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 900px) {
  .body-layout { display: flex; flex-direction: column; gap: 10px; }
  .settings-scroll { order: 1; min-height: 0; }
  .browser-panel { order: 2; flex: 0 1 180px; width: 100%; max-height: 240px; overflow: auto; }
  .settings-jumps { position: static; }
}
@media (max-width: 650px) {
  .candidate-row { flex-wrap: wrap; }
  .candidate-detail-action { margin-left: 22px; }
  .candidate-detail-fields { grid-template-columns: minmax(0, 1fr); }
  .candidate-detail-head, .candidate-detail-body { padding-left: 14px; padding-right: 14px; }
}
@media (max-height: 700px) {
  .browser-panel { max-height: 150px; }
  .card { margin-bottom: 8px; padding: 11px; }
  .account-settings-mask { padding: 8px; }
  .account-settings-dialog { height: calc(100vh - 16px); max-height: calc(100vh - 16px); }
}
/* 设置弹窗与候选池保持清晰层级，避免高密度配置变得拥挤。 */
.selection-page { gap: 12px; }
.page-head { padding: 7px 2px 10px; }
.page-head h1 { font-size: 24px; letter-spacing: -.03em; }
.selection-settings-dialog-backdrop { background: rgb(29 29 31 / 40%); backdrop-filter: none; }
.selection-settings-advanced--dialog { border-radius: 20px; box-shadow: var(--shadow-float); }
.selection-settings-advanced--dialog > summary { font-size: 19px; letter-spacing: -.02em; }
.selection-settings-dialog-close { border-radius: var(--radius-control); }
.settings-jumps { gap: 7px; padding: 9px 2px; background: var(--bg-panel); }
.card { margin-bottom: 12px; padding: 16px; }
.card h2 { font-size: 16px; letter-spacing: -.01em; }
.form-grid { gap: 10px; }
.form-grid input, .form-grid select, .path-field input, .account-select { min-height: 32px; border-radius: var(--radius-control); background: var(--bg-panel); }
.form-grid textarea { border-radius: var(--radius-control); background: var(--bg-panel); }
.btn { min-height: 32px; border-radius: var(--radius-control); }
.selection-pause-action, .selection-end-action { min-height: 36px; }
.btn.primary { border-color: var(--brand); background: var(--brand); color: #fff; }
.filter-chip { border-radius: 999px; }
.banned-words-dialog, .login-preflight-dialog { border-radius: 20px; box-shadow: var(--shadow-float); }
.account-settings-dialog { border-radius: 20px; box-shadow: var(--shadow-float); }
.account-settings-mask, .banned-words-mask, .login-preflight-mask { background: rgb(29 29 31 / 40%); }
.selection-progress-card { padding: 14px 16px; }
.selection-progress-steps { gap: 8px; }
.selection-progress-steps li { border-radius: var(--radius-control); }
</style>
