import test from 'node:test'
import assert from 'node:assert/strict'
import {descriptions,mxSummary} from '../src/features/research/mxNews.ts'
import type {MxNewsCall} from '../src/features/research/types.ts'

const call:MxNewsCall={n:1,mode:'call',sent:true,http:200,business:true,status:'SUCCESS',
  received:15,valid:12,shown:10,omitted:2,duplicates:2,invalid:1,saved:321,delivered:true}

test('old records have no inferred search or gate success',()=>{
  assert.equal(mxSummary({}),null)
  assert.equal(mxSummary({mx_news:[]}),null)
  assert.equal(mxSummary({mx_news:[call]})?.gate,'未核验')
})
test('one call, one receipt across context turns',()=>{
  assert.deepEqual(mxSummary({mx_news:[call],mx_news_verified:true}),{
    requests:1,http:1,business:1,received:15,valid:12,shown:10,coverage:80,partial:false,
    saved:321,gate:'通过',local:0})
})
test('local suppression and reparse do not inflate upstream counts or savings',()=>{
  const s=mxSummary({mx_news:[call,{...call,n:2,mode:'replay'},{...call,n:3,mode:'blocked'}]})!
  assert.deepEqual([s.requests,s.local,s.received,s.saved],[1,2,15,321])
})
test('transport, business and parsing are separate',()=>{
  const s=mxSummary({mx_news:[call,{...call,n:2,business:false,status:'QUOTA_EXCEEDED',received:null},
    {...call,n:3,http:null,business:null,status:'NETWORK_ERROR',received:null},
    {...call,n:4,status:'SCHEMA_UNKNOWN',received:null}],mx_news_verified:false})!
  assert.deepEqual([s.requests,s.http,s.business,s.received,s.shown,s.saved,s.partial,s.gate],
    [4,3,2,15,10,321,true,'未通过'])
})
test('missing HTTP observation is distinct from zero requests',()=>{
  const s=mxSummary({mx_news:[{...call,sent:null,received:null,delivered:false}]})!
  assert.deepEqual([s.requests,s.http,s.business,s.received,s.coverage,s.saved],[null,null,null,null,null,0])
})
test('empty, budget and projection errors have no fake savings',()=>{
  for(const status of ['BUDGET_LIMITED','PROJECTION_EMPTY','NO_RESULTS']){
    const s=mxSummary({mx_news:[{...call,status,received:0,shown:0,valid:0}]})!
    assert.deepEqual([s.received,s.coverage,s.saved],[0,null,0])
    assert.ok(descriptions[status])
  }
})
