<template>
<div class="tab-content">
  <div class="run-toolbar">
    <h1>AI 分析</h1>
    <button class="button primary" :disabled="manualRunning" :title="manualRunButtonTitle" @click="handleManualRun">
      <Play :size="15" />{{ manualRunning && activeManualAction === 'analysis' ? '执行中…' : '执行分析' }}
    </button>
    <button class="control" :disabled="manualRunning" :title="manualTradeButtonTitle" @click="handleManualTrade">
      <ArrowRightLeft :size="15" />{{ manualRunning && activeManualAction === 'trade' ? '执行中…' : '执行交易' }}
    </button>
    <button v-if="liveActive && liveRunId !== null" class="control stop" :disabled="abortRequesting"
      title="中止当前运行" @click="handleAbortRun"><Square :size="14" />{{ abortRequesting ? '正在中止…' : '停止运行' }}</button>
  </div>
  <div v-if="analysisError" class="error-banner">{{ analysisError }}</div>
  <section class="run-workspace">
    <aside class="panel run-grid-panel">
      <div class="panel-head"><h2>运行记录</h2><History :size="17" /></div>
      <div class="runs-container">
        <div class="run-group" v-if="todayRuns.length || livePlaceholderVisible">
          <div class="group-label">今日 <span>{{ todayRuns.length + Number(livePlaceholderVisible) }}</span></div>
          <RunListItem v-if="livePlaceholderVisible" :active="liveFocused" live :label="liveRunTypeLabel"
            :start="liveStartedAtIso" :duration="liveElapsed" status="running" @click="focusLiveCard" />
          <RunListItem v-for="run in todayRuns" :key="run.id" :active="isTodayRunActive(run.id)"
            :live="isTodayRunLive(run.id)" :label="run.analysisType" :start="run.startTime"
            :duration="isTodayRunLive(run.id) ? liveElapsed : run.duration"
            :status="isTodayRunLive(run.id) ? 'running' : run.status" @click="handleTodayRunSelect(run.id)" />
        </div>
        <div v-else class="run-grid-empty">今日暂无运行记录</div>
        <div class="run-group">
          <div class="group-label">
            历史记录
            <button type="button" class="control date-input-trigger" @click="openHistoryDatePicker">
              <CalendarDays :size="14" />{{ historyDateDisplay }}
            </button>
            <input ref="historyDateInput" type="date" v-model="selectedDate" @change="loadHistoryRuns"
              class="date-input-native" tabindex="-1" aria-hidden="true" />
          </div>
          <RunListItem v-for="run in historyRuns" :key="run.id" :active="!liveFocused && selectedRun?.id === run.id"
            :label="run.analysisType" :start="run.startTime" :duration="run.duration" :status="run.status"
            @click="handleSelectRun(run.id, historyRuns)" />
          <div v-if="selectedDate && !historyRuns.length" class="run-grid-empty">该日暂无运行记录</div>
        </div>
      </div>
    </aside>
    <section class="panel analysis-panel">
      <div class="panel-head">
        <div class="head-main">
          <h2>{{ liveVisible ? liveRunTypeLabel : selectedRun?.analysisType || '分析详情' }}</h2>
          <span class="run-number" v-if="selectedRun && !liveVisible">#{{ selectedRun.id }}</span>
          <span v-if="liveVisible" role="status" class="phase">{{ runStream.state.stageMessage || '正在运行' }}</span>
          <button v-else-if="displayBackendExecutionReport" type="button" class="report-flag"
            :class="'tone-' + displayBackendExecutionReport.overallTone" @click="showPane('execution')">
            {{ displayBackendExecutionReport.overallStatusText }}<ChevronRight :size="14" />
          </button>
          <span v-else-if="selectedRun" class="run-number">{{ statusText(selectedRun.status) }}</span>
        </div>
        <button v-if="selectedRun && !liveVisible" class="icon-button delete-run" title="删除当前任务" aria-label="删除当前任务"
          @click="handleDeleteRun(selectedRun.id)"><Trash2 :size="16" /></button>
      </div>
      <!-- 三列详情网格 -->
      <div class="detail-grid" v-if="detailGridVisible">
        <!-- 第一列：运行状态 -->
        <div class="detail-column status-column">
          <h4 class="column-title">运行状态<span class="status-copy">{{ liveVisible ? statusText(runStream.state.status) : statusText(selectedRun?.status ?? '') }}</span></h4>
          <div class="detail-column-body">
            <div class="stat-compact">
              <div class="stat-main">
                <span class="time-value">{{ formatTime(displayStatusStartTime) }}</span>
                <span class="duration-value">{{ displayStatusDuration }}</span>
                <span class="status-dot" :class="displayStatusDotClass"></span>
              </div>
              <div v-if="displayTokenBarVisible" class="token-row">
                <span class="token-item">
                  <i>输入</i>
                  <b>{{ displayInputTokens }}</b>
                </span>
                <span class="token-item">
                  <i>输出</i>
                  <b>{{ displayOutputTokens }}</b>
                </span>
                <span class="token-item total">
                  <i>总量</i>
                  <b>{{ displayTotalTokens }}</b>
                </span>
              </div>
            </div>
          </div>
        </div>

        <!-- 第二列：接口调用 -->
        <div class="detail-column api-column">
          <h4 class="column-title">接口调用 ({{ displayApiDetails.length }})</h4>
          <div class="detail-column-body">
            <div
              v-if="displayApiDetails.length"
              ref="apiListRef"
              class="compact-list analysis-compact-list stream-list-shell"
              @scroll="handleApiListScroll"
            >
              <TransitionGroup name="stream-reveal" tag="div" class="stream-list-group">
                <button
                  v-for="(api, idx) in displayApiDetails"
                  :key="getApiItemKey(api, idx)"
                  type="button"
                  class="compact-item api-item compact-item-button"
                  :class="{ active: !liveVisible && activePreviewIndex === api.preview_index && api.preview_index !== null }"
                  @click="focusPreview(api.preview_index)"
                >
                  <div class="compact-main api-main">
                    <span class="item-name" :title="api.name">{{ api.name }}</span>
                    <span class="item-summary" :title="api.summary">{{ api.summary }}</span>
                  </div>
                  <span class="compact-item-status-dot" :class="getApiItemStatusClass(api)" aria-hidden="true"></span>
                </button>
              </TransitionGroup>
            </div>
            <div v-else-if="liveVisible || selectedRun?.detailLoaded" class="detail-empty-state">
              {{ displayApiEmptyText }}
            </div>
          </div>
        </div>

        <!-- 第三列：交易执行 -->
        <div class="detail-column trade-column">
          <h4 class="column-title">交易执行 ({{ displayTradeDetails.length }})</h4>
          <div class="detail-column-body">
            <div
              v-if="displayTradeDetails.length"
              ref="tradeListRef"
              class="compact-list analysis-compact-list stream-list-shell"
              @scroll="handleTradeListScroll"
            >
              <TransitionGroup name="stream-reveal" tag="div" class="stream-list-group">
                <button
                  v-for="(trade, idx) in displayTradeDetails"
                  :key="getTradeItemKey(trade, idx)"
                  type="button"
                  class="compact-item trade-item compact-item-button"
                  :class="{ active: !liveVisible && activePreviewIndex === trade.preview_index && trade.preview_index !== null }"
                  @click="focusPreview(trade.preview_index)"
                >
                  <div class="compact-main trade-main">
                    <span class="trade-text-action" :class="trade.action">{{ trade.action_text }}</span>
                    <span class="trade-text-summary" :title="trade.summary">{{ trade.summary }}</span>
                    <span v-if="trade.source_labels?.length" class="trade-source-chip-row">
                      <span
                        v-for="label in trade.source_labels"
                        :key="`${trade.symbol}-${trade.action}-${label}`"
                        class="trade-source-chip"
                      >
                        {{ label }}
                      </span>
                    </span>
                  </div>
                  <span class="compact-item-status-dot" :class="getTradeItemStatusClass(trade)" aria-hidden="true"></span>
                </button>
              </TransitionGroup>
            </div>
            <div v-else-if="liveVisible || selectedRun?.detailLoaded" class="detail-empty-state">
              {{ displayTradeEmptyText }}
            </div>
          </div>
        </div>
      </div>

      <div v-if="selectedRunLoading && !liveVisible" class="detail-empty-state">
        正在加载本次运行详情...
      </div>

      <div v-if="!liveVisible && selectedRun?.detailLoaded" class="run-panes" role="group" aria-label="任务详情">
        <button :aria-pressed="pane === 'analysis'" @click="showPane('analysis')">
          {{ activePreview ? '调用原文 · 返回结论' : '分析结论' }}
        </button>
        <button v-if="displayExecutionVisible" :aria-pressed="pane === 'execution'" @click="showPane('execution')">执行记录</button>
        <button v-if="displaySourceDiagnosticsVisible" :aria-pressed="pane === 'news'" @click="showPane('news')">
          资讯诊断 <span>{{ displaySourceDiagnostics.length }}</span>
        </button>
        <button v-if="displaySelfSelectChangesVisible" :aria-pressed="pane === 'watchlist'" @click="showPane('watchlist')">
          自选变更 <span>{{ displaySelfSelectAdditions.length + displaySelfSelectRemovals.length }}</span>
        </button>
      </div>

      <div v-if="!liveVisible && selectedRun?.interrupted" class="blocked-note" role="status">
        <CircleAlert :size="16" /> 服务重启中断了本轮任务，请核实执行记录。
      </div>
      <div v-if="!liveVisible && pane === 'analysis' && !activePreview && displayBackendExecutionReport?.blockedActions.length"
        class="blocked-note" role="status">
        <CircleAlert :size="16" />
        <span>{{ displayBackendExecutionReport.blockedActions[0]?.reason || '必需数据不完整，已拦截写操作。' }}</span>
        <button @click="showPane('execution')">核对执行记录</button>
      </div>
      <div v-if="displaySourceDiagnosticsVisible && pane === 'news'" class="jin10-diagnostic-section">
        <div
          v-for="source in displaySourceDiagnostics"
          :key="source.key"
          class="source-diagnostic-card"
        >
          <div class="source-diagnostic-title">{{ source.label }} 诊断</div>
          <div v-if="source.baseUrl" class="source-diagnostic-row">
            <span class="source-diagnostic-label">当前使用的 {{ source.label }} 地址</span>
            <span class="source-diagnostic-value" :title="source.baseUrl">{{ source.baseUrl }}</span>
          </div>
          <div v-if="source.sourceSummary" class="source-diagnostic-row">
            <span class="source-diagnostic-label">本轮 {{ source.label }} 新闻来源</span>
            <span class="source-diagnostic-value" :title="source.sourceSummary">{{ source.sourceSummary }}</span>
          </div>
          <div v-if="source.metrics.length" class="source-diagnostic-metrics">
            <div
              v-for="metric in source.metrics"
              :key="`${source.key}-${metric.label}-${metric.value}`"
              class="source-diagnostic-metric"
              :class="metric.tone === 'warning' ? 'warning' : ''"
            >
              <span class="source-diagnostic-metric-label">{{ metric.label }}</span>
              <span class="source-diagnostic-metric-value">{{ metric.value }}</span>
            </div>
          </div>
          <div v-if="source.failureReason" class="source-diagnostic-block source-diagnostic-failure">
            <div class="source-diagnostic-label block">诊断失败原因</div>
            <div class="source-diagnostic-text">{{ source.failureReason }}</div>
          </div>
          <div v-if="source.diagnosisText" class="source-diagnostic-block">
            <div class="source-diagnostic-label block">本轮 {{ source.label }} 新闻诊断</div>
            <div class="source-diagnostic-text">{{ source.diagnosisText }}</div>
          </div>
        </div>
      </div>

      <div v-if="displaySelfSelectChangesVisible && pane === 'watchlist'" class="self-select-section">
        <div class="self-select-card">
          <div class="self-select-title">本轮自选股变更</div>
          <div
            v-if="displaySelfSelectAdditions.length || displaySelfSelectRemovals.length"
            class="self-select-groups"
          >
            <div v-if="displaySelfSelectAdditions.length" class="self-select-group">
              <div class="self-select-group-title">新增自选 ({{ displaySelfSelectAdditions.length }})</div>
              <div class="self-select-chip-list">
                <span
                  v-for="(item, idx) in displaySelfSelectAdditions"
                  :key="`add-${idx}-${item.rawQuery}`"
                  class="self-select-chip add"
                  :title="item.rawQuery"
                >
                  {{ item.target }}
                </span>
              </div>
            </div>
            <div v-if="displaySelfSelectRemovals.length" class="self-select-group">
              <div class="self-select-group-title">移除自选 ({{ displaySelfSelectRemovals.length }})</div>
              <div class="self-select-chip-list">
                <span
                  v-for="(item, idx) in displaySelfSelectRemovals"
                  :key="`remove-${idx}-${item.rawQuery}`"
                  class="self-select-chip remove"
                  :title="item.rawQuery"
                >
                  {{ item.target }}
                </span>
              </div>
            </div>
          </div>
          <div v-else class="detail-empty-state self-select-empty">
            本轮没有发生自选股新增或移除操作。
          </div>
        </div>
      </div>

      <div v-if="displayExecutionVisible && pane === 'execution'" class="execution-section">
        <div class="execution-grid">
          <section v-if="displayExecutionSummary" class="execution-card execution-summary-card">
            <div class="execution-card-head">
              <div class="execution-card-title">执行概览</div>
              <span
                class="execution-overview-badge"
                :class="displayExecutionSummary.fullyExecuted ? 'success' : 'warning'"
              >
                {{ displayExecutionSummary.fullyExecuted ? '已完全落地' : '存在未完成动作' }}
              </span>
            </div>
            <div class="execution-stat-grid">
              <div class="execution-stat-item">
                <span class="execution-stat-label">计划动作</span>
                <strong class="execution-stat-value">{{ displayExecutionSummary.totalPlanned }}</strong>
              </div>
              <div class="execution-stat-item">
                <span class="execution-stat-label">实际执行</span>
                <strong class="execution-stat-value">{{ displayExecutionSummary.totalExecuted }}</strong>
              </div>
              <div class="execution-stat-item">
                <span class="execution-stat-label">未完成</span>
                <strong class="execution-stat-value">{{ displayExecutionSummary.unresolvedCount }}</strong>
              </div>
            </div>
            <div v-if="displayExecutionStatusCounts.length" class="execution-status-chips">
              <span
                v-for="item in displayExecutionStatusCounts"
                :key="`${item.key}-${item.value}`"
                class="execution-status-chip"
                :class="`tone-${item.tone}`"
              >
                {{ item.label }} {{ item.value }}
              </span>
            </div>
            <div v-if="displayExecutionSummary.errorMessage" class="execution-summary-error">
              {{ displayExecutionSummary.errorMessage }}
            </div>
          </section>

          <section v-if="displayBackendExecutionReport" class="execution-card execution-report-card">
            <div class="execution-card-head">
              <div class="execution-card-title">执行结果（后端权威记录）</div>
              <span
                class="execution-overview-badge"
                :class="reportOverallBadgeClass"
              >
                {{ displayBackendExecutionReport.overallStatusText }}
              </span>
            </div>
            <p class="execution-report-hint">
              <template v-if="displayBackendExecutionReport.watchResults.length">自选增删以回读结果为准，不涉及交易委托。</template>
              <template v-else>操作状态以后端记录为准。已提交的委托仍需核对成交情况。</template>
            </p>

            <div v-if="displayBackendExecutionReport.trades.length" class="execution-report-group">
              <span class="execution-report-group-label">交易执行</span>
              <div class="execution-report-rows">
                <div
                  v-for="(item, index) in displayBackendExecutionReport.trades"
                  :key="`trade-${index}`"
                  class="execution-report-row"
                >
                  <span class="execution-report-main">{{ item.action }} {{ item.symbol }} {{ item.quantity }}股</span>
                  <span class="execution-report-status" :class="`tone-${item.tone}`">{{ item.statusText }}</span>
                </div>
              </div>
            </div>

            <div v-if="displayBackendExecutionReport.cancels.length" class="execution-report-group">
              <span class="execution-report-group-label">撤单请求</span>
              <div class="execution-report-rows">
                <div
                  v-for="(item, index) in displayBackendExecutionReport.cancels"
                  :key="`cancel-${index}`"
                  class="execution-report-row"
                >
                  <span class="execution-report-main">撤单 {{ item.orderId }}{{ item.stockCode ? `（${item.stockCode}）` : '' }}</span>
                  <span class="execution-report-status" :class="`tone-${item.tone}`">{{ item.statusText }}</span>
                </div>
              </div>
            </div>

            <div v-if="displayBackendExecutionReport.watchResults.length" class="execution-report-group">
              <span class="execution-report-group-label">自选逐项结果</span>
              <div class="execution-report-rows">
                <div v-for="(item, index) in displayBackendExecutionReport.watchResults" :key="index" class="execution-report-row">
                  <span class="execution-report-main">
                    {{ item.query }}
                    <small v-if="item.audit" style="display:block;overflow-wrap:anywhere">{{ item.audit }}</small>
                    <small v-if="item.reason" class="execution-report-reason">{{ item.reason }}</small>
                  </span>
                  <span class="execution-report-status" :class="'tone-' + item.tone">{{ item.statusText }}</span>
                </div>
              </div>
            </div>
            <div v-else-if="displayBackendExecutionReport.selfSelects.length" class="execution-report-group">
              <span class="execution-report-group-label">自选股变更</span>
              <div class="execution-report-rows">
                <div
                  v-for="(item, index) in displayBackendExecutionReport.selfSelects"
                  :key="`self-select-${index}`"
                  class="execution-report-row"
                >
                  <span class="execution-report-main">{{ item.query }}</span>
                  <span class="execution-report-status" :class="`tone-${item.tone}`">{{ item.statusText }}</span>
                </div>
              </div>
            </div>

            <div v-if="displayBackendExecutionReport.notCalledClaims.length" class="execution-report-group">
              <span class="execution-report-group-label">声明未获执行确认</span>
              <div class="execution-report-rows">
                <div
                  v-for="(item, index) in displayBackendExecutionReport.notCalledClaims"
                  :key="`claim-${index}`"
                  class="execution-report-row"
                >
                  <span class="execution-report-main">{{ item.action }} {{ item.target }}</span>
                  <span class="execution-report-status tone-error">声明未执行</span>
                </div>
              </div>
            </div>

            <div v-if="!displayBackendExecutionReport.watchResults.length && displayBackendExecutionReport.blockedActions.length" class="execution-report-group">
              <span class="execution-report-group-label">数据门禁拦截</span>
              <div class="execution-report-rows">
                <div
                  v-for="(item, index) in displayBackendExecutionReport.blockedActions"
                  :key="`blocked-${index}`"
                  class="execution-report-row"
                >
                  <span class="execution-report-main">
                    {{ item.toolName }}（{{ item.actionType }}） {{ item.target || '' }}
                    <small v-if="item.reason" class="execution-report-reason">{{ item.reason }}</small>
                  </span>
                  <span class="execution-report-status tone-error">{{ item.writeAttempts === 0 ? '已拦截 · 未发送（0次）' : '已拦截' }}</span>
                </div>
              </div>
            </div>

            <div v-if="!displayBackendExecutionReport.watchResults.length && displayBackendExecutionReport.unresolvedActions.length" class="execution-report-group">
              <span class="execution-report-group-label">未落地计划动作</span>
              <div class="execution-report-rows">
                <div
                  v-for="(item, index) in displayBackendExecutionReport.unresolvedActions"
                  :key="`unresolved-${index}`"
                  class="execution-report-row"
                >
                  <span class="execution-report-main">
                    {{ item.action }} {{ item.symbol }}<template v-if="item.quantity"> {{ item.quantity }}股</template>
                    <small v-if="item.reason" class="execution-report-reason">{{ item.reason }}</small>
                  </span>
                  <span class="execution-report-status tone-warning">未确认</span>
                </div>
              </div>
            </div>
            <div v-else-if="!displayBackendExecutionReport.watchResults.length && displayBackendExecutionReport.unresolvedCount > 0" class="execution-report-note tone-warning">
              未落地计划动作 {{ displayBackendExecutionReport.unresolvedCount }} 条，相关操作不得表述为已执行。
            </div>
            <div v-if="displayBackendExecutionReport.analysis" class="execution-report-note"
              :class="displayBackendExecutionReport.analysis.status==='blocked'?'tone-error':displayBackendExecutionReport.analysis.status==='completed'?'':'tone-warning'">
              <strong>{{ sessionLabel(displayBackendExecutionReport.analysis.phase) }} · {{ analysisLabel(displayBackendExecutionReport.analysis.status) }}</strong>
              <ul><li v-for="note in displayBackendExecutionReport.analysis.notes" :key="note">{{note}}</li></ul>
            </div>
            <div v-if="!displayBackendExecutionReport.watchResults.length && displayBackendExecutionReport.blockReasons?.length" class="execution-report-note tone-error">
              <strong>阻断原因</strong>
              <ul><li v-for="issue in displayBackendExecutionReport.blockReasons" :key="issue">{{ issue }}</li></ul>
            </div>
            <div v-if="!displayBackendExecutionReport.watchResults.length && !displayBackendExecutionReport.dataValidationPassed && !displayBackendExecutionReport.analysis?.noAction" class="execution-report-note tone-error">
              {{ validationMessage(displayBackendExecutionReport.missingRequiredTools, displayBackendExecutionReport.marketReason) }}
            </div>
          </section>

          <section class="execution-card execution-actions-card">
            <div class="execution-card-head">
              <div class="execution-card-title">动作时间线</div>
              <span class="execution-card-subtitle">共 {{ displayRunActions.length }} 条</span>
            </div>
            <div v-if="displayRunActions.length" class="execution-action-list">
              <article
                v-for="action in displayRunActions"
                :key="action.id"
                class="execution-action-item"
                :class="`tone-${action.tone}`"
              >
                <div class="execution-action-head">
                  <div class="execution-action-main">
                    <span class="execution-action-seq">#{{ action.sequenceNo }}</span>
                    <div class="execution-action-texts">
                      <div class="execution-action-title">{{ action.title }}</div>
                      <div class="execution-action-meta">
                        <span>{{ action.toolLabel }}</span>
                        <span v-if="action.resultSummary">{{ action.resultSummary }}</span>
                      </div>
                    </div>
                  </div>
                  <div class="execution-action-status-group">
                    <span class="execution-action-status" :class="`tone-${action.tone}`">
                      {{ action.statusText }}
                    </span>
                    <button
                      v-if="action.status === 'failed_terminal' || action.status === 'failed_retryable'"
                      class="button ghost small execution-retry-button"
                      type="button"
                      :disabled="retryingActionIds.has(action.id)"
                      title="重新执行该工具调用（会重新经过全部安全检查）"
                      @click="handleRetryAction(action)"
                    >
                      {{ retryingActionIds.has(action.id) ? '重试中…' : '重试' }}
                    </button>
                  </div>
                </div>

                <div v-if="action.plannedText || action.executedText || action.argumentsText" class="execution-action-payloads">
                  <div v-if="action.plannedText" class="execution-payload-block">
                    <div class="execution-payload-label">计划动作</div>
                    <pre class="execution-payload-text">{{ action.plannedText }}</pre>
                  </div>
                  <div v-if="action.executedText" class="execution-payload-block">
                    <div class="execution-payload-label">实际执行</div>
                    <pre class="execution-payload-text">{{ action.executedText }}</pre>
                  </div>
                  <div v-if="action.argumentsText" class="execution-payload-block">
                    <div class="execution-payload-label">调用参数</div>
                    <pre class="execution-payload-text">{{ action.argumentsText }}</pre>
                  </div>
                </div>

                <div v-if="action.errorMessage" class="execution-action-error">
                  {{ action.errorMessage }}
                </div>

                <div v-if="action.attempts.length" class="execution-attempt-list">
                  <div
                    v-for="attempt in action.attempts"
                    :key="attempt.id"
                    class="execution-attempt-item"
                    :class="`tone-${attempt.tone}`"
                  >
                    <div class="execution-attempt-head">
                      <span class="execution-attempt-title">第 {{ attempt.attemptNo }} 次尝试</span>
                      <span class="execution-attempt-status" :class="`tone-${attempt.tone}`">
                        {{ attempt.statusText }}
                      </span>
                    </div>
                    <div class="execution-attempt-summary">{{ attempt.summary }}</div>
                    <div v-if="attempt.errorMessage" class="execution-attempt-error">
                      {{ attempt.errorMessage }}
                    </div>
                  </div>
                </div>
              </article>
            </div>
            <div v-else class="detail-empty-state">
              本轮没有生成可展示的执行动作记录。
            </div>
          </section>
        </div>
      </div>

       <!-- 分析输出内容 / 原始返回联动预览 / 实时结论 -->
       <div class="output-section" v-if="liveVisible || (pane === 'analysis' && (selectedRun?.output || activePreview))">
         <div class="output-surface" @click="handleOutputSurfaceClick">
            <div
              v-if="liveVisible && liveOutputIsPlaceholder"
              ref="liveOutputRef"
              class="live-output-content"
              :class="{ 'is-placeholder': liveOutputIsPlaceholder }"
              @scroll="handleLiveOutputScroll"
            >
              {{ liveOutputText }}
            </div>
             <div
               v-else-if="liveVisible"
               ref="liveOutputRef"
               class="markdown-content live-markdown-content"
               @scroll="handleLiveOutputScroll"
               v-html="liveOutputHtml"
             ></div>
             <div v-else-if="activePreview" class="raw-output-content" :class="{ 'is-loading': activePreviewLoading }">
               {{ activePreviewText }}
             </div>
           <div v-else-if="renderedOutputLoading" class="detail-empty-state">
             正在渲染分析输出...
           </div>
           <div v-else-if="displaySplitOutputVisible" class="output-panels">
             <section class="output-panel output-panel-original">
               <header class="output-panel-head">
                 <span class="output-panel-eyebrow">一致性修正前</span>
                 <h3 class="output-panel-title">原始分析</h3>
               </header>
               <div class="markdown-content output-panel-body" v-html="renderedOriginalOutputHtml"></div>
             </section>
             <section class="output-panel output-panel-revised">
               <header class="output-panel-head">
                 <span class="output-panel-eyebrow">一致性修正后</span>
                 <h3 class="output-panel-title">修正后结论</h3>
               </header>
               <div class="markdown-content output-panel-body" v-html="renderedRevisedOutputHtml"></div>
             </section>
           </div>
           <div v-else class="markdown-content" v-html="renderedOutputHtml"></div>
         </div>
        </div>

      <div v-if="runErrorVisible" class="error-banner">
        {{ runErrorMessage }}
      </div>

      <!-- 无数据提示 -->
      <div v-if="!detailGridVisible && !selectedRunLoading" class="empty-state">
        <p>当前没有可展示的运行详情。完成一次任务执行后，这里会显示完整分析结果。</p>
      </div>
    </section>
  </section>
