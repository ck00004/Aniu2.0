import test from 'node:test'
import assert from 'node:assert/strict'
import {evidenceLabel,remaining,validationMessage} from '../src/features/research/freshness.ts'
import {getSourceDiagnostics} from '../src/features/runs/diagnostics.ts'
import {getBackendExecutionReport} from '../src/features/runs/execution.ts'
import type {RunDetail} from '../src/types.ts'

for(const [state,label] of Object.entries({
  pending:'尚未就绪', stale:'已过期', revised:'已修订', interrupted:'服务重启', failed:'预处理失败', unavailable:'不完整'
})){
  test('background '+state+' stays separate from upstream errors',()=>{
    const sources={jin10:{ok:false,analysis_meta:{status:'background_'+state}},cls:{ok:false,analysis_meta:{status:'fetch_failed'}}}
    const diagnostics=getSourceDiagnostics({skill_payloads:{prefetched_context_sources:{sources}}} as unknown as RunDetail)
    assert.equal(diagnostics.length,2)
    assert.ok(diagnostics[0].sourceSummary?.includes(label))
    assert.ok(!diagnostics[0].sourceSummary?.includes('拉取失败'))
    assert.match(diagnostics[1].sourceSummary!,/拉取失败/)
  })
}

test('expired data is distinguished from missing reads',()=>{
  const execution_report={overall_status:'NOT_CALLED',data_validation_passed:false,
    missing_required_tools:['gotdx_overview','mx_get_balance'],market_reason:'expired'}
  const report=getBackendExecutionReport({decision_payload:{execution_report}} as unknown as RunDetail)!
  assert.match(validationMessage(report.missingRequiredTools,report.marketReason),/mx_get_balance.*已过期/)
  assert.match(validationMessage(['gotdx_overview'],'upstream'),/上游/)
  assert.match(validationMessage(['gotdx_overview'],'watch_changed'),/清单/)
  assert.match(validationMessage(['gotdx_overview']),/核验未通过/)
})
test('remaining window is per source and includes exact expiry',()=>{
  assert.equal(remaining(undefined),'')
  assert.equal(remaining({news:0,market:30,task:200}),'资讯 已到期 · 行情 30.0 秒 · 任务 200.0 秒')
  assert.equal(evidenceLabel('retired'),'原草案已作废')
  assert.equal(evidenceLabel('redecision'),'重新决策')
})
