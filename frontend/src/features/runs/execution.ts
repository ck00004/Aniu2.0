import { watchAudit } from '../research/freshness.ts'
import type { RunActionResult, RunDetail } from '../../types.ts'
import type {
  ActionTone, BackendExecutionReportViewModel, ExecutionSummaryViewModel, RunActionViewModel, SelfSelectChange,
} from './types.ts'
import { formatJsonBlock, getApiToolText, getObjectValue, getStringValue, isRecord } from './payload.ts'

function normalizeSelfSelectTarget(rawTarget: string) {
  return rawTarget
    .replace(/^(把|将)/, '')
    .replace(/(加入|添加到?|放入|纳入|移除|移出|删除|去掉).+$/, '')
    .replace(/^(从)/, '')
    .replace(/(我的)?自选(股|列表)?(中)?/g, '')
    .replace(/[，。,；;:：]+$/g, '')
    .trim()
}

function parseSelfSelectChange(query: unknown): SelfSelectChange | null {
  const rawQuery = String(query ?? '').trim()
  if (!rawQuery) {
    return null
  }

  const normalized = rawQuery.replace(/\s+/g, '')
  const removalKeywords = ['移除', '移出', '删除', '去掉']
  const additionKeywords = ['加入', '添加', '放入', '纳入']
  const action = removalKeywords.some((keyword) => normalized.includes(keyword))
    ? 'remove'
    : additionKeywords.some((keyword) => normalized.includes(keyword))
      ? 'add'
      : null

  if (!action) {
    return null
  }

  const patterns: Array<{ action: 'add' | 'remove', regex: RegExp }> = [
    { action: 'add', regex: /(?:把|将)(.+?)(?:加入|添加到?|放入|纳入)(?:我的)?自选(?:股|列表)?/ },
    { action: 'remove', regex: /(?:把|将)(.+?)(?:从)?(?:我的)?自选(?:股|列表)?(?:中)?(?:删除|移除|移出|去掉)/ },
    { action: 'remove', regex: /(?:把|将)(.+?)(?:删除|移除|移出|去掉)(?:出)?(?:我的)?自选(?:股|列表)?/ },
    { action: 'add', regex: /(.+?)(?:加入|添加到?|放入|纳入)(?:我的)?自选(?:股|列表)?/ },
    { action: 'remove', regex: /(.+?)(?:从)?(?:我的)?自选(?:股|列表)?(?:中)?(?:删除|移除|移出|去掉)/ },
  ]

  const matched = patterns.find((item) => item.action === action && item.regex.test(rawQuery))
  const capture = matched ? rawQuery.match(matched.regex)?.[1] ?? '' : ''
  const target = normalizeSelfSelectTarget(capture) || rawQuery

  return {
    action,
    target,
    rawQuery,
  }
}

function getActionStatusMeta(status: unknown): { label: string, tone: ActionTone } {
  const normalized = String(status ?? '').trim().toLowerCase()
  const mapping: Record<string, { label: string, tone: ActionTone }> = {
    planned: { label: '已规划', tone: 'neutral' },
    executing: { label: '执行中', tone: 'running' },
    completed: { label: '已完成', tone: 'success' },
    success: { label: '成功', tone: 'success' },
    failed: { label: '失败', tone: 'error' },
    failed_retryable: { label: '待重试', tone: 'warning' },
    failed_terminal: { label: '终止失败', tone: 'error' },
    blocked_not_sent: { label: '已拦截，未发送', tone: 'warning' },
  }
  return mapping[normalized] ?? { label: normalized || '未知状态', tone: 'neutral' }
}

function formatTradeActionText(payload: Record<string, unknown>) {
  const action = String(payload.action ?? '').toUpperCase()
  const symbol = String(payload.symbol ?? '').trim()
  const name = String(payload.name ?? '').trim()
  const quantity = Number(payload.quantity ?? 0)
  const priceType = String(payload.price_type ?? 'MARKET').toUpperCase()
  const price = payload.price == null ? null : Number(payload.price)
  const target = name && symbol ? `${name}(${symbol})` : name || symbol || '标的'

  if (action === 'BUY' || action === 'SELL') {
    const side = action === 'BUY' ? '买入' : '卖出'
    const priceText = priceType === 'LIMIT' && typeof price === 'number'
      ? `限价 ${price}`
      : '市价'
    return `${side} ${target}${quantity > 0 ? ` ${quantity}股` : ''} ${priceText}`.trim()
  }

  if (action === 'CANCEL') {
    const orderId = String(payload.order_id ?? '').trim()
    return `撤单 ${orderId || target}`.trim()
  }

  return null
}

