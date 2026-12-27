import test from 'node:test'
import assert from 'node:assert/strict'
import { api } from '../src/services/api.ts'
import { useMxUsage, sourceLabel, type Usage, type WatchRow } from '../src/components/overview/mxUsage.ts'

function watch(): WatchRow {
  return { id: 7, symbol: '600001', operation: 'ADD', status: 'unknown', run_id: 21, manual: true,
    updated_at: '2026-12-20T12:00:00+08:00', request_time: '2026-12-20T10:00:00+08:00',
    auto_checks: 4, last_check_at: null, next_check_at: null, review: null }
}
function sample(trip = false): Usage {
  return { day: '2026-12-26', reset_at: '2026-12-27T00:00:00+08:00', max_checks: 4,
    pending: [watch()], history: [], groups: [{
      name: '自选股', success: 200, failed: trip ? 110 : 0, quota_errors: trip ? 110 : 0, limit: 200,
      remaining: 0, first_113: trip ? '2026-12-26T22:03:59+08:00' : null, endpoints: [],
    }] }
}

test('只读取本地免额度统计，实际报 113 后阻止人工请求', async t => {
  const get = t.mock.method(api, 'mxUsage', async () => sample(true))
  const check = t.mock.method(api, 'checkWatch', async () => ({ verified: true }))
  const view = useMxUsage()
  await view.update()
  assert.equal(view.reviewCount.value, 1)
  assert.equal(view.paused.value, true)
  assert.equal(view.group.value?.failed, 110)
  await view.check(watch())
  assert.equal(check.mock.callCount(), 0)
  assert.equal(get.mock.callCount(), 1)
})
test('参考用量不触发熔断，双击只发一次人工核实，请求包含原始版本', async t => {
  t.mock.method(api, 'mxUsage', async () => sample())
  const check = t.mock.method(api, 'checkWatch', async () => ({ verified: false }))
  const view = useMxUsage()
  await view.update()
  assert.equal(view.paused.value, false)
  await Promise.all([view.check(watch()), view.check(watch())])
  assert.equal(check.mock.callCount(), 1)
  assert.deepEqual(check.mock.calls[0]?.arguments, [7, { symbol:'600001',operation:'ADD',updated_at:watch().updated_at }])
  assert.match(view.notice.value, /继续阻止/)
})
test('未满复核条件的意图没有人工操作入口', async t => {
  const view = useMxUsage()
  const check = t.mock.method(api, 'checkWatch', async () => ({ verified: false }))
  view.edit({...watch(),manual:false})
  await view.check({...watch(),manual:false})
  assert.equal(view.form.value, undefined)
  assert.equal(check.mock.callCount(), 0)
})
test('人工结论需确认和依据，只提交允许字段，随后刷新', async t => {
  const get = t.mock.method(api, 'mxUsage', async () => sample())
  const record = t.mock.method(api, 'resolveWatch', async () => watch())
  const view = useMxUsage()
  view.edit(watch())
  assert.equal(view.form.value!.outcome, '')
  Object.assign(view.form.value!, {outcome:'failed', evidence:'   ' ,confirmed:true})
  await view.resolve()
  Object.assign(view.form.value!, {evidence:'已经核对原始流水', confirmed:false})
  await view.resolve()
  assert.equal(record.mock.callCount(), 0)
  view.form.value!.confirmed = true
  await view.resolve()
  assert.deepEqual(record.mock.calls[0]?.arguments, [7, { symbol:'600001',operation:'ADD',updated_at:watch().updated_at,
    outcome:'failed',evidence:'已经核对原始流水',confirmed:true }])
  assert.equal(get.mock.callCount(), 1)
  assert.equal(view.form.value, undefined)
})
test('核验发生版本冲突时不显示成功或自动重试', async t => {
  const get = t.mock.method(api, 'mxUsage', async () => sample())
  const check = t.mock.method(api, 'checkWatch', async () => { throw new Error('记录已变化') })
  const view = useMxUsage()
  await view.check(watch())
  assert.equal(view.notice.value, '')
  assert.match(view.error.value, /记录已变化/)
  assert.equal(view.busy.value, false)
  assert.equal(check.mock.callCount(), 1)
  assert.equal(get.mock.callCount(), 1)
})
test('能区分模型、研究、后台和历史未知来源', () => {
  const row = {success:3, failed:1, quota_errors:1, source:'main', run_id:125, schedule_id:9}
  assert.equal(sourceLabel(row),'主模型 · 定时 #9 · 运行 #125')
  assert.equal(sourceLabel({...row,source:'research'}),'研究团队 · 定时 #9 · 运行 #125')
  assert.equal(sourceLabel({...row,source:'idle_watch',run_id:null,schedule_id:null}),'后台自选对账')
  assert.equal(sourceLabel({...row,source:'unknown',run_id:null,schedule_id:null}),'历史来源未知')
})
