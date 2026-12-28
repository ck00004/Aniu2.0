import test from 'node:test'
import assert from 'node:assert/strict'
import {evidenceLabel,newsStep} from '../src/features/research/freshness.ts'
import {getBackendExecutionReport} from '../src/features/runs/execution.ts'
import type {RunDetail} from '../src/types.ts'

test('retain independent blocks while rejecting malformed causes',()=>{
  const execution_report={overall_status:'NOT_CALLED',data_validation_passed:false,
    block_reasons:['RECHECK','行情过期','资讯未就绪','行情过期',{},null,'']}
  const report=getBackendExecutionReport({decision_payload:{execution_report}} as unknown as RunDetail)!
  assert.deepEqual(report.blockReasons,['RECHECK','行情过期','资讯未就绪'])
})
test('render each source, part and duration independently',()=>{
  const step={source:'cls',kind:'chunk',index:2,chunks:3,ms:422958,status:'done'}
  assert.equal(newsStep(step),'CLS · 分块 2/3 · 422.96 秒 · 完成')
  assert.match(newsStep({...step,source:'jin10',kind:'merge',status:'failed'}),/JIN10.*合并.*未完成/)
})
for(const [code,label] of Object.entries({review_deferred:'暂缓复核',review_short:'预留复核时间不足',candidate_ready:'背景候选已形成',superseded:'预热已让位'})){
  test(code+' has a distinct label',()=>assert.equal(evidenceLabel(code),label))
}