function describeActionPayload(payload: Record<string, unknown> | null) {
  if (!payload) {
    return null
  }

  const query = getStringValue(payload.query)
  if (query) {
    const change = parseSelfSelectChange(query)
    if (change) {
      return `${change.action === 'add' ? '新增自选' : '移除自选'} ${change.target}`
    }
    return query
  }

  const tradeText = formatTradeActionText(payload)
  if (tradeText) {
    return tradeText
  }

  return formatJsonBlock(payload)
}

function summarizeActionAttempt(result: RunActionResult) {
  const response = getObjectValue(result.response_payload)
  const summary = getStringValue(response?.summary)
  if (summary) {
    return summary
  }

  const responseResult = getObjectValue(response?.result)
  const orderId = getStringValue(responseResult?.order_id)
  if (orderId) {
    return `返回单号 ${orderId}`
  }

  if (getStringValue(result.error_message)) {
    return getStringValue(result.error_message) as string
  }

  return '本次尝试未返回额外摘要。'
}

export function getExecutionSummary(detail: RunDetail): ExecutionSummaryViewModel | null {
  const skillPayloads = getObjectValue(detail.skill_payloads)
  const decisionPayload = getObjectValue(detail.decision_payload)
  const payload = getObjectValue(skillPayloads?.execution_summary)
    || getObjectValue(decisionPayload?.execution_summary)

  const actions = Array.isArray(detail.actions) ? detail.actions : []
  const derivedStatusCounts = actions.reduce<Record<string, number>>((acc, item) => {
    const key = String(item.status ?? '').trim() || 'unknown'
    acc[key] = (acc[key] ?? 0) + 1
    return acc
  }, {})

  const totalPlanned = Number(payload?.total_planned ?? actions.length ?? 0)
  const totalExecuted = Number(
    payload?.total_executed
      ?? actions.filter((item) => String(item.status ?? '').toLowerCase() === 'completed').length,
  )
  const unresolvedCount = Number(
    payload?.unresolved_count
      ?? actions.filter((item) => String(item.status ?? '').toLowerCase() !== 'completed').length,
  )
  const fullyExecuted = typeof payload?.fully_executed === 'boolean'
    ? payload.fully_executed
    : totalPlanned === totalExecuted && unresolvedCount === 0
  const rawStatusCounts = getObjectValue(payload?.status_counts) ?? derivedStatusCounts
  const statusCounts = Object.entries(rawStatusCounts)
    .filter(([, value]) => typeof value === 'number' && Number.isFinite(value) && value > 0)
    .map(([key, value]) => {
      const meta = getActionStatusMeta(key)
      return {
        key,
        label: meta.label,
        value: Number(value),
        tone: meta.tone,
      }
    })

  if (!totalPlanned && !statusCounts.length && !actions.length) {
    return null
  }

  return {
    totalPlanned,
    totalExecuted,
    fullyExecuted,
    unresolvedCount,
    statusCounts,
    errorMessage: getStringValue(payload?.error_message) || getStringValue(detail.error_message),
  }
}

const EXECUTION_REPORT_STATUS_META: Record<string, { label: string, tone: ActionTone }> = {
  FAILED: { label: '执行失败', tone: 'error' },
  PLANNED: { label: '已规划', tone: 'neutral' },
  SUBMITTED: { label: '已提交', tone: 'running' },
  VERIFIED: { label: '已回查确认', tone: 'success' },
  NOOP: { label: '已满足（未发送）', tone: 'neutral' },
  UNKNOWN: { label: '状态未确认', tone: 'warning' },
  NOT_CALLED: { label: '声明未执行', tone: 'error' },
  PARTIAL: { label: '部分完成', tone: 'warning' },
  REJECTED: { label: '上游拒绝', tone: 'error' },
  BLOCKED_NOT_SENT: { label: '已拦截 · 未发送', tone: 'error' },
  BLOCKED_MISSING_DATA: { label: '已拦截', tone: 'error' },
  INCOMPLETE: { label: '数据不完整', tone: 'warning' },
  NO_ACTION: { label: '本轮无写操作', tone: 'neutral' },
}

