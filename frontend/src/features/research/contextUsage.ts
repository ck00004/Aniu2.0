import type {Usage, ContextRound} from './types'

export function contextSummary(usage:Usage) {
  const rounds=usage.context_rounds ?? []
  const sent=rounds.filter(r=>r.status!=='blocked')
  const stage=usage.stages.strategy
  const total=sent.reduce((v,r)=>v+(r.tokens ?? 0),0)
  const complete=sent.every(r=>r.tokens!=null && r.status!=='sent')
  return {
    sent:sent.length, blocked:rounds.length-sent.length,
    mismatch:complete && !!rounds.length &&
      (total!==(stage?.tokens ?? 0) || sent.length!==(stage?.requests ?? 0)),
    total:stage?.tokens ?? 0, estimated:!!stage?.estimated,
  }
}

const reasons:Record<string,string>={
  initial:'首轮预留不足',context:'单次上限',total:'累计预算或并发预留',
  provider_context:'上游上下文超限',upstream:'上游请求失败',
}
export function roundStatus(r:ContextRound) {
  const label={blocked:'未发送',done:'已完成',sent:'发送中',failed:'发送后失败'}[r.status]
  return r.reason ? [label,reasons[r.reason] ?? r.reason].join(' · ') : label
}
