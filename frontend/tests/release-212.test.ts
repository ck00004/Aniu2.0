import assert from 'node:assert/strict'
import test from 'node:test'
import { runQuality } from '../src/features/research/display.ts'
import type { Run } from '../src/features/research/types.ts'
import type { RunDetail } from '../src/types.ts'
import { getRunActions, getSelfSelectChanges } from '../src/features/runs/execution.ts'

test('zero-dispatch terminal record is labelled blocked and has no retry state', () => {
  const actions = getRunActions({ actions: [{
    id: 1, sequence_no: 1, tool_name: 'mx_moni_trade', phase: 'blocked_not_sent',
    status: 'failed_terminal', results: [], result_summary: '未发送',
  }] } as unknown as RunDetail)
  assert.equal(actions[0].status, 'blocked_not_sent')
  assert.match(actions[0].statusText, /未发送/)
})

test('watchlist changes exclude no-ops and unverified claims', () => {
  const record = { action: 'MANAGE_SELF_SELECT', query: '将600000加入自选股', verified: true }
  const changes = getSelfSelectChanges({ executed_actions: [
    record, { ...record, noop: true }, { ...record, verified: false },
  ] } as unknown as RunDetail)
  assert.equal(changes.additions.length, 1)
})

test('quality counts separate missing values, stale evidence and actions', () => {
  const rows = [{}, { validated: 1, news_state: 'ready', news_eligible: 0, unsent: 2 },
    { validated: 0, news_state: 'partial', degraded: 2, unresolved: 1 }] as Run[]
  assert.deepEqual(runQuality(rows), {
    count: 3, validation: '1 / 2', news: '1 / 2', expired: 1,
    degraded: 1, unsent: 2, unresolved: 1,
  })
})