function getReportStatusMeta(status: string): { label: string, tone: ActionTone } {
  return EXECUTION_REPORT_STATUS_META[status] ?? { label: status || '未知', tone: 'neutral' }
}

export function getBackendExecutionReport(detail: RunDetail): BackendExecutionReportViewModel | null {
  const decisionPayload = getObjectValue(detail.decision_payload)
  const payload = getObjectValue(decisionPayload?.execution_report)
  if (!payload) {
    return null
  }

  const overallStatus = getStringValue(payload.overall_status) || 'UNKNOWN'
  const overallMeta = getReportStatusMeta(overallStatus)
  const analysis = getObjectValue(payload.analysis_outcome)

  const trades = (Array.isArray(payload.trades) ? payload.trades : [])
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .map((item) => {
      const status = getStringValue(item.status) || 'UNKNOWN'
      const meta = getReportStatusMeta(status)
      return {
        symbol: getStringValue(item.symbol) || '',
        action: getStringValue(item.action) || '',
        quantity: Number(item.quantity ?? 0),
        statusText: meta.label,
        tone: meta.tone,
      }
    })

  const cancels = (Array.isArray(payload.cancels) ? payload.cancels : [])
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .map((item) => {
      const status = getStringValue(item.status) || 'UNKNOWN'
      const meta = getReportStatusMeta(status)
      return {
        orderId: getStringValue(item.order_id) || '',
        stockCode: getStringValue(item.stock_code) || null,
        statusText: meta.label,
        tone: meta.tone,
      }
    })

  const watchResults = (Array.isArray(payload.watch_results) ? payload.watch_results : [])
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object' && typeof item.query === 'string')
    .map((item) => {
      const raw = getStringValue(item.status) || ''
      const status = ['VERIFIED','NOOP','REJECTED','BLOCKED_NOT_SENT'].includes(raw) ? raw : 'UNKNOWN'
      const meta = getReportStatusMeta(status)
      let statusText = meta.label
      if (status === 'VERIFIED' && item.operation === 'ADD') statusText = '已添加 · 回读确认'
      if (status === 'VERIFIED' && item.operation === 'REMOVE') statusText = '已移除 · 回读确认'
      if (status === 'BLOCKED_NOT_SENT' && item.write_attempts === 0) statusText += '（0次）'
      if (status === 'UNKNOWN') statusText = '待对账 · 勿重发'
      return {
        symbol: getStringValue(item.symbol) || '', query: getStringValue(item.query) || '',
        audit:watchAudit(item), status, statusText, tone: meta.tone, reason: getStringValue(item.reason) || '',
      }
    })

  const selfSelects = (Array.isArray(payload.self_selects) ? payload.self_selects : [])
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .map((item) => {
      const status = getStringValue(item.status) || 'UNKNOWN'
      const meta = getReportStatusMeta(status)
      return {
        query: getStringValue(item.query) || '',
        statusText: meta.label,
        tone: meta.tone,
      }
    })

  const notCalledClaims = (Array.isArray(payload.not_called_claims) ? payload.not_called_claims : [])
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .map((item) => ({
      action: getStringValue(item.action) || '',
      target: getStringValue(item.target) || '',
    }))

  const provenBlocked = Array.isArray(payload.blocked_not_sent) ? payload.blocked_not_sent : []
  const blockedActions = (Array.isArray(payload.blocked_actions) ? payload.blocked_actions : [])
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .map((item, index) => {
      const fact = getObjectValue(provenBlocked[index])
      const proof = fact?.status === 'BLOCKED_NOT_SENT' && fact?.write_attempts === 0 && fact?.action === item.action_type
      return {
        toolName: getStringValue(item.tool_name) || '',
        actionType: getStringValue(item.action_type) || '',
        reason: getStringValue(item.reason) || '',
        ...(proof ? {target: getStringValue(fact?.query) || getStringValue(fact?.order_id) || getStringValue(fact?.symbol) || '', writeAttempts: 0} : {}),
      }
    })

  const missingRequiredTools = (Array.isArray(payload.missing_required_tools)
    ? payload.missing_required_tools
    : []
  ).map((item) => String(item ?? '')).filter(Boolean)

  const unresolvedActions = (Array.isArray(payload.unresolved_actions)
    ? payload.unresolved_actions
    : []
  )
    .filter((item): item is Record<string, unknown> => !!item && typeof item === 'object')
    .map((item) => ({
      symbol: getStringValue(item.symbol) || '',
      action: getStringValue(item.action) || '',
      quantity: Number(item.quantity ?? 0),
      reason: getStringValue(item.reason) || '',
    }))

  return {
    overallStatus,
    // 旧报告会把数据拦截和未执行声明都归为 NOT_CALLED，保留原始枚举。
    overallStatusText: overallStatus === 'NOT_CALLED' && blockedActions.length && !notCalledClaims.length
      ? '已拦截' : overallMeta.label,
    overallTone: overallMeta.tone,
    verified: payload.verified === true,
    trades,
    cancels,
    selfSelects,
    watchResults,
    notCalledClaims,
    blockedActions,
    unresolvedActions,
    unresolvedCount: Number(payload.unresolved_count ?? 0),
    missingRequiredTools,
    ...(Array.isArray(payload.block_reasons) ? {
      blockReasons: [...new Set(payload.block_reasons.filter((s): s is string => typeof s === 'string' && !!s.trim()))],
    } : {}),
    ...(payload.market_reason ? { marketReason: getStringValue(payload.market_reason) } : {}),
    ...(analysis && getStringValue(analysis.status) ? {analysis:{
      status: String(analysis.status), phase: getStringValue(analysis.phase) || '',
      notes: Array.isArray(analysis.notes) ? analysis.notes.filter((x):x is string=>typeof x==='string') : [],
      noAction: analysis.plans === 0 && overallStatus === 'NO_ACTION' && !blockedActions.length &&
        !unresolvedActions.length && !payload.unresolved_count && !trades.length && !cancels.length &&
        !selfSelects.length && !notCalledClaims.length,
    }} : {}),
    dataValidationPassed: payload.data_validation_passed !== false,
  }
}