</div>
</template>

<script setup lang="ts">
import {validationMessage,analysisLabel,sessionLabel} from '@/features/research/freshness'
import { computed, nextTick, onMounted, onBeforeUnmount, ref, watch } from 'vue'

import { useAnalysisRuns } from '@/composables/useAnalysisRuns'
import { useRunStream } from '@/composables/useRunStream'
import { api } from '@/services/api'
import { useAppStore } from '@/stores/legacy'
import { CircleAlert, Play, ArrowRightLeft, Square, History, CalendarDays, ChevronRight, Trash2 } from '@lucide/vue'
import { getMarkdownRenderer } from '@/features/runs/markdown'
import RunListItem from '@/features/runs/RunListItem.vue'
import { formatTime, statusText, statusTone } from '@/utils/formatters'
import type { ApiDetail, TradeDetail } from '@/types'

const LIVE_MARKDOWN_RENDER_MIN_INTERVAL_MS = 32
const LIVE_OUTPUT_LOADING_HTML = '<p class="live-output-loading">正在生成最终结论...</p>'

const store = useAppStore()

const {
  selectedRun,
  selectedRunLoading,
  todayRuns,
  historyRuns,
  selectedDate,
  errorMessage: analysisError,
  renderedOutputHtml,
  renderedOriginalOutputHtml,
  renderedRevisedOutputHtml,
  renderedOutputLoading,
  loadInitialRuns,
  selectRun,
  refreshRunDetail,
  ensureRawToolPreview,
  loadHistoryRuns,
} = useAnalysisRuns({
  listRunsPage: api.listRunsPage,
  loadRunDetail: store.loadRunDetail,
  loadRawToolPreview: api.getRunRawToolPreview,
})

