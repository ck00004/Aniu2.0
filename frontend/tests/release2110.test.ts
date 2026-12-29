import test from 'node:test'
import assert from 'node:assert/strict'
import {analysisLabel,diagnosticLabel,evidenceLabel} from '../src/features/research/freshness.ts'
import {getBackendExecutionReport} from '../src/features/runs/execution.ts'
import type {RunDetail} from '../src/types.ts'

function report(watch_results?:unknown[]) {
  const execution_report = {overall_status:'PARTIAL',watch_results}
  return getBackendExecutionReport({decision_payload:{execution_report}} as unknown as RunDetail)!
}

test('2951 keeps evidence failure on its own row',()=>{
  const view=report([
    {query:'添加002212',status:'BLOCKED_NOT_SENT',write_attempts:0,reason:'无效引用'},
    {query:'添加300454',operation:'ADD',status:'VERIFIED'},
  ])
  assert.equal(view.overallStatusText,'部分完成')
  assert.equal(view.watchResults[0].reason,'无效引用')
  assert.match(view.watchResults[0].statusText,/未发送（0次）/)
  assert.equal(view.watchResults[1].reason,'')
  assert.equal(view.watchResults[1].statusText,'已添加 · 回读确认')
})
for (const [status,text] of [['NOOP','未发送'],['UNKNOWN','待对账'],['INVALID','待对账'],['REJECTED','上游拒绝'],['VERIFIED','已移除']]) {
  test('watch status '+status,()=>{
    const [v]=report([{query:'删除',operation:'REMOVE',status}]).watchResults
    assert.ok(v.statusText.includes(text))
    assert.equal(v.tone==='success',status==='VERIFIED')
  })
}
test('legacy or malformed data carries no new claims',()=>{
  assert.deepEqual(report().watchResults,[])
  assert.deepEqual(report([null,2,{}]).watchResults,[])
  assert.doesNotMatch(report([{query:'添加',status:'BLOCKED_NOT_SENT'}]).watchResults[0].statusText,/0次/)
})
test('separate analysis and watch outcomes',()=>{
  assert.equal(analysisLabel('partial'),'部分计划通过')
  assert.equal(evidenceLabel('watch_repair'),'自选引用修复')
  assert.equal(diagnosticLabel('coverage'),'分钟覆盖不足')
})
