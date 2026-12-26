<template>
  <div class="tab-content">
    <section class="content-grid content-grid-primary">
      <section class="panel memories-panel">
        <div class="panel-head">
          <div class="head-main">
            <h2>记忆梦境</h2>
            <p class="section-kicker">Memory Dreams</p>
          </div>
          <div class="panel-head-actions">
            <button
              class="button ghost small"
              :disabled="loading"
              @click="handleRefresh"
            >
              {{ loading ? '刷新中…' : '刷新' }}
            </button>
            <button
              class="button primary small"
              :disabled="dreamRunning"
              title="手动整理昨天的运行报告与记忆（每晚也会自动执行）"
              @click="handleTriggerDream"
            >
              {{ dreamRunning ? '整理中…' : '立即整理记忆' }}
            </button>
          </div>
        </div>

        <div v-if="errorMessage" class="error-banner">{{ errorMessage }}</div>
        <div v-if="noticeMessage" class="notice">{{ noticeMessage }}</div>

        <!-- 概览卡片 -->
        <div class="memories-overview-grid">
          <div class="metric-card">
            <span class="meta-label">记忆条目</span>
            <strong class="memories-metric-value">{{ memoriesTotal }}</strong>
            <span class="memories-metric-hint">本次筛选含观察和隔离条目</span>
          </div>
          <div class="metric-card">
            <span class="meta-label">最近梦境</span>
            <strong class="memories-metric-value">{{ latestDreamLabel }}</strong>
            <span class="memories-metric-hint">{{ latestDreamHint }}</span>
          </div>
          <div class="metric-card">
            <span class="meta-label">记忆活动</span>
            <strong class="memories-metric-value">{{ activitiesTotal }}</strong>
            <span class="memories-metric-hint">读取 / 写入 / 修改 / 删除审计</span>
          </div>
        </div>

        <!-- 分区切换 -->
        <nav class="memories-tabs">
          <button
            v-for="tab in memoryTabs"
            :key="tab.id"
            class="memories-tab-button"
            :class="{ active: activeTab === tab.id }"
            type="button"
            @click="switchTab(tab.id)"
          >
            {{ tab.name }}
          </button>
        </nav>

        <!-- 记忆仓库 -->
        <div v-if="activeTab === 'items'" class="memories-section">
          <div class="memories-toolbar">
            <select v-model="category" class="memory-filter" aria-label="记忆分类" @change="scheduleSearchReload">
              <option value="">全部记忆</option>
              <option value="strategy">策略经验</option>
              <option value="execution">执行记录</option>
            </select>
            <input
              v-model="searchQuery"
              class="memories-search-input"
              type="search"
              placeholder="搜索记忆内容或原因…"
              @input="scheduleSearchReload"
            />
            <button class="button primary small" type="button" @click="openCreateEditor">
              新建记忆
            </button>
          </div>

          <p class="memories-item-reason">新增和修改的记忆按上海日期观察至次日。执行记录只用于核查。梦境提案需人工编辑确认后再观察。阅读次数不计入验证。</p>
          <div v-if="memories.length === 0 && !loading" class="memories-empty">
            {{ searchQuery ? '没有匹配的记忆。' : '还没有记忆。运行任务时模型会自动沉淀经验，也可以手动新建。' }}
          </div>

          <ul v-else class="memories-list">
            <li v-for="memory in memories" :key="memory.id" class="memories-item">
              <div class="memories-item-main">
                <div class="memories-item-meta">
                  <span class="status-chip tone-soft">#{{ memory.id }} · {{ memory.category === 'execution' ? '执行记录' : '策略经验' }}</span>
                  <span v-if="memory.proposal_date" class="status-chip tone-info">梦境提案 {{ memory.proposal_date }}</span>
                  <span v-if="memory.category !== 'execution'" class="status-chip" :class="memory.blocks?.length ? 'tone-soft' : 'tone-success'">
                    {{ memory.excerpt ? '仅保留边界' : memory.blocks?.length ? '已隔离' : '可供研究' }}
                  </span>
                </div>
                <p v-if="memory.blocks?.length" class="memories-item-reason">{{ memory.blocks.join(' · ') }}</p>
                <p v-if="memory.references?.length" class="memories-item-reason">关联记忆 #{{ memory.references.join('、#') }}</p>
                <p v-if="memory.excerpt" class="memories-item-reason">研究可见片段 · {{ memory.excerpt }}</p>
                <p class="memories-item-content">{{ memory.content }}</p>
                <p v-if="memory.reason" class="memories-item-reason">{{ memory.reason }}</p>
                <p v-if="memory.review_evidence" class="memories-item-reason">复核依据：{{ memory.review_evidence }}</p>
                <div class="memories-item-meta">
                  <span class="status-chip tone-soft">v{{ memory.version }}</span>
                  <span v-if="memory.category !== 'execution'" class="memories-item-time" :title="reviewDates(memory)">
                    人工验证 · 支持 {{ memory.support_days?.length ?? 0 }} 日 / 反例 {{ memory.counter_days?.length ?? 0 }} 日
                  </span>
                  <span class="status-chip tone-soft">{{ memory.trust_level ?? 'L3' }} {{ memory.trust_level === 'L2' ? '人工复核' : memory.trust_level === 'L4' ? '失效' : '未验证' }}</span>
                  <span class="memories-item-time">更新于 {{ formatMemoryTime(memory.updated_at) }}</span>
                </div>
              </div>
              <div class="memories-item-actions">
                <button v-if="memory.category === 'strategy' && !memory.blocks?.length" class="button ghost small" type="button" @click="openEvidence(memory)">
                  登记验证
                </button>
                <button class="button ghost small" type="button" @click="openEditEditor(memory)">
                  编辑
                </button>
                <button
                  class="button ghost small memories-danger-button"
                  type="button"
                  @click="handleRemoveMemory(memory)"
                >
                  删除
                </button>
              </div>
              <form v-if="evidence && evidence.id === memory.id" class="memory-evidence" @submit.prevent="saveEvidence">
                <p>核验 v{{ evidence.version }} · 仅接受已收盘交易日的已完成交易任务，研究快照须包含本版本。同日反例优先。</p>
                <p>{{ reviewDates(memory) }}</p>
                <input v-model="evidence.run" aria-label="运行编号" class="memory-filter" placeholder="运行编号" inputmode="numeric" required />
                <select v-model="evidence.verdict" class="memory-filter" aria-label="核验结论">
                  <option value="support">支持</option>
                  <option value="counter">反例</option>
                </select>
                <textarea v-model="evidence.note" class="memory-filter" aria-label="独立核验依据" maxlength="500" placeholder="实际观察、证据及适用边界" required />
                <button type="submit" class="button primary small" :disabled="saving">保存核验</button>
                <button type="button" class="button ghost small" :disabled="saving" @click="evidence = null">取消</button>
              </form>
            </li>
          </ul>

          <div v-if="hasMoreMemories" class="memories-more">
            <button class="button ghost small" :disabled="loading" @click="loadMoreMemories">
              加载更多
            </button>
          </div>
        </div>

        <!-- 梦境记录 -->
        <div v-if="activeTab === 'dreams'" class="memories-section">
          <div class="memories-toolbar memories-backfill-bar">
            <label class="memories-backfill-field">
              <span class="meta-label">补整理指定日期</span>
              <input
                v-model="backfillDate"
                class="memories-date-input"
                type="date"
                :max="backfillMaxDate"
              />
            </label>
            <button
              class="button primary small"
              type="button"
              :disabled="dreamRunning || !backfillDate"
              title="重新整理指定历史日期的运行报告与记忆（已完成/失败的任务会重置重跑）"
              @click="handleBackfillDream"
            >
              {{ dreamRunning ? '整理中…' : '补整理' }}
            </button>
            <p class="memories-backfill-hint">
              用于补齐历史日期的整理（如修复部署前的空转记录）；当天日期不可选，以免占用当晚自动整理。
            </p>
          </div>

          <div v-if="dreams.length === 0 && !loading" class="memories-empty">
            还没有梦境记录。每晚到达整理时间会自动执行，也可以点击"立即整理记忆"。
          </div>

          <ul v-else class="memories-list">
            <li v-for="dream in dreams" :key="dream.id" class="memories-item memories-dream-item">
              <button
                class="memories-dream-head"
                type="button"
                @click="toggleDreamDetail(dream.id)"
              >
                <span class="status-chip" :class="dreamTone(dream.status)">
                  {{ dreamStatusText(dream.status) }}
                </span>
                <span class="memories-dream-date">整理 {{ dream.target_date }}</span>
                <span class="memories-dream-summary">
                  {{ dreamSummary(dream) }}
                </span>
                <span class="memories-dream-chevron" aria-hidden="true">
                  {{ expandedDreamId === dream.id ? '▲' : '▼' }}
                </span>
              </button>
              <div v-if="expandedDreamId === dream.id" class="memories-dream-detail">
                <div v-if="dream.failure_reason" class="error-banner">
                  {{ dream.failure_reason }}
                </div>
                <pre v-if="dream.result" class="memories-dream-result">{{ dream.result }}</pre>
                <div class="memories-item-meta">
                  <span>创建 {{ formatMemoryTime(dream.created_at) }}</span>
                  <span v-if="dream.started_at">开始 {{ formatMemoryTime(dream.started_at) }}</span>
                  <span v-if="dream.finished_at">结束 {{ formatMemoryTime(dream.finished_at) }}</span>
                </div>
                <div class="memories-item-actions">
                  <button
                    class="button ghost small"
                    type="button"
                    :disabled="dreamRunning || dream.status === 'running'"
                    :title="`重新整理 ${dream.target_date} 的运行报告与记忆`"
                    @click="handleRerunDream(dream)"
                  >
                    重新整理
                  </button>
                  <button
                    class="button ghost small memories-danger-button"
                    type="button"
                    :disabled="dream.status === 'running'"
                    @click="handleRemoveDream(dream)"
                  >
                    删除记录
                  </button>
                </div>
              </div>
            </li>
          </ul>

          <div v-if="hasMoreDreams" class="memories-more">
            <button class="button ghost small" :disabled="loading" @click="loadMoreDreams">
              加载更多
            </button>
          </div>
        </div>

        <!-- 记忆活动 -->
        <div v-if="activeTab === 'activities'" class="memories-section">
          <div v-if="activities.length === 0 && !loading" class="memories-empty">
            还没有记忆活动记录。
          </div>

          <ul v-else class="memories-activity-list">
            <li v-for="activity in activities" :key="activity.id" class="memories-activity-row">
              <span class="status-chip" :class="activityTone(activity.action)">
                {{ activityText(activity.action) }}
              </span>
              <span class="memories-activity-detail">
                <template v-if="activity.action === 'read'">
                  检索
                  <template v-if="activity.keywords && activity.keywords.length">
                    「{{ activity.keywords.join('、') }}」
                  </template>
                  <template v-else>记忆</template>
                  命中 {{ activity.result_count ?? 0 }} 条
                </template>
                <template v-else>
                  <template v-if="['support', 'counter'].includes(activity.action) && activity.keywords">
                    v{{ activity.keywords[0] }} · {{ activity.keywords[1] }} · 运行 #{{ activity.keywords[2] }} · {{ activity.keywords[3] }} ·
                  </template>
                  记忆 #{{ activity.memory_id ?? '--' }}
                </template>
              </span>
              <span class="memories-item-time">{{ formatMemoryTime(activity.created_at) }}</span>
            </li>
          </ul>

          <div v-if="hasMoreActivities" class="memories-more">
            <button class="button ghost small" :disabled="loading" @click="loadMoreActivities">
              加载更多
            </button>
          </div>
        </div>
      </section>
    </section>

    <!-- 新建/编辑对话框 -->
    <div v-if="editorOpen" class="memories-editor-backdrop" @click.self="closeEditor">
      <div class="panel memories-editor">
        <div class="panel-head">
          <div class="head-main">
            <h2>{{ editingMemory ? '编辑记忆' : '新建记忆' }}</h2>
            <p class="section-kicker">
              {{ editingMemory ? `当前版本 v${editingMemory.version}` : 'Memory' }}
            </p>
          </div>
          <button class="button ghost small" type="button" @click="closeEditor">关闭</button>
        </div>

        <div v-if="errorMessage" class="error-banner">{{ errorMessage }}</div>

        <label class="memories-field">
          <span class="meta-label">记忆内容</span>
          <textarea
            v-model="draft.content"
            class="memories-textarea"
            rows="4"
            maxlength="2000"
            placeholder="简洁的投资经验教训，例如：放量滞涨时应减仓而非追高"
          ></textarea>
        </label>
        <label class="memories-field">
          <span class="meta-label">形成原因 / 适用场景（可选）</span>
          <textarea
            v-model="draft.reason"
            class="memories-textarea"
            rows="2"
            maxlength="1000"
            placeholder="例如：2026-10 白酒板块多次验证的量价背离信号"
          ></textarea>
        </label>

        <label class="memories-field">
          <span class="meta-label">记忆等级（不可覆盖系统风控或用户策略）</span>
          <select v-model="draft.trust_level" class="memories-textarea">
            <option value="L3">L3 未验证观察，仅供研究</option>
            <option value="L2">L2 人工复核经验，仅供辅助</option>
            <option value="L4">L4 已失效，不参与检索</option>
          </select>
          <small>修改已复核内容后，若未更新复核依据，将重新标记为 L3。</small>
        </label>
        <label v-if="draft.trust_level !== 'L3'" class="memories-field">
          <span class="meta-label">独立证据 / 失效反例（必填）</span>
          <textarea v-model="draft.review_evidence" class="memories-textarea" rows="2" maxlength="1000" />
        </label>
        <div class="memories-editor-actions">
          <button class="button ghost" type="button" @click="closeEditor">取消</button>
          <button
            class="button primary"
            type="button"
            :disabled="saving || !draft.content.trim()"
            @click="handleSaveDraft"
          >
            {{ saving ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted } from 'vue'

import { useMemories } from '@/composables/useMemories'
import type { MemoryTab } from '@/composables/useMemories'
import type { MemoryDream, MemoryItem } from '@/types.ts'
import { formatTime } from '@/utils/formatters.ts'

const {
  activeTab,
  loading,
  errorMessage,
  noticeMessage,
  memories,
  memoriesTotal,
  searchQuery,
  category,
  evidence,
  openEvidence,
  saveEvidence,
  hasMoreMemories,
  editingMemory,
  draft,
  editorOpen,
  saving,
  dreams,
  hasMoreDreams,
  expandedDreamId,
  dreamRunning,
  backfillDate,
  backfillMaxDate,
  activities,
  activitiesTotal,
  hasMoreActivities,
  loadMoreMemories,
  scheduleSearchReload,
  openCreateEditor,
  openEditEditor,
  closeEditor,
  saveDraft,
  removeMemory,
  loadMoreDreams,
  triggerDream,
  backfillDream,
  removeDream,
  toggleDreamDetail,
  loadMoreActivities,
  loadAll,
  switchTab,
  refreshCurrentTab,
} = useMemories()

const memoryTabs: Array<{ id: MemoryTab, name: string }> = [
  { id: 'items', name: '记忆仓库' },
  { id: 'dreams', name: '梦境记录' },
  { id: 'activities', name: '记忆活动' },
]

const latestDream = computed<MemoryDream | null>(() => dreams.value[0] ?? null)

const latestDreamLabel = computed(() => {
  if (latestDream.value === null) return '—'
  return latestDream.value.target_date
})

const latestDreamHint = computed(() => {
  if (latestDream.value === null) return '每晚自动整理昨日经验'
  return `${dreamStatusText(latestDream.value.status)} · ${formatTime(latestDream.value.updated_at)}`
})

function dreamStatusText(status: MemoryDream['status']): string {
  if (status === 'completed') return '已完成'
  if (status === 'running') return '进行中'
  if (status === 'failed') return '失败'
  return '排队中'
}

function dreamTone(status: MemoryDream['status']): string {
  if (status === 'completed') return 'tone-success'
  if (status === 'running') return 'tone-info'
  if (status === 'failed') return 'tone-danger'
  return 'tone-soft'
}

function dreamSummary(dream: MemoryDream): string {
  if (dream.status === 'failed') return dream.failure_reason ?? '整理失败'
  const text = (dream.result ?? '').replace(/\s+/g, ' ').trim()
  if (!text) return dream.status === 'running' ? '正在整理…' : '暂无结果'
  return text.length > 80 ? `${text.slice(0, 80)}…` : text
}

function reviewDates(memory: MemoryItem): string {
  return `支持日 ${memory.support_days?.join('、') || '暂无'} · 反例日 ${memory.counter_days?.join('、') || '暂无'}`
}

function activityText(action: string): string {
  const mapping: Record<string, string> = {
    read: '读取',
    support: '验证支持',
    counter: '登记反例',
    dream_proposal: '梦境提案',
    create: '新建',
    update: '更新',
    delete: '删除',
  }
  return mapping[action] ?? action
}

function activityTone(action: string): string {
  if (action === 'create') return 'tone-success'
  if (action === 'update') return 'tone-info'
  if (action === 'delete') return 'tone-danger'
  return 'tone-soft'
}

function formatMemoryTime(value: string): string {
  return formatTime(value)
}

async function handleRefresh(): Promise<void> {
  await refreshCurrentTab()
}

async function handleTriggerDream(): Promise<void> {
  await triggerDream()
}

async function handleBackfillDream(): Promise<void> {
  await backfillDream()
}

async function handleRerunDream(dream: MemoryDream): Promise<void> {
  const confirmed = window.confirm(
    `确定重新整理 ${dream.target_date} 吗？该日期已有的整理结果会被本次覆盖。`,
  )
  if (!confirmed) return
  await triggerDream(dream.target_date)
}

async function handleSaveDraft(): Promise<void> {
  await saveDraft()
}

async function handleRemoveMemory(memory: MemoryItem): Promise<void> {
  const confirmed = window.confirm('确定删除这条记忆吗？')
  if (!confirmed) return
  await removeMemory(memory)
}

async function handleRemoveDream(dream: MemoryDream): Promise<void> {
  const confirmed = window.confirm(`确定删除 ${dream.target_date} 的梦境记录吗？`)
  if (!confirmed) return
  await removeDream(dream)
}

onMounted(() => {
  void loadAll()
})
</script>

<style scoped>
.memory-filter {
  max-width: 100%;
  min-width: 0;
  color: var(--text);
  background: var(--panel, #131f34);
  padding: 10px 12px;
  border: 1px solid rgba(145, 170, 214, 0.28);
  border-radius: 10px;
}
@media (min-width: 721px) {
  .memories-item:has(.memory-evidence) { flex-wrap: wrap; }
}
.memory-evidence {
  grid-column: 1 / -1;
  flex: 1 1 100%;
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  align-items: center;
  font-size: 13px;
}
.memory-evidence p { flex: 1 1 100%; margin: 0; color: var(--muted); }
.memory-evidence textarea { flex: 1 1 250px; font: inherit; }
</style>
