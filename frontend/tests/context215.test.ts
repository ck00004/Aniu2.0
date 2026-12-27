import test from 'node:test'
import assert from 'node:assert/strict'
import {contextSummary,roundStatus} from '../src/features/research/contextUsage.ts'
import type {Usage,ContextRound} from '../src/features/research/types.ts'

const round:ContextRound={status:'done',input:90,limit:100,tokens:95,definitions:10,messages:[]}
const blocked:ContextRound={status:'blocked',reason:'context',input:101,limit:100,definitions:10,messages:[]}
const usage={stages:{strategy:{tokens:95,requests:1,estimated:false}},
  tokens:160,context_rounds:[round,blocked]} as Usage

test('main usage is a subtotal, a blocked request does not cost tokens',()=>{
  assert.deepEqual(contextSummary(usage),{total:95,estimated:false,mismatch:false,sent:1,blocked:1})
  assert.match(roundStatus(blocked),/未发送.*单次/)
  assert.match(roundStatus({...blocked,reason:'total'}),/并发预留/)
})
test('incomplete or conflicting receipts do not overwrite recorded totals',()=>{
  const partial=contextSummary({...usage,context_rounds:[{...round,tokens:110}]})
  assert.equal(partial.total,95)
  assert.ok(partial.mismatch)
  assert.equal(contextSummary({...usage,context_rounds:[{...round,status:'sent'}]}).mismatch,false)
})
test('legacy records and upstream failures remain distinguishable',()=>{
  assert.equal(contextSummary({...usage,context_rounds:undefined}).mismatch,false)
  assert.match(roundStatus({...round,status:'failed',reason:'provider_context'}),/发送后失败.*上游上下文/)
})
