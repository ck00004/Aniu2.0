import test from 'node:test'
import assert from 'node:assert/strict'
import {analysisLabel,sessionLabel,evidenceLabel,diagnosticLabel,validationMessage} from '../src/features/research/freshness.ts'
import {getBackendExecutionReport} from '../src/features/runs/execution.ts'
import type {RunDetail} from '../src/types.ts'

function view(overall_status:string, analysis_outcome:unknown, extra={}) {
  const execution_report={overall_status,analysis_outcome,data_validation_passed:false,...extra}
  return getBackendExecutionReport({decision_payload:{execution_report}} as unknown as RunDetail)!
}
for (const [code,label] of Object.entries({completed:'分析完成',degraded:'数据降级',expired:'证据过期',blocked:'计划已拦截'}))
  test('distinguish '+code,()=>assert.equal(analysisLabel(code),label))
test('pre-open analysis does not grant execution',()=>{
  const v=view('NO_ACTION',{status:'completed',phase:'pre',notes:['仅供研究',1,null],plans:0})
  assert.equal(sessionLabel(v.analysis?.phase),'盘前')
  assert.deepEqual(v.analysis?.notes,['仅供研究'])
  assert.equal(v.analysis?.noAction,true)
  assert.equal(v.dataValidationPassed,false)
})
test('old and unresolved reports keep actual execution status',()=>{
  assert.equal(view('INCOMPLETE',undefined).analysis,undefined)
  for (const code of ['NOT_CALLED','UNKNOWN','SUBMITTED','INCOMPLETE'])
    assert.equal(view(code,{status:'completed',plans:0}).analysis?.noAction,false)
  assert.equal(view('NO_ACTION',{status:'completed',plans:0},{unresolved_count:1}).analysis?.noAction,false)
})
test('show date mismatch, phase and news reserve independently',()=>{
  assert.equal(diagnosticLabel('mismatch'),'日期不符')
  assert.equal(evidenceLabel('after_frame'),'重采后')
  assert.equal(sessionLabel('lunch'),'午休')
  assert.match(validationMessage(['gotdx_overview'],'server_day'),/行情服务器日期/)
})
