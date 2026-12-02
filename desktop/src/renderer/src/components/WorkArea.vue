<script setup lang="ts">
import { nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import BrowserPane from './BrowserPane.vue'
import LinkToolView from './LinkToolView.vue'
import ProductQueryView from './ProductQueryView.vue'
import AssetLibraryView from './AssetLibraryView.vue'
import AccountManagementView from './AccountManagementView.vue'
import SelectionSettingsView from './SelectionSettingsView.vue'
import SelectionLogsView from './SelectionLogsView.vue'
import PublishQueueView from './PublishQueueView.vue'
import DashboardView from './DashboardView.vue'
import QianchuanWorkflowView from './QianchuanWorkflowView.vue'
import QianchuanPublishLogsView from './QianchuanPublishLogsView.vue'
import ProductListView from './ProductListView.vue'

const props = defineProps<{
  top: string
  nav: string
  section: string
  sectionRequestId: number
}>()

const emit = defineEmits<{ (event: 'navigate', value: string): void }>()
// 候选池退避计时器属于选品设置组件；启动后保持挂载，才能在其他页面自动续采。
const selectionSettingsOpened = ref(true)
const focusedSection = ref(false)
const scheduledStart = ref<SelectionScheduleDue | null>(null)
const receivedScheduleDates = new Set<string>()
const pendingProductDraft = ref<{ accountId: number; productId: string; title: string; sourceUrl: string } | null>(null)
const accountManagementInitialTab = ref<'账号列表' | '账号分组' | '千川账户'>('账号列表')
let stopSelectionScheduleDue: (() => void) | undefined

function receiveScheduledStart(due: SelectionScheduleDue): void {
  if (receivedScheduleDates.has(due.date)) return
  receivedScheduleDates.add(due.date)
  scheduledStart.value = due
  selectionSettingsOpened.value = true
  // 登录失效时选品页需要显示现有预检对话框，避免无人看见后台暂停。
  emit('navigate', '选品设置')
}

async function acknowledgeScheduledStart(date: string, outcome: string): Promise<void> {
  const result = await window.api.selectionSchedule.acknowledge(date, outcome)
  if (scheduledStart.value?.date === date) scheduledStart.value = null
  // 非终态确认不会清除主进程的待处理计划；允许下一次广播重新交给页面处理。
  receivedScheduleDates.delete(date)
  if (!result.cleared) return
}

function createPublishTaskFromProduct(product: { accountId: number; productId: string; title: string; sourceUrl: string }): void {
  pendingProductDraft.value = product
  emit('navigate', '发布队列')
}

function clearPendingProductDraft(): void {
  pendingProductDraft.value = null
}

function openQianchuanAccounts(): void {
  accountManagementInitialTab.value = '千川账户'
  emit('navigate', '账号管理')
}

function toggleFocusedSection(): void {
  focusedSection.value = !focusedSection.value
}

async function focusWorkspaceSection(): Promise<void> {
  const section = props.section
  if (props.top !== '百应工作台' || !section) return

  await nextTick()
  // 有些目标在现有标签或折叠面板里，逐步切到对应标签并展开后再定位。
  for (let stage = 0; stage <= 2; stage += 1) {
    const controls = document.querySelectorAll<HTMLElement>(
      `[data-workspace-section-trigger~="${section}"][data-workspace-section-stage="${stage}"]`
    )
    controls.forEach((control) => {
      if (control instanceof HTMLDetailsElement) {
        control.open = true
        return
      }
      const alreadyActive = control.classList.contains('active') ||
        control.getAttribute('aria-pressed') === 'true' ||
        control.getAttribute('aria-current') !== null
      if (!alreadyActive) control.click()
    })
    if (controls.length) await nextTick()
  }

  await nextTick()
  const target = document.querySelector<HTMLElement>(`[data-workspace-section="${section}"]`)
  if (target instanceof HTMLDetailsElement) target.open = true
  target?.scrollIntoView({ behavior: 'smooth', block: 'start', inline: 'nearest' })
}

watch(() => props.nav, (nav) => {
  if (nav === '选品设置') selectionSettingsOpened.value = true
}, { immediate: true })

watch(() => props.sectionRequestId, () => {
  void focusWorkspaceSection()
}, { flush: 'post' })

onMounted(async () => {
  stopSelectionScheduleDue = window.api.selectionSchedule.onDue(receiveScheduledStart)
  try {
    const schedule = await window.api.selectionSchedule.get()
    if (schedule.enabled || schedule.pendingDue) selectionSettingsOpened.value = true
    if (schedule.pendingDue) receiveScheduledStart(schedule.pendingDue)
  } catch {
    // 定时选品设置暂不可读时不影响普通选品页面。
  }
})

onUnmounted(() => stopSelectionScheduleDue?.())

// 顶部菜单切走「百应工作台」时，摘除客户端内置会话视图；系统浏览器窗口不受影响。
// 内置视图仍供后台探针和自动化流程使用，不承担登录页面展示。
watch(
  () => props.top,
  (top) => {
    if (top !== '百应工作台') {
      void window.api.browser.close()
    }
  }
)
</script>

<template>
  <div class="work-shell">
    <div v-if="focusedSection" class="work-focus-backdrop" @click="focusedSection = false"></div>
    <main class="work" :class="{ 'work--focused': focusedSection }">
      <div class="crumb">
        <span>{{ props.top === '商品查询' || props.top === '链接解析下载'
          ? props.top
          : `${props.top} / ${props.nav}` }}</span>
        <button class="focus-button" type="button" :aria-label="focusedSection ? '还原当前板块' : '在客户端内聚焦当前板块'" title="在当前客户端窗口内放大当前板块" @click="toggleFocusedSection">
          {{ focusedSection ? '还原板块' : '聚焦板块' }}
        </button>
      </div>

    <!-- 顶部菜单优先决定主界面，避免停留在发布队列时点「商品查询」仍看到旧页面。 -->
    <template v-if="props.top === '商品查询'">
      <div class="query-body">
        <ProductQueryView />
      </div>
    </template>

    <template v-else-if="props.top === '链接解析下载'">
      <div class="query-body link-tool-body">
        <div class="panel link-tool-panel">
          <LinkToolView />
        </div>
      </div>
    </template>

    <template v-else-if="props.nav === '商品列表'">
      <div class="query-body">
        <ProductListView
          @navigate="emit('navigate', $event)"
          @create-publish-task="createPublishTaskFromProduct"
        />
      </div>
    </template>

    <template v-else-if="props.nav === '发布队列'">
      <div class="query-body">
        <PublishQueueView :product-draft="pendingProductDraft" @product-draft-consumed="clearPendingProductDraft" />
      </div>
    </template>

    <!-- 默认入口是实际运营看板。 -->
    <template v-else-if="props.nav === '投放看板'">
      <div class="query-body dashboard-body">
        <DashboardView @navigate="emit('navigate', $event)" />
      </div>
    </template>

    <template v-else-if="props.nav === '素材与工具' || props.nav === '素材下载进度'">
      <div class="query-body">
        <AssetLibraryView :show-downloads="props.nav === '素材下载进度'" />
      </div>
    </template>

    <!-- 「账号管理」导航（Step 11）：多账号矩阵 + 分组 + 千川账户 + 账号级登录态 -->
    <template v-else-if="props.nav === '账号管理'">
      <div class="query-body">
        <AccountManagementView :initial-tab="accountManagementInitialTab" />
      </div>
    </template>

    <template v-else-if="props.nav === '千川计划' || props.nav === '千川管理'">
      <div class="query-body">
        <QianchuanWorkflowView @navigate="emit('navigate', $event)" @open-qianchuan-accounts="openQianchuanAccounts" />
      </div>
    </template>


    <template v-else-if="props.nav === '选品日志'">
      <div class="query-body">
        <SelectionLogsView />
      </div>
    </template>

    <template v-else-if="props.nav === '千川日志'">
      <div class="query-body">
        <QianchuanPublishLogsView />
      </div>
    </template>

    <!-- 账号连接工具 -->
    <template v-else-if="props.nav !== '选品设置'">
      <div class="content">
        <!-- 登录面板：系统浏览器打开入口 + 客户端缓存态检查 -->
        <div class="panel browser">
          <BrowserPane />
        </div>
      </div>
    </template>

    <!-- 首次打开选品后保持组件挂载，切换导航时冷却恢复协调器仍可接收主进程到期事件。 -->
    <div v-if="selectionSettingsOpened" v-show="props.nav === '选品设置' && props.top !== '商品查询'" class="query-body">
      <SelectionSettingsView
        :active="props.nav === '选品设置' && props.top !== '商品查询'"
        :scheduled-start="scheduledStart"
        @navigate="emit('navigate', $event)"
        @scheduled-start-handled="acknowledgeScheduledStart"
      />
    </div>
    </main>
  </div>
</template>

<style scoped>
.work-shell {
  position: relative;
  display: flex;
  flex: 1;
  min-width: 0;
  min-height: 0;
}

.work {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  width: 100%;
  min-width: 0;
  min-height: 0;
  background: var(--bg-app);
  padding: 16px 19px 19px;
  /* 这里**不能**是 auto：一旦这个容器能滚动，用户滚动时
     覆盖层（浏览器视图）不会跟着动，位置就会错位。
     所以让内容自适应、不产生滚动。 */
  overflow: hidden;
}

.work-focus-backdrop {
  position: fixed;
  inset: 0;
  z-index: 80;
  background: rgba(29, 29, 31, .42);
}

.work--focused {
  position: fixed;
  inset: clamp(18px, 5vh, 48px) clamp(18px, 6vw, 96px);
  z-index: 90;
  padding: 16px 19px 19px;
  border: 1px solid var(--border);
  border-radius: 20px;
  background: var(--bg-app);
  box-shadow: var(--shadow-float);
}

.crumb {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 7px;
  margin-bottom: 12px;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 600;
}
.crumb > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.crumb::before { content: ''; width: 5px; height: 5px; border-radius: 50%; background: var(--brand); }
.focus-button { flex: 0 0 auto; min-height: 30px; margin-left: auto; padding: 0 11px; border: 1px solid var(--border); border-radius: 999px; background: var(--bg-panel); color: var(--text-muted); font-size: 11px; }
.focus-button:hover { border-color: var(--brand); color: var(--brand); background: var(--brand-soft); }

.content {
  display: flex;
  gap: 10px;
  flex: 1;
  min-width: 0;
  min-height: 0;
}

.panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
  box-shadow: var(--shadow-card);
}

.panel.browser {
  flex: 1.6;
}

.link-tool-panel {
  flex: 1;
}

.link-tool-body :deep(.link-tool) {
  flex: 1;
}

/* 商品查询视图占满工作区（自身内部滚动） */
.query-body {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
}

.dashboard-body {
  overflow: hidden;
}

@media (max-width: 1120px) {
  .work { padding: 10px 12px 12px; }
  .content { flex-direction: column; overflow: auto; }
  .panel.browser { flex: 0 0 auto; min-height: 280px; }
}

@media (max-height: 700px) {
  .work { padding-top: 8px; padding-bottom: 8px; }
  .crumb { margin-bottom: 6px; }
  .panel.browser { min-height: 220px; }
}
</style>
