import test from 'node:test'
import assert from 'node:assert/strict'
import type { AccountOverview, PositionOverview, RunDetail, RunSummary, RunSummaryPage } from '../src/types.ts'
import { allocationRatio, filterStocks, money, percent, sortPositions } from '../src/components/overview/portfolio.ts'
import { mapRunDetailToViewModel, runsForShanghaiDay } from '../src/features/runs/mapping.ts'
import { getBackendExecutionReport } from '../src/features/runs/execution.ts'
import { useAnalysisRuns } from '../src/composables/useAnalysisRuns.ts'
import { statusText } from '../src/utils/formatters.ts'

test('allocation uses the reported zero and distinguishes missing or zero assets', () => {
  const sample = { total_assets: 20000, total_market_value: 10000 } as AccountOverview
  assert.equal(allocationRatio(sample), 0.5)
  assert.equal(allocationRatio({ ...sample, total_position_ratio: 0 }), 0)
  assert.equal(allocationRatio({ ...sample, total_assets: 0 }), null)
  assert.equal(money(null), '—')
  assert.equal(money(0), '0.00')
  assert.equal(percent(-0.0234, true), '-2.34%')
})

test('search and sort handle codes, missing values and preserve original account order', () => {
  const rows = [
    { name: '甲', symbol: '600001.SH', day_profit: 0 },
    { name: '乙', symbol: '000002.SZ', day_profit: null },
    { name: '丙', symbol: '600003.SH', day_profit: -300 },
  ] as PositionOverview[]
  assert.equal(filterStocks(rows, ' .sh ').length, 2)
  assert.deepEqual(filterStocks(rows, '甲'), [rows[0]])
  assert.deepEqual(sortPositions(rows, 'day_profit', false).map(r => r.name), ['丙', '甲', '乙'])
  assert.deepEqual(sortPositions(rows, 'day_profit', true).map(r => r.name), ['甲', '丙', '乙'])
  assert.equal(rows[0].symbol, '600001.SH')
})

test('a completed run may have blocked writes and still carries the original protocol status', () => {
  const detail = {
    status: 'completed',
    decision_payload: {
      execution_report: {
        overall_status: 'NOT_CALLED', data_validation_passed: false,
        missing_required_tools: ['mx_get_orders'],
        blocked_actions: [{ action_type: 'BUY', tool_name: 'mx_moni_trade', reason: '缺少委托数据' }],
      },
    },
  } as RunDetail
  const report = getBackendExecutionReport(detail)!
  assert.equal(statusText(detail.status), '运行完成')
  assert.equal(report.overallStatus, 'NOT_CALLED')
  assert.equal(report.overallStatusText, '已拦截')
  assert.equal(report.blockedActions[0].reason, '缺少委托数据')
  assert.deepEqual(report.missingRequiredTools, ['mx_get_orders'])
  assert.equal(report.dataValidationPassed, false)
  assert.equal(report.verified, false)
})

test('unverified submission stays distinct from a filled order', () => {
  const detail = { decision_payload: { execution_report: {
    overall_status: 'SUBMITTED', trades: [{ action: 'SELL', status: 'SUBMITTED', quantity: 100 }],
  } } } as RunDetail
  const report = getBackendExecutionReport(detail)!
  assert.equal(report.trades[0].statusText, '已提交')
  assert.equal(report.verified, false)
})

test('independent source diagnostics survive mapping along with consistency revisions', () => {
  const result = mapRunDetailToViewModel({
    id: 123, final_answer: '初稿[一致性检查修正说明]修正稿',
    decision_payload: { original_final_answer: '原始答复' },
    skill_payloads: { prefetched_context_sources: { sources: {
      jin10: { source_label: 'Jin10', analysis_text: '金十摘要', ok: true },
      cls: { source_label: 'CLS', ok: false, error: '请求超时' },
    } } },
    trade_orders: [], actions: [], executed_actions: [],
  } as unknown as RunDetail)
  assert.equal(result.originalOutput, '原始答复')
  assert.equal(result.revisedOutput, '修正稿')
  assert.equal(result.hasConsistencyRevision, true)
  assert.equal(result.sourceDiagnostics.length, 2)
  assert.equal(result.sourceDiagnostics[0].diagnosisText, '金十摘要')
  assert.equal(result.sourceDiagnostics[1].failureReason, '请求超时')
  assert.equal(result.jin10DiagnosisText, '金十摘要')
})

test('today uses Shanghai midnight for UTC and offset timestamps', () => {
  const times = ['2026-05-11T15:59:59Z', '2026-05-11T16:00:00Z', '2026-05-12T23:59:59+08:00', '2026-05-12T16:00:00Z']
  const items = times.map(started_at => ({ started_at })) as RunSummary[]
  assert.deepEqual(runsForShanghaiDay(items, new Date('2026-05-12T12:00:00Z')), items.slice(1, 3))
})

test('a slow history request cannot replace the most recently selected date', async () => {
  let resolveOld!: (page: RunSummaryPage) => void
  const stale = new Promise<RunSummaryPage>(resolve => { resolveOld = resolve })
  const emptyPage: RunSummaryPage = { items: [], has_more: false, next_before_id: null }
  const state = useAnalysisRuns({
    listRunsPage: async options => options?.date === '2026-05-11' ? stale : emptyPage,
    loadRunDetail: async () => { throw new Error('unexpected detail request') },
    loadRawToolPreview: async () => { throw new Error('unexpected preview request') },
  })
  state.selectedDate.value = '2026-05-11'
  const first = state.loadHistoryRuns()
  state.selectedDate.value = '2026-05-12'
  await state.loadHistoryRuns()
  resolveOld({ ...emptyPage, items: [{ id: 1, started_at: '2026-05-11T12:00:00Z' } as RunSummary] })
  await first
  assert.deepEqual(state.historyRuns.value, [])
  assert.equal(state.selectedRun.value, null)
  assert.equal(state.errorMessage.value, '')
})

test('missing submission and cancellation statuses remain unconfirmed', () => {
  const report = getBackendExecutionReport({
    decision_payload: { execution_report: { trades: [{}], cancels: [{}] } },
  } as RunDetail)!
  assert.equal(report.overallStatus, 'UNKNOWN')
  assert.equal(report.trades[0].statusText, '状态未确认')
  assert.equal(report.cancels[0].statusText, '状态未确认')
})