onMounted(() => {
  loadInitialRuns({ syncSelection: !liveFocused.value })
  if (!store.schedules.length) {
    store.loadSchedule().catch(() => {})
  }
})

const runStream = useRunStream()
const {
  liveActive,
  liveElapsed,
  liveOutputText,
  manualRunning,
  liveRunTypeLabel,
  liveRunId,
  liveFocused,
  liveStartedAtIso,
  liveVisible,
  pendingPostRunId,
} = runStream

const activeManualAction = ref<'analysis' | 'trade' | null>(null)

const livePlaceholderVisible = computed(() => {
  if (!liveActive.value) return false
  if (liveRunId.value === null) return true
  return !todayRuns.value.some((item) => item.id === liveRunId.value)
})

const preMarketScheduleId = computed(() => {
  const match = store.schedules.find((item) => item.name === '盘前分析')
  return match?.id ?? null
})

const manualRunTypeText = computed(() => {
  const match = preMarketScheduleId.value === null
    ? null
    : store.schedules.find((item) => item.id === preMarketScheduleId.value)

  return match?.run_type === 'trade' ? '交易任务' : '分析任务'
})

const tradeScheduleId = computed(() => {
  const match = store.schedules.find((item) => item.run_type === 'trade')
  return match?.id ?? null
})

