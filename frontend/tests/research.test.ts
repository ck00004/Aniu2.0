import test from 'node:test'
import assert from 'node:assert/strict'
import {parseBars,replay} from '../src/features/research/replay.ts'
import {eventsQuery,decisionStatus,describe} from '../src/features/research/display.ts'
import {newsUsage} from '../src/features/research/newsUsage.ts'
import type {RecordDetail,Usage} from '../src/features/research/types.ts'

const sample = [
  'symbol,time,price,volume,benchmark',
  '600001,2026-12-23 09:30:00,12,20,110',
  '600001,2026-12-22 10:00:00,20,100,90',
  '600001,2026-12-22 10:00:01,100,0,100',
  '600001,2026-12-22 10:00:02,10,200,100',
  '600001,2026-12-22 10:05:00,11,200,102',
  '600001,2026-12-22 10:15:00,9,100,104',
].join('\n')
const stamp='2026-12-22T10:00:00+08:00'

test('replay excludes same instant and zero volume, charges both sides, and exits on a later day',()=>{
  const r=replay(parseBars(sample),'600001',stamp,10)
  assert.equal(r.entry.price,10)
  assert.equal(r.exit?.price,12)
  assert.ok(Math.abs(r.net!-12*.999/(10*1.001)+1)<1e-8)
  assert.equal(r.drawdown,9/11-1)
  assert.ok(Math.abs(r.reaction[0].excess!-.08)<1e-8)
  assert.equal(r.reaction[2].move,null)
})
test('replay cannot infer missing future prices or pretend an intraday exit',()=>{
  assert.equal(replay(parseBars(sample).slice(0,-1),'600001',stamp,0).net,null)
  assert.throws(()=>replay(parseBars(sample),'600002',stamp,0))
  assert.throws(()=>replay(parseBars(sample),'600001',stamp,-1))
})
test('bad dates, bad prices and ambiguous samples are rejected',()=>{
  assert.throws(()=>parseBars(sample.replace('2026-12-23','2026-02-30')))
  assert.throws(()=>parseBars(sample.replace(',12,',',-1,')))
  assert.throws(()=>parseBars(sample+'\n'+sample.split('\n')[1]))
})
test('event search escapes reserved terms, zero cursor and optional source',()=>{
  const params=eventsQuery('2026-12-22','cls','  产能 & 库存  ',true,72)
  assert.equal(params.get('q'),'产能 & 库存')
  assert.equal(params.get('before'),'72')
  assert.equal(eventsQuery('2026-12-22','','',false).has('source'),false)
})
test('withdrawn or blocked drafts do not look submitted',()=>{
  const r={usage:{},plans:[],revisions:[{status:'withdrawn'}],execution:{overall_status:'NO_ACTION'}} as unknown as RecordDetail
  assert.equal(decisionStatus(r),'计划已撤回')
  assert.equal(decisionStatus({...r,blocked:'拒绝'}),'已拦截')
  assert.equal(describe({action:'BUY',symbol:'600001',quantity:100}),'买入 600001 100 股')
})
test('a later budget stop preserves the fact that an earlier action was submitted',()=>{
  const d={usage:{stop:'过期'},execution:{overall_status:'UNKNOWN',trades:[{}]}} as unknown as RecordDetail
  assert.equal(decisionStatus(d),'部分已执行')
})


const stage = {requests: 1, tokens: 300, ms: 100, efforts: [], failures: 0, estimated: false}
const baseUsage:Usage = {
  tokens: 1050, seconds: 2, tools: 0,
  stages: {jin10: stage, cls: {...stage, tokens: 150, estimated: true}, strategy: {...stage, tokens: 600}},
}

test('news usage keeps provider bills separate from attributed prompt estimates', () => {
  const stats = newsUsage({...baseUsage, news: {requests: 2, sources: {
    jin10: {before: 300, after: 180, saved: 120, references: 2},
    cls: {before: 100, after: 100, saved: 0, references: 0},
  }}})
  assert.equal(stats.preprocessing, 450)
  assert.equal(stats.estimated, true)
  assert.deepEqual(stats.rows.map(r=>r.estimated), [false,true])
  assert.deepEqual([stats.before,stats.after,stats.saved,stats.percent], [400,280,120,30])
  assert.equal(stats.references, 2)
  assert.equal(stats.requests, 2)
})

test('legacy usage has no savings data and an empty sample has no percentage', () => {
  const legacy = newsUsage(baseUsage)
  assert.equal(legacy.tracked, false)
  assert.equal(legacy.preprocessing, 450)
  const empty = newsUsage({...baseUsage, stages:{}, news:{requests:0, sources:{}}})
  assert.equal(empty.tracked, true)
  assert.equal(empty.percent, null)
  assert.equal(empty.saved, 0)
})