export function getRunActions(detail: RunDetail): RunActionViewModel[] {
  const actions = Array.isArray(detail.actions) ? detail.actions : []

  return actions.map((action) => {
    const status = action.phase === 'blocked_not_sent' ? action.phase : action.status
    const statusMeta = getActionStatusMeta(status)
    const plannedPayload = getObjectValue(action.planned_action_payload)
    const executedPayload = getObjectValue(action.executed_action_payload)
    const argumentsPayload = getObjectValue(action.arguments_payload)
    const attempts = Array.isArray(action.results)
      ? action.results.map((result) => {
        const attemptStatus = getActionStatusMeta(result.status)
        return {
          id: result.id,
          attemptNo: result.attempt_no,
          status: result.status,
          statusText: attemptStatus.label,
          tone: attemptStatus.tone,
          summary: summarizeActionAttempt(result),
          errorMessage: getStringValue(result.error_message),
          finishedAt: getStringValue(result.finished_at),
        }
      })
      : []

    return {
      id: action.id,
      sequenceNo: action.sequence_no,
      title: describeActionPayload(executedPayload)
        || describeActionPayload(plannedPayload)
        || `${getApiToolText(action.tool_name).label}`,
      toolLabel: getApiToolText(action.tool_name).label,
      toolName: action.tool_name,
      status,
      statusText: statusMeta.label,
      tone: statusMeta.tone,
      resultSummary: getStringValue(action.result_summary),
      errorMessage: getStringValue(action.error_message),
      argumentsText: formatJsonBlock(argumentsPayload),
      plannedText: describeActionPayload(plannedPayload) || formatJsonBlock(plannedPayload),
      executedText: describeActionPayload(executedPayload) || formatJsonBlock(executedPayload),
      attempts,
    }
  })
}

export function getSelfSelectChanges(detail: RunDetail) {
  const changes = (detail.executed_actions ?? [])
    .filter((item): item is Record<string, unknown> => isRecord(item))
    .filter((item) => String(item.action ?? '').toUpperCase() === 'MANAGE_SELF_SELECT'
      && item.noop !== true && item.verified === true)
    .map((item) => parseSelfSelectChange(item.query ?? item.symbol))
    .filter((item): item is SelfSelectChange => item !== null)

  return {
    additions: changes.filter((item) => item.action === 'add'),
    removals: changes.filter((item) => item.action === 'remove'),
  }
}