const manualTradeRunTypeText = computed(() => '交易任务')

const manualRunButtonTitle = computed(() =>
  preMarketScheduleId.value === null
    ? '未找到盘前分析任务，将使用默认调度执行'
    : '手动执行一次盘前分析',
)

const manualTradeButtonTitle = computed(() =>
  tradeScheduleId.value === null
    ? '未找到交易任务，将使用默认手动交易模板执行'
    : '手动执行一次交易任务',
)

async function startManualRun(options: {
  scheduleId?: number
  runType?: 'analysis' | 'trade'
  action: 'analysis' | 'trade'
  runTypeLabel: string
}) {
  if (manualRunning.value) return
  const startedAt = Date.now()
  manualRunning.value = true
  activeManualAction.value = options.action
  liveFocused.value = true
  try {
    const { run_id } = await api.runNowStream(options.scheduleId, options.runType)
    runStream.start(run_id, {
      startedAt,
      runTypeLabel: options.runTypeLabel,
    }).catch((err) => {
      console.error('[TasksView] stream start failed', err)
    })
  } catch (error) {
    console.error('[TasksView] manual run failed', error)
    manualRunning.value = false
    activeManualAction.value = null
    liveFocused.value = false
  }
}

async function handleManualRun() {
  await startManualRun({
    scheduleId: preMarketScheduleId.value ?? undefined,
    action: 'analysis',
    runTypeLabel: manualRunTypeText.value,
  })
}

