import test from 'node:test'
import assert from 'node:assert/strict'
import {memorySummary,minuteSummary,watchAudit} from '../src/features/research/freshness.ts'
import {getBackendExecutionReport} from '../src/features/runs/execution.ts'
import type {RunDetail} from '../src/types.ts'

test('2960 treats pool context and direct evidence separately',()=>{
  const text=watchAudit({evidence_roles:{pool:['overview'],direct:['T8'],membership:['T1'],market:['T5']},correction:'classified',verdict:'PASS'})
  for (const term of ['自选池背景 overview','目标证据 T8','成员关系 T1','市场背景 T5','复核 PASS','未引用目标报价']) assert.ok(text.includes(term))
  assert.doesNotMatch(text,/已添加/)
})
test('diagnostics are per operation and PASS cannot turn an unknown write into success',()=>{
  const execution_report={overall_status:'UNKNOWN',watch_results:[
    {query:'操作一',status:'BLOCKED_NOT_SENT',correction:'rejected',invalid_refs:['overview'],write_attempts:0},
    {query:'操作二',status:'UNKNOWN',correction:'repaired',original_invalid_refs:['T81'],verdict:'PASS'},
  ]}
  const [a,b]=getBackendExecutionReport({decision_payload:{execution_report}} as unknown as RunDetail)!.watchResults
  assert.match(a.audit,/无效引用 overview.*修复未通过/)
  assert.match(a.statusText,/0次/)
  assert.match(b.audit,/原无效引用 T81.*已修正引用.*复核 PASS/)
  assert.doesNotMatch(b.audit,/overview/)
  assert.match(b.statusText,/待对账/)
})
test('old and malformed citations do not manufacture review or success',()=>{
  assert.equal(watchAudit({}),'')
  assert.equal(watchAudit({invalid_refs:[null,'secret words','T8'],evidence_roles:{direct:{}},verdict:'approved'}),'无效引用 T8')
})
test('memory misses and failed calls are different',()=>{
  assert.match(memorySummary([{status:'matched'},{status:'no_match'},{status:'no_match',reused:true},{status:'empty'},{status:'failed'}]),/命中 1.*未匹配 2.*空结果或格式异常 1.*调用失败 1.*复用 1/)
})
test('minute issue keeps original coverage when a complete retry succeeds',()=>{
  assert.match(minuteSummary({symbol:'600988',path:'history',cause:'missing_labels',received:239,closed:239,expected:240,missing:['14:47'],retry:'recovered'}),/分钟标签缺失.*history.*239\/240.*14:47.*补查已恢复/)
})
test('transport failure does not invent empty bars',()=>{
  assert.equal(minuteSummary({symbol:'600988',cause:'upstream_timeout'}),'600988 · 上游超时')
})

test('a tool name resolves to the cited record and no other symbol',()=>{
  const text=watchAudit({evidence_roles:{direct:['mx_screen_stocks']},resolved_refs:{mx_screen_stocks:'T8',other:'T7'}})
  assert.equal(text,'目标证据 mx_screen_stocks (T8)')
})
