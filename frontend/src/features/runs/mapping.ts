import type { ApiDetail, RunDetail, RunSummary, TradeDetail, TradeOrder } from '../../types.ts'
import { getBeijingDateKey } from '../../utils/formatters.ts'
import type { AnalysisRunViewModel } from './types.ts'
import { getJin10SourceInfo, getSourceDiagnostics, getTradeSourceLabels } from './diagnostics.ts'
import { getBackendExecutionReport, getExecutionSummary, getRunActions, getSelfSelectChanges } from './execution.ts'
import { getApiToolText, getStringValue, isRecord } from './payload.ts'

const CONSISTENCY_REVISION_MARKER = '[一致性检查修正说明]'

function formatTokenValue(value: number | null | undefined) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? String(value) : '--'
}

function getConsistencyOutputSections(detail: RunDetail) {
  const decisionPayload = isRecord(detail.decision_payload) ? detail.decision_payload : null
  const originalFromDecision = getStringValue(decisionPayload?.original_final_answer)
  const finalAnswer = getStringValue(detail.final_answer)
  const outputMarkdown = getStringValue(detail.output_markdown)
  const errorMessage = getStringValue(detail.error_message)
  const analysisSummary = getStringValue(detail.analysis_summary)
  const fallbackOutput = outputMarkdown || finalAnswer || analysisSummary || errorMessage || '暂无分析输出'

  if (!finalAnswer || !finalAnswer.includes(CONSISTENCY_REVISION_MARKER)) {
    return {
      output: fallbackOutput,
      originalOutput: null,
      revisedOutput: null,
      hasConsistencyRevision: false,
    }
  }

  const [beforeMarker, ...afterMarkerParts] = finalAnswer.split(CONSISTENCY_REVISION_MARKER)
  const derivedOriginal = getStringValue(beforeMarker)
  const revisedCandidate = getStringValue(afterMarkerParts.join(CONSISTENCY_REVISION_MARKER))
  const originalOutput = originalFromDecision || derivedOriginal
  const revisedOutput = revisedCandidate || finalAnswer

  return {
    output: fallbackOutput,
    originalOutput,
    revisedOutput,
    hasConsistencyRevision: !!(originalOutput && revisedOutput),
  }
}

function getTokenUsage(detail: RunDetail) {
  const responseUsage = extractUsage(detail.llm_response_payload)
  const requestUsage = extractUsage(detail.llm_request_payload)

  const promptTokens = Number(responseUsage?.prompt_tokens ?? requestUsage?.prompt_tokens ?? 0)
  const completionTokens = Number(responseUsage?.completion_tokens ?? requestUsage?.completion_tokens ?? 0)
  const totalTokens = Number(responseUsage?.total_tokens ?? requestUsage?.total_tokens ?? promptTokens + completionTokens)

  return {
    input: promptTokens > 0 ? String(promptTokens) : '--',
    output: completionTokens > 0 ? String(completionTokens) : '--',
    total: totalTokens > 0 ? String(totalTokens) : '--',
  }
}

function getDuration(startedAt: string, finishedAt: string | null) {
  if (!finishedAt) {
    return '进行中'
  }

  const start = new Date(startedAt).getTime()
  const end = new Date(finishedAt).getTime()
  if (Number.isNaN(start) || Number.isNaN(end) || end <= start) {
    return '--'
  }

  const totalSeconds = Math.floor((end - start) / 1000)
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  return `${minutes}分${String(seconds).padStart(2, '0')}秒`
}

function getRunTypeText(detail: Pick<RunDetail, 'run_type' | 'trigger_source'>) {
  if (detail.run_type === 'trade') return '交易任务'
  if (detail.run_type === 'analysis') return '分析任务'
  if (detail.trigger_source === 'manual') return '手动运行'
  return '任务运行'
}

function extractUsage(payload: unknown): Record<string, unknown> | undefined {
  if (!payload || typeof payload !== 'object') {
    return undefined
  }

  const directUsage = (payload as { usage?: Record<string, unknown> }).usage
  if (directUsage && typeof directUsage === 'object') {
    return directUsage
  }

  const responses = (payload as { responses?: unknown[] }).responses
  if (Array.isArray(responses)) {
    for (let index = responses.length - 1; index >= 0; index -= 1) {
      const item = responses[index]
      if (!item || typeof item !== 'object') {
        continue
      }
      const usage = (item as { usage?: Record<string, unknown> }).usage
      if (usage && typeof usage === 'object') {
        return usage
      }
    }
  }

  return undefined
}