async function handleManualTrade() {
  await startManualRun({
    scheduleId: tradeScheduleId.value ?? undefined,
    runType: tradeScheduleId.value == null ? 'trade' : undefined,
    action: 'trade',
    runTypeLabel: manualTradeRunTypeText.value,
  })
}

const abortRequesting = ref(false)

async function handleAbortRun() {
  const runId = liveRunId.value
  if (runId === null || abortRequesting.value) return
  abortRequesting.value = true
  try {
    await api.abortRun(runId)
  } catch (error) {
    console.error('[TasksView] abort run failed', error)
    window.alert((error as Error).message || '中止运行失败')
  } finally {
    abortRequesting.value = false
  }
}

async function handleDeleteRun(runId: number) {
  const confirmed = window.confirm(`确定删除任务 #${runId} 吗？`)
  if (!confirmed) return

  try {
    await api.deleteRun(runId)
  } catch (error) {
    const message = (error as Error).message || '删除任务失败'
    if (message.includes('运行中的任务不可删除')) {
      const forceConfirmed = window.confirm(
        `任务 #${runId} 仍显示为进行中。若它其实已经卡死，可以强制删除。是否继续？`,
      )
      if (!forceConfirmed) return
      try {
        await api.deleteRun(runId, true)
      } catch (forceError) {
        console.error('[TasksView] force delete run failed', forceError)
        window.alert((forceError as Error).message || '强制删除任务失败')
        return
      }
    } else {
      console.error('[TasksView] delete run failed', error)
      window.alert(message)
      return
    }
  }

  if (selectedRun.value?.id === runId) {
    liveFocused.value = false
  }
  await Promise.all([
    loadInitialRuns({ syncSelection: true }),
    selectedDate.value ? loadHistoryRuns() : Promise.resolve(),
    store.refreshAfterRunCompletion(),
  ])
}

function focusLiveCard() {
  liveFocused.value = true
  clearPreviewFocus()
}

function isTodayRunActive(runId: number) {
  if (liveFocused.value && liveRunId.value === runId) {
    return true
  }
  return !liveFocused.value && selectedRun.value?.id === runId
}

function isTodayRunLive(runId: number) {
  return liveActive.value && liveRunId.value === runId
}

function handleTodayRunSelect(runId: number) {
  // 只有仍在运行中的实时卡片才聚焦快照；已结束的运行点击后查看完整详情。
  if (liveRunId.value === runId && liveActive.value) {
    focusLiveCard()
    return
  }
  handleSelectRun(runId, todayRuns.value)
}

