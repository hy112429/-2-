<script setup lang="ts">
import { ref, watch } from 'vue'

type NavSection = { value: string; label: string }
type NavItem = { value: string; label: string; icon: string; sections: NavSection[] }

const props = defineProps<{ active: string; activeSection: string }>()

const emit = defineEmits<{
  (e: 'update:active', value: string): void
  (e: 'select-section', nav: string, section: string): void
}>()

const MAIN_ITEMS: NavItem[] = [
  { value: '投放看板', label: '工作概览', icon: '▦', sections: [
    { value: 'dashboard-today', label: '今日概览' },
    { value: 'dashboard-actions', label: '常用操作' },
    { value: 'dashboard-attention', label: '待处理事项' }
  ] },
  { value: '选品设置', label: '开始选品', icon: '◇', sections: [
    { value: 'selection-progress', label: '批次进度' },
    { value: 'selection-daily', label: '每日定时选品' },
    { value: 'selection-accounts', label: '账号状态' },
    { value: 'selection-settings', label: '选品设置' },
    { value: 'selection-pools', label: '候选池' }
  ] },
  { value: '发布队列', label: '发布进度', icon: '▷', sections: [
    { value: 'publish-overview', label: '账号发布概况' },
    { value: 'publish-scheduler', label: '调度设置' },
    { value: 'publish-create', label: '新建视频计划' },
    { value: 'publish-records', label: '发布记录' }
  ] },
  { value: '素材下载进度', label: '素材下载进度', icon: '↓', sections: [] },
  { value: '千川计划', label: '千川投放', icon: '▣', sections: [
    { value: 'qc-scope', label: '本轮执行范围' },
    { value: 'qc-publish-settings', label: '发布设置' },
    { value: 'qc-new-plan', label: '新建计划' },
    { value: 'qc-plan-list', label: '计划列表' },
    { value: 'qc-upload-records', label: '上传记录' },
    { value: 'qc-manual-assets', label: '手动添加素材' }
  ] }
]
const MORE_ITEMS: NavItem[] = [
  { value: '商品列表', label: '商品列表', icon: '▤', sections: [
    { value: 'product-filters', label: '筛选与搜索' },
    { value: 'product-list', label: '商品记录' }
  ] },
  { value: '选品日志', label: '选品记录', icon: '≡', sections: [
    { value: 'selection-log-filter', label: '查询条件' },
    { value: 'selection-log-batches', label: '历史批次' },
    { value: 'selection-log-detail', label: '批次详情' }
  ] },
  { value: '千川日志', label: '千川发布日志', icon: '◷', sections: [
    { value: 'qc-log-filter', label: '查询条件' },
    { value: 'qc-log-list', label: '历史计划' },
    { value: 'qc-log-detail', label: '计划详情' }
  ] },
  { value: '素材与工具', label: '素材库', icon: '▧', sections: [
    { value: 'asset-filters', label: '素材筛选' },
    { value: 'asset-list', label: '素材列表' }
  ] },
  { value: '账号管理', label: '账号管理', icon: '♙', sections: [
    { value: 'account-list', label: '账号列表' },
    { value: 'account-groups', label: '账号分组' },
    { value: 'account-qc', label: '千川账户' }
  ] },
  { value: '连接与工具', label: '连接与工具', icon: '⌘', sections: [
    { value: 'connection-browser', label: '浏览器登录' }
  ] }
]
const moreExpanded = ref(false)
const expandedPage = ref('')

watch(() => props.active, (active) => {
  expandedPage.value = active
  if (MORE_ITEMS.some((item) => item.value === active)) moreExpanded.value = true
}, { immediate: true })

function selectPage(value: string): void {
  expandedPage.value = value
  emit('update:active', value)
}

function togglePage(value: string): void {
  expandedPage.value = expandedPage.value === value ? '' : value
}

function selectSection(nav: string, section: string): void {
  expandedPage.value = nav
  emit('select-section', nav, section)
}
</script>