function extractTradeName(payload: unknown) {
  if (!payload || typeof payload !== 'object') {
    return ''
  }

  const candidates = [
    (payload as { name?: unknown }).name,
    (payload as { stock_name?: unknown }).stock_name,
    (payload as { stockName?: unknown }).stockName,
    (payload as { security_name?: unknown }).security_name,
    (payload as { securityName?: unknown }).securityName,
  ]

  for (const candidate of candidates) {
    const value = String(candidate ?? '').trim()
    if (value) {
      return value
    }
  }

  const result = (payload as { result?: unknown }).result
  if (result && result !== payload) {
    return extractTradeName(result)
  }

  return ''
}

function getTradeSummary(action: 'buy' | 'sell', symbol: string, name: string, volume: number, price: number | null, amount: number | null) {
  void name
  void price
  void amount

  const displaySymbol = symbol || '--'
  const actionText = action === 'sell' ? '卖出' : '买入'

  return `挂单${actionText}${displaySymbol}共计${volume}股。`
}

function mapApiDetails(detail: RunDetail): ApiDetail[] {
  const tradeToolNames = new Set(['mx_moni_trade', 'mx_moni_cancel'])
  const skillPayloads = detail.skill_payloads && typeof detail.skill_payloads === 'object'
    ? detail.skill_payloads
    : null
  const decisionPayload = detail.decision_payload && typeof detail.decision_payload === 'object'
    ? detail.decision_payload
    : null

  const toolCalls = Array.isArray(skillPayloads?.tool_calls)
    ? skillPayloads?.tool_calls
    : Array.isArray(decisionPayload?.tool_calls)
      ? decisionPayload?.tool_calls
      : []

  return toolCalls
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .filter((item) => !tradeToolNames.has(String(item.name ?? '')))
    .map((item, idx) => {
      const toolText = getApiToolText(String(item.name ?? ''))
      const result = item.result && typeof item.result === 'object'
        ? item.result as Record<string, unknown>
        : null
      const ok = typeof result?.ok === 'boolean' ? result.ok : null
      return {
        tool_name: String(item.name ?? ''),
        name: toolText.label,
        summary: toolText.summary,
        preview_index: idx,
        tool_call_id: typeof item.id === 'string' ? item.id : null,
        status: ok === false ? 'failed' : 'done',
        ok,
      }
    })
}

function resolveTradeDetailStatus(value: unknown): 'done' | 'failed' {
  const text = String(value ?? '').trim().toLowerCase()
  if (text && ['fail', 'error', 'reject'].some((flag) => text.includes(flag))) {
    return 'failed'
  }
  return 'done'
}

function mapTradeDetails(
  tradeOrders: TradeOrder[],
  executedActions: Array<Record<string, unknown>> | null,
  sourceLabels: string[],
): TradeDetail[] {
  if (tradeOrders.length > 0) {
    return tradeOrders.map((order) => {
      const price = order.price
      const action = String(order.action).toUpperCase() === 'SELL' ? 'sell' : 'buy'
      const name = extractTradeName(order.response_payload) || order.symbol
      const amount = price == null ? null : Number((price * order.quantity).toFixed(2))
      const status = resolveTradeDetailStatus(order.status)
      return {
        action,
        action_text: action === 'sell' ? '模拟卖出' : '模拟买入',
        symbol: order.symbol,
        name,
        volume: order.quantity,
        price,
        amount,
        summary: getTradeSummary(action, order.symbol, name, order.quantity, price, amount),
        source_labels: sourceLabels,
        tool_name: null,
        preview_index: null,
        status,
        ok: status !== 'failed',
      }
    })
  }

  return (executedActions ?? [])
    .filter((action) => ['BUY', 'SELL'].includes(String(action.action ?? '').toUpperCase()))
    .map((action) => {
    const actionName = String(action.action ?? '').toUpperCase()
    const actionType = actionName === 'SELL' ? 'sell' : 'buy'
    const price = action.price == null ? null : Number(action.price)
    const volume = Number(action.quantity ?? 0)
    const symbol = String(action.symbol ?? '--')
    const name = String(action.name ?? '').trim() || symbol
    const amount = price == null ? null : Number((price * volume).toFixed(2))
    const status = resolveTradeDetailStatus(action.status)
    return {
      action: actionType,
      action_text: actionName === 'SELL' ? '模拟卖出' : '模拟买入',
      symbol,
      name,
      volume,
      price,
      amount,
      summary: getTradeSummary(actionType, symbol, name, volume, price, amount),
      source_labels: sourceLabels,
      tool_name: null,
      preview_index: null,
      status,
      ok: status !== 'failed',
    }
    })
}