async function reconcileFinishedRun() {
  const runId = pendingPostRunId.value
  if (runId === null) return
  pendingPostRunId.value = null

  const results = await Promise.allSettled([
    loadInitialRuns({ syncSelection: false }),
    refreshRunDetail(runId),
    store.refreshAfterRunCompletion(),
  ])
  const failed = results.find((result): result is PromiseRejectedResult => result.status === 'rejected')
  if (failed) {
    console.error('[TasksView] post-run refresh failed', failed.reason)
  }
  // 运行结束后从实时快照切换到完整详情：解除实时聚焦并选中该运行。
  // 若用户在流式期间已手动选择其他运行（liveFocused 已为 false），
  // 则不覆盖用户的选择。
  if (liveFocused.value) {
    liveFocused.value = false
    const detail = results[1]
    if (detail.status === 'fulfilled' && detail.value) {
      void selectRun(detail.value)
    }
  }
}

watch(
  () => runStream.state.status,
  (status) => {
    if (status !== 'connecting' && status !== 'running') {
      activeManualAction.value = null
    }
    if (status === 'completed' || status === 'failed') {
      void reconcileFinishedRun()
    }
  },
)

onMounted(() => {
  // Replay the post-completion reconcile when returning to this view
  // after a run finished while the component was unmounted.
  if (pendingPostRunId.value !== null) {
    void reconcileFinishedRun()
  }
})

onBeforeUnmount(() => {
  // Intentionally NOT stopping runStream here: the singleton keeps the SSE
  // connection alive across route changes so returning to this tab
  // still shows the live progress and the post-run refresh.
})

const historyDateInput = ref<HTMLInputElement | null>(null)
type RunPane = 'analysis' | 'news' | 'execution' | 'watchlist'
const pane = ref<RunPane>('analysis')
function showPane(next: RunPane) {
  clearPreviewFocus()
  pane.value = next
}

const activePreviewIndex = ref<number | null>(null)
const activePreviewLoading = ref(false)
const activePreviewError = ref('')
const apiListRef = ref<HTMLElement | null>(null)
const tradeListRef = ref<HTMLElement | null>(null)
const liveOutputRef = ref<HTMLElement | null>(null)
const liveRenderedOutputHtml = ref('')
const shouldFollowApiScroll = ref(true)
const shouldFollowTradeScroll = ref(true)
const shouldFollowLiveOutputScroll = ref(true)

let liveMarkdownFrameId: number | null = null
let liveMarkdownLatestContent = ''
let liveMarkdownLastRenderAt = 0
let liveMarkdownRenderTicket = 0

const detailGridVisible = computed(() => liveVisible.value || !!selectedRun.value)

const displayStatusStartTime = computed(() =>
  liveVisible.value ? liveStartedAtIso.value : selectedRun.value?.startTime ?? null,
)

const displayStatusDuration = computed(() =>
  liveVisible.value ? liveElapsed.value : selectedRun.value?.duration ?? '--',
)

const displayTokenBarVisible = computed(() => liveVisible.value || !!selectedRun.value)

const displayTokenSource = computed(() => {
  if (!liveVisible.value) {
    return selectedRun.value
  }

  if (selectedRun.value?.id === liveRunId.value) {
    return selectedRun.value
  }

  return null
})

const displayInputTokens = computed(() => displayTokenSource.value?.inputTokens ?? '--')

const displayOutputTokens = computed(() => displayTokenSource.value?.outputTokens ?? '--')

const displayTotalTokens = computed(() => displayTokenSource.value?.totalTokens ?? '--')

const displaySourceDiagnostics = computed(() => selectedRun.value?.sourceDiagnostics ?? [])

const displaySourceDiagnosticsVisible = computed(
  () => !liveVisible.value && displaySourceDiagnostics.value.length > 0,
)

const displaySelfSelectChangesVisible = computed(
  () => !liveVisible.value && !!selectedRun.value?.detailLoaded,
)

const displaySelfSelectAdditions = computed(() => selectedRun.value?.selfSelectAdditions ?? [])

const displaySelfSelectRemovals = computed(() => selectedRun.value?.selfSelectRemovals ?? [])

const displayExecutionVisible = computed(
  () => !liveVisible.value && !!selectedRun.value?.detailLoaded && (
    !!selectedRun.value?.executionSummary
    || !!selectedRun.value?.runActions.length
    || !!selectedRun.value?.backendExecutionReport
  ),
)

const displayExecutionSummary = computed(() => selectedRun.value?.executionSummary ?? null)

const displayExecutionStatusCounts = computed(
  () => displayExecutionSummary.value?.statusCounts ?? [],
)

const displayBackendExecutionReport = computed(
  () => selectedRun.value?.backendExecutionReport ?? null,
)

watch(
  () => [displayExecutionVisible.value, displaySourceDiagnosticsVisible.value, selectedRunLoading.value] as const,
  ([hasExecution, hasNews, loading]) => {
    if (!loading && ((pane.value === 'execution' && !hasExecution) || (pane.value === 'news' && !hasNews))) {
      showPane('analysis')
    }
  },
)

const reportOverallBadgeClass = computed(() => {
  const tone = displayBackendExecutionReport.value?.overallTone ?? 'neutral'
  if (tone === 'success') return 'success'
  if (tone === 'error' || tone === 'warning') return 'warning'
  return 'neutral'
})

const retryingActionIds = ref(new Set<number>())

async function handleRetryAction(action: { id: number }): Promise<void> {
  if (retryingActionIds.value.has(action.id)) return
  retryingActionIds.value = new Set(retryingActionIds.value).add(action.id)
  try {
    const result = await api.retryRunAction(action.id)
    if (result.ok) {
      store.notice = `工具重试成功：${result.summary ?? ''}`
    } else {
      store.notice = `工具重试失败：${result.error ?? '未知错误'}`
    }
    // 重试后刷新运行详情（动作状态/尝试记录/运行汇总已更新）
    if (selectedRun.value) {
      await store.loadRunDetail(selectedRun.value.id, { force: true })
    }
  } catch (error) {
    store.notice = `重试请求失败：${(error as Error).message}`
  } finally {
    const next = new Set(retryingActionIds.value)
    next.delete(action.id)
    retryingActionIds.value = next
  }
}

const displayRunActions = computed(() => selectedRun.value?.runActions ?? [])

const displaySplitOutputVisible = computed(() =>
  !liveVisible.value
  && !activePreview.value
  && !!selectedRun.value?.hasConsistencyRevision
  && !!selectedRun.value?.originalOutput
  && !!selectedRun.value?.revisedOutput,
)

const displayStatusDotClass = computed(() => {
  if (liveVisible.value) {
    if (runStream.state.status === 'failed' || runStream.state.status === 'error') {
      return 'dot-tone-error'
    }
    if (runStream.state.status === 'completed') {
      return 'dot-tone-success'
    }
    return 'dot-running'
  }

  return `dot-${statusTone(selectedRun.value?.status ?? 'idle')}`
})

const displayApiDetails = computed<ApiDetail[]>(() => {
  if (liveVisible.value) {
    return runStream.state.apiDetails
  }

  return selectedRun.value?.apiDetails ?? []
})