<template>
  <aside class="nav">
    <div class="nav-group">
      <div class="group-title">常用功能</div>
      <div class="group-items">
        <div v-for="item in MAIN_ITEMS" :key="item.value" class="nav-entry">
          <div class="nav-parent-row">
            <button type="button" class="nav-item" :class="{ active: item.value === props.active }"
              :aria-current="item.value === props.active ? 'page' : undefined" @click="selectPage(item.value)">
              <span class="nav-icon" aria-hidden="true">{{ item.icon }}</span>
              <span class="label">{{ item.label }}</span>
            </button>
            <button v-if="item.sections.length" type="button" class="nav-disclosure" :aria-label="`${expandedPage === item.value ? '收起' : '展开'}${item.label}分区`"
              :aria-expanded="expandedPage === item.value" @click="togglePage(item.value)">⌄</button>
          </div>
          <div v-if="item.sections.length && expandedPage === item.value" class="nav-sections">
            <button v-for="section in item.sections" :key="section.value" type="button" class="nav-section"
              :class="{ active: props.active === item.value && props.activeSection === section.value }"
              :aria-current="props.active === item.value && props.activeSection === section.value ? 'location' : undefined"
              @click="selectSection(item.value, section.value)">{{ section.label }}</button>
          </div>
        </div>
      </div>
    </div>
    <div class="nav-group more-group">
      <button type="button" class="group-title" :aria-expanded="moreExpanded" @click="moreExpanded = !moreExpanded">
        <span>更多功能</span><span class="group-chevron" :class="{ collapsed: !moreExpanded }">⌄</span>
      </button>
      <div v-if="moreExpanded" class="group-items">
        <div v-for="item in MORE_ITEMS" :key="item.value" class="nav-entry">
          <div class="nav-parent-row">
            <button type="button" class="nav-item" :class="{ active: item.value === props.active }"
              :aria-current="item.value === props.active ? 'page' : undefined" @click="selectPage(item.value)">
              <span class="nav-icon" aria-hidden="true">{{ item.icon }}</span>
              <span class="label">{{ item.label }}</span>
            </button>
            <button type="button" class="nav-disclosure" :aria-label="`${expandedPage === item.value ? '收起' : '展开'}${item.label}分区`"
              :aria-expanded="expandedPage === item.value" @click="togglePage(item.value)">⌄</button>
          </div>
          <div v-if="expandedPage === item.value" class="nav-sections">
            <button v-for="section in item.sections" :key="section.value" type="button" class="nav-section"
              :class="{ active: props.active === item.value && props.activeSection === section.value }"
              :aria-current="props.active === item.value && props.activeSection === section.value ? 'location' : undefined"
              @click="selectSection(item.value, section.value)">{{ section.label }}</button>
          </div>
        </div>
      </div>
    </div>
  </aside>
</template>

<style scoped>
.nav {
  background: var(--bg-nav);
  border-right: 1px solid var(--border);
  padding: 16px 0 18px;
  overflow-y: auto;
  /* 侧栏滚动条保持轻量。 */
  scrollbar-width: thin;
}

.nav-group + .nav-group { margin-top: 22px; }

.group-title {
  width: 100%;
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 8px 15px 6px 17px;
  color: var(--text-muted);
  text-align: left;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: .02em;
}

.group-title:hover { color: var(--text); }
.more-group > .group-title { border: 0; background: none; cursor: pointer; font-family: inherit; }
.group-chevron { color: var(--text-muted); font-size: 14px; transition: transform .15s; }
.group-chevron.collapsed { transform: rotate(-90deg); }
.group-items { display: flex; flex-direction: column; gap: 3px; }
.nav-entry { display: flex; flex-direction: column; }
.nav-parent-row { display: flex; align-items: center; margin: 0 8px; }
.nav-parent-row .nav-item { width: auto; flex: 1; margin: 0; }
.nav-disclosure { width: 25px; height: 30px; border: 0; border-radius: 6px; background: transparent; color: var(--text-muted); cursor: pointer; transition: transform .15s, color .15s; }
.nav-disclosure:hover { color: var(--brand); background: var(--bg-nav-hover); }
.nav-disclosure[aria-expanded="true"] { transform: rotate(180deg); color: var(--brand); }
.nav-sections { display: flex; flex-direction: column; gap: 2px; margin: 2px 8px 5px 39px; padding: 3px 0 3px 9px; border-left: 1px solid var(--border); }
.nav-section { min-height: 27px; padding: 4px 8px; border: 0; border-radius: 6px; background: transparent; color: var(--text-muted); text-align: left; font: inherit; font-size: 11px; cursor: pointer; }
.nav-section:hover { color: var(--text); background: var(--bg-nav-hover); }
.nav-section.active { color: var(--brand); background: var(--brand-soft); font-weight: 600; }

.nav-item {
  width: calc(100% - 16px);
  margin: 0 8px;
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 36px;
  padding: 7px 10px;
  border-radius: var(--radius-control);
  color: #424245;
  text-align: left;
  transition: background 0.15s, color 0.15s;
}

.nav-item:hover {
  background: var(--bg-nav-hover);
  color: var(--text);
}

.nav-item.active {
  background: #e7f2ff;
  color: #005bbd;
  font-weight: 600;
}

.nav-icon {
  width: 22px;
  height: 22px;
  display: inline-flex;
  justify-content: center;
  align-items: center;
  border-radius: 6px;
  background: #ededf0;
  color: #6e6e73;
  font-size: 13px;
  line-height: 1;
  flex-shrink: 0;
}

.nav-item.active .nav-icon {
  background: #d4e8ff;
  color: #005bbd;
}

.label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (max-width: 980px) {
  .nav { padding-top: 9px; }
  .nav-group + .nav-group { margin-top: 12px; }
  .group-title { padding-left: 12px; font-size: 10px; }
  .nav-item { gap: 7px; min-height: 34px; padding: 6px 8px; }
}
</style>