export function runsForShanghaiDay(items: RunSummary[], day: Date) {
  const key = getBeijingDateKey(day)
  return items.filter(item => key != null && getBeijingDateKey(item.started_at) === key)
}

export function mapRunSummaryToViewModel(summary: RunSummary): AnalysisRunViewModel {
  return {
    id: summary.id,
    interrupted: !!summary.error_message?.includes("服务重启"),
    analysisType: getRunTypeText(summary),
    startTime: summary.started_at,
    endTime: summary.finished_at,
    duration: getDuration(summary.started_at, summary.finished_at),
    status: summary.status,
    apiCalls: summary.api_call_count,
    tradeCount: summary.executed_trade_count,
    inputTokens: formatTokenValue(summary.input_tokens),
    outputTokens: formatTokenValue(summary.output_tokens),
    totalTokens: formatTokenValue(summary.total_tokens),
    apiDetails: [],
    rawToolPreviews: [],
    tradeDetails: [],
    output: null,
    originalOutput: null,
    revisedOutput: null,
    hasConsistencyRevision: false,
    summary: summary.analysis_summary || '--',
    detailLoaded: false,
    sourceDiagnostics: [],
    jin10BaseUrl: null,
    jin10SourceSummary: null,
    jin10DiagnosisText: null,
    jin10Metrics: [],
    jin10FailureReason: null,
    selfSelectAdditions: [],
    selfSelectRemovals: [],
    executionSummary: null,
    backendExecutionReport: null,
    runActions: [],
  }
}

export function mapRunDetailToViewModel(detail: RunDetail): AnalysisRunViewModel {
  const tokenUsage = getTokenUsage(detail)
  const apiDetails = detail.api_details?.length ? detail.api_details : mapApiDetails(detail)
  const rawToolPreviews = Array.isArray(detail.raw_tool_previews) ? detail.raw_tool_previews : []
  const outputSections = getConsistencyOutputSections(detail)
  const sourceDiagnostics = getSourceDiagnostics(detail)
  const tradeSourceLabels = getTradeSourceLabels(sourceDiagnostics)
  const tradeDetails = detail.trade_details?.length
    ? detail.trade_details
    : mapTradeDetails(detail.trade_orders, detail.executed_actions, tradeSourceLabels)
  const jin10SourceInfo = getJin10SourceInfo(sourceDiagnostics)
  const selfSelectChanges = getSelfSelectChanges(detail)
  const executionSummary = getExecutionSummary(detail)
  const backendExecutionReport = getBackendExecutionReport(detail)
  const runActions = getRunActions(detail)

  return {
    id: detail.id,
    interrupted: !!detail.error_message?.includes("服务重启"),
    analysisType: getRunTypeText(detail),
    startTime: detail.started_at,
    endTime: detail.finished_at,
    duration: getDuration(detail.started_at, detail.finished_at),
    status: detail.status,
    apiCalls: apiDetails.length,
    tradeCount: tradeDetails.length,
    inputTokens: tokenUsage.input,
    outputTokens: tokenUsage.output,
    totalTokens: tokenUsage.total,
    apiDetails,
    rawToolPreviews,
    tradeDetails,
    output: outputSections.output,
    originalOutput: outputSections.originalOutput,
    revisedOutput: outputSections.revisedOutput,
    hasConsistencyRevision: outputSections.hasConsistencyRevision,
    summary: detail.analysis_summary || '--',
    detailLoaded: true,
    sourceDiagnostics,
    jin10BaseUrl: jin10SourceInfo.jin10BaseUrl,
    jin10SourceSummary: jin10SourceInfo.jin10SourceSummary,
    jin10DiagnosisText: jin10SourceInfo.jin10DiagnosisText,
    jin10Metrics: jin10SourceInfo.jin10Metrics,
    jin10FailureReason: jin10SourceInfo.jin10FailureReason,
    selfSelectAdditions: selfSelectChanges.additions,
    selfSelectRemovals: selfSelectChanges.removals,
    executionSummary,
    backendExecutionReport,
    runActions,
  }
}