const displayTradeDetails = computed<TradeDetail[]>(() => {
  if (liveVisible.value) {
    return runStream.state.tradeDetails
  }

  return selectedRun.value?.tradeDetails ?? []
})

const liveRunStillRunning = computed(
  () => runStream.state.status === 'connecting' || runStream.state.status === 'running',
)

const displayApiEmptyText = computed(() =>
  liveVisible.value
    ? liveRunStillRunning.value
      ? '正在等待接口调用...'
      : '本次分析没有生成可展示的接口调用记录。'
    : '本次分析没有生成可展示的接口调用记录。',
)

const displayTradeEmptyText = computed(() =>
  liveVisible.value
    ? liveRunStillRunning.value
      ? '当前暂无交易执行记录。'
      : '本次分析没有生成可展示的模拟操作。'
    : '本次分析没有生成可展示的模拟操作。',
)

const liveOutputIsPlaceholder = computed(
  () => liveVisible.value && !runStream.state.finalStarted,
)

const liveOutputHtml = computed(() => {
  if (liveOutputIsPlaceholder.value) {
    return ''
  }
  return liveRenderedOutputHtml.value || LIVE_OUTPUT_LOADING_HTML
})

const runErrorVisible = computed(() => {
  if (liveVisible.value) {
    return runStream.state.status === 'failed' || runStream.state.status === 'error'
  }

  return selectedRun.value?.status === 'failed'
})

const runErrorMessage = computed(() => {
  if (liveVisible.value) {
    return runStream.state.errorMessage || '当前实时执行失败，请优先检查后端运行日志、模型配置或事件流连接状态。'
  }

  return '当前记录执行失败，请优先检查后端运行日志、模型配置或妙想接口状态。'
})

function getApiItemKey(api: ApiDetail, idx: number) {
  return api.stream_key || api.tool_call_id || `${api.tool_name}-${api.preview_index ?? 'live'}-${idx}`
}

function getApiItemStatusClass(api: ApiDetail) {
  if (api.status === 'running') {
    return 'is-running'
  }
  if (api.status === 'failed' || api.ok === false) {
    return 'is-failed'
  }
  return 'is-success'
}

function getTradeItemStatusClass(trade: TradeDetail) {
  if (trade.status === 'running') {
    return 'is-running'
  }
  if (trade.status === 'failed' || trade.ok === false) {
    return 'is-failed'
  }
  return 'is-success'
}

function getTradeItemKey(trade: TradeDetail, idx: number) {
  return trade.stream_key || `${trade.action}-${trade.symbol}-${trade.preview_index ?? 'live'}-${idx}`
}

const activePreview = computed(() => {
  if (typeof activePreviewIndex.value !== 'number') {
    return null
  }
  if (!selectedRun.value) {
    return null
  }
  return selectedRun.value.rawToolPreviews.find((item) => item.preview_index === activePreviewIndex.value) ?? null
})

const activePreviewText = computed(() => {
  if (activePreviewError.value) {
    return activePreviewError.value
  }
  if (activePreviewLoading.value && activePreview.value?.truncated) {
    return '正在加载完整原文...'
  }
  return activePreview.value?.preview ?? ''
})

const historyDateDisplay = computed(() => {
  if (!selectedDate.value) {
    return '选择日期'
  }

  const [year, month, day] = selectedDate.value.split('-')
  if (!year || !month || !day) {
    return '选择日期'
  }

  return `${year}/${month}/${day}`
})

function openHistoryDatePicker() {
  const input = historyDateInput.value
  if (!input) {
    return
  }

  if ('showPicker' in input && typeof input.showPicker === 'function') {
    input.showPicker()
    return
  }

  input.focus()
  input.click()
}

function handleSelectRun(runId: number, runs: typeof todayRuns.value) {
  const target = runs.find((item) => item.id === runId)
  if (!target) {
    return
  }
  liveFocused.value = false
  void selectRun(target, { force: target.id === liveRunId.value })
}

async function focusPreview(index: number | null) {
  if (typeof index !== 'number') {
    return
  }

  if (activePreviewIndex.value === index) {
    clearPreviewFocus()
    return
  }

  pane.value = 'analysis'
  activePreviewIndex.value = index
  activePreviewError.value = ''

  const runId = selectedRun.value?.id
  if (typeof runId !== 'number') {
    return
  }

  const preview = selectedRun.value?.rawToolPreviews.find((item) => item.preview_index === index)
  if (!preview || !preview.truncated) {
    activePreviewLoading.value = false
    return
  }

  activePreviewLoading.value = true
  try {
    await ensureRawToolPreview(runId, index)
  } catch (error) {
    console.error('[TasksView] raw preview load failed', error)
    if (activePreviewIndex.value === index) {
      activePreviewError.value = (error as Error).message || '完整原文加载失败'
    }
  } finally {
    if (activePreviewIndex.value === index) {
      activePreviewLoading.value = false
    }
  }
}

function clearPreviewFocus() {
  activePreviewIndex.value = null
  activePreviewLoading.value = false
  activePreviewError.value = ''
}

function isNearBottom(element: HTMLElement) {
  return element.scrollHeight - element.scrollTop - element.clientHeight <= 28
}

async function scrollContainerToBottom(
  elementRef: typeof apiListRef,
  followRef: typeof shouldFollowApiScroll,
) {
  await nextTick()
  const element = elementRef.value
  if (!element || !followRef.value) {
    return
  }
  window.requestAnimationFrame(() => {
    element.scrollTop = element.scrollHeight
  })
}

function handleApiListScroll() {
  const element = apiListRef.value
  shouldFollowApiScroll.value = !element || isNearBottom(element)
}

function handleTradeListScroll() {
  const element = tradeListRef.value
  shouldFollowTradeScroll.value = !element || isNearBottom(element)
}

function handleLiveOutputScroll() {
  const element = liveOutputRef.value
  shouldFollowLiveOutputScroll.value = !element || isNearBottom(element)
}

function clearLiveMarkdownRenderFrame() {
  if (liveMarkdownFrameId !== null) {
    window.cancelAnimationFrame(liveMarkdownFrameId)
    liveMarkdownFrameId = null
  }
}

async function renderLiveMarkdown(content: string, ticket: number) {
  const renderMarkdown = await getMarkdownRenderer()
  if (ticket !== liveMarkdownRenderTicket) {
    return
  }
  liveRenderedOutputHtml.value = content
    ? renderMarkdown(content)
    : LIVE_OUTPUT_LOADING_HTML
}

function flushLiveMarkdownRender(frameTime: number) {
  liveMarkdownFrameId = null

  if (frameTime - liveMarkdownLastRenderAt < LIVE_MARKDOWN_RENDER_MIN_INTERVAL_MS) {
    liveMarkdownFrameId = window.requestAnimationFrame(flushLiveMarkdownRender)
    return
  }

  liveMarkdownLastRenderAt = frameTime
  liveMarkdownRenderTicket += 1
  const ticket = liveMarkdownRenderTicket
  const content = liveMarkdownLatestContent

  void renderLiveMarkdown(content, ticket).finally(() => {
    if (ticket !== liveMarkdownRenderTicket) {
      return
    }
    if (content !== liveMarkdownLatestContent && liveMarkdownFrameId === null) {
      liveMarkdownFrameId = window.requestAnimationFrame(flushLiveMarkdownRender)
    }
  })
}

function scheduleLiveMarkdownRender(content: string) {
  liveMarkdownLatestContent = content
  if (liveMarkdownFrameId !== null) {
    return
  }
  liveMarkdownFrameId = window.requestAnimationFrame(flushLiveMarkdownRender)
}

function resetLiveMarkdownRenderState() {
  clearLiveMarkdownRenderFrame()
  liveMarkdownRenderTicket += 1
  liveMarkdownLatestContent = ''
  liveMarkdownLastRenderAt = 0
  liveRenderedOutputHtml.value = ''
}

function handleOutputSurfaceClick(event: MouseEvent) {
  if (!activePreview.value) {
    return
  }
  const target = event.target
  if (!(target instanceof HTMLElement)) {
    return
  }
  if (target.closest('.compact-item-button')) {
    return
  }
  if (target.closest('.raw-output-content')) {
    return
  }
  clearPreviewFocus()
}

function handleKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && activePreviewIndex.value !== null) {
    clearPreviewFocus()
  }
}

watch(
  () => selectedRun.value?.id,
  () => {
    showPane('analysis')
  },
  { immediate: true },
)

watch(
  () => displayApiDetails.value.length,
  (nextLength, previousLength = 0) => {
    if (!liveVisible.value || nextLength <= previousLength) {
      return
    }
    void scrollContainerToBottom(apiListRef, shouldFollowApiScroll)
  },
)

watch(
  () => displayTradeDetails.value.length,
  (nextLength, previousLength = 0) => {
    if (!liveVisible.value || nextLength <= previousLength) {
      return
    }
    void scrollContainerToBottom(tradeListRef, shouldFollowTradeScroll)
  },
)

watch(
  () => liveOutputIsPlaceholder.value ? liveOutputText.value : liveOutputHtml.value,
  (nextValue, previousValue = '') => {
    if (!liveVisible.value || nextValue === previousValue) {
      return
    }
    void scrollContainerToBottom(liveOutputRef, shouldFollowLiveOutputScroll)
  },
)

watch(
  () => [liveVisible.value, runStream.state.finalStarted, runStream.state.finalAnswer] as const,
  ([visible, finalStarted, content]) => {
    if (!visible || !finalStarted) {
      resetLiveMarkdownRenderState()
      return
    }
    void getMarkdownRenderer()
    scheduleLiveMarkdownRender(content)
  },
  { immediate: true },
)

watch(
  () => liveVisible.value,
  (visible) => {
    if (!visible) {
      return
    }
    showPane('analysis')
    shouldFollowApiScroll.value = true
    shouldFollowTradeScroll.value = true
    shouldFollowLiveOutputScroll.value = true
    void scrollContainerToBottom(apiListRef, shouldFollowApiScroll)
    void scrollContainerToBottom(tradeListRef, shouldFollowTradeScroll)
    void scrollContainerToBottom(liveOutputRef, shouldFollowLiveOutputScroll)
  },
)

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
  resetLiveMarkdownRenderState()
})

</script>

<style scoped src="../styles/run-detail.css"></style>
<style scoped>
.run-toolbar, .report-flag, .run-panes, .run-panes button { display: flex; align-items: center }
.run-toolbar { gap: 10px; margin-bottom: 20px }
.blocked-note { display: flex; align-items: center; gap: 9px; padding: 10px 13px; margin-bottom: 12px; font-size: 13px; background: #ffb0440e; border: 1px solid #e7a35030; color: #f1c28d; border-radius: 7px }
.blocked-note button { color: inherit; background: none; white-space: nowrap; border: 0; margin-left: auto; text-decoration: underline; text-underline-offset: 3px }
.run-toolbar h1 { margin: 0 auto 0 0; font-size: 23px; font-weight: 600 }
.run-toolbar .button, .run-toolbar .control { height: 36px; padding: 0 16px }
.run-toolbar .stop, .delete-run:hover { color: var(--gain) }
.run-workspace { display: grid; grid-template-columns: clamp(243px, 19vw, 306px) minmax(0, 1fr); gap: 18px; align-items: start }
.run-grid-panel { position: sticky; top: 18px; display: flex; flex-direction: column; max-height: max(470px, calc(100dvh - 185px)); padding: 20px 16px; overflow: auto }
.run-grid-panel .panel-head { padding: 0 4px; color: var(--muted) }
.run-grid-panel h2 { color: var(--text) }
.group-label { justify-content: space-between; margin: 4px; font-size: 13px; color: var(--muted) }
.date-input-trigger { font-size: 12px; width: auto; padding: 0 8px; height: 29px }
.run-number { color: var(--muted); font-size: 14px }
.analysis-panel { min-width: 0; padding: 18px 21px; min-height: calc(100dvh - 185px) }
.head-main { align-items: center }
.phase { color: var(--accent); font-size: 13px; overflow-wrap: anywhere }
.report-flag { padding: 4px 6px 4px 9px; font-size: 12px; gap: 5px; border-radius: 5px; border: 0; color: var(--accent); background: var(--accent-soft) }
.report-flag.tone-error { color: #ff99a2; background: #ff838318 }
.report-flag.tone-warning { color: #f8c881; background: #f8c88118 }
.report-flag.tone-running { color: #99c9ff; background: #99c9ff17 }
.report-flag.tone-neutral { color: var(--muted); background: #ffffff08 }
.run-panes { margin-bottom: 16px; gap: 26px; border-bottom: 1px solid var(--line) }
.run-panes button { padding: 8px 0 12px; gap: 6px; font-size: 14px; color: var(--muted); background: none; border: none; border-bottom: 2px solid transparent }
.run-panes button:hover { color: white }
.run-panes button[aria-pressed=true] { color: var(--accent); border-color: currentColor }
.run-panes span { font-size: 12px; padding: 0 5px; background: #ffffff07; border-radius: 4px }
.detail-grid { grid-template-columns: minmax(260px, 1fr) 1.12fr 1.12fr }
.detail-column { background: var(--raised) }
.status-copy { float: right; font-weight: 500; color: var(--text) }
.column-title { color: #b0bcc9; font-size: 12px }
.stat-main { gap: 6px; min-height: 43px; padding: 6px 9px }
.time-value { color: var(--text); font-weight: 500; font-size: clamp(12px, .98vw, 16px) }
.duration-value { white-space: nowrap; font-size: 11px }
.token-row { gap: 4px }
.token-item { font-size: 11px }
.error-banner { margin-bottom: 14px }
</style>
