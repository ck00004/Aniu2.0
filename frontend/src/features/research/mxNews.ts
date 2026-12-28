import type {Usage} from './types'

export const descriptions: Record<string,string> = {
  SUCCESS:'解析成功', NETWORK_ERROR:'网络异常', QUOTA_EXCEEDED:'额度耗尽',
  UPSTREAM_ERROR:'上游错误', NO_RESULTS:'搜索无结果', SCHEMA_UNKNOWN:'响应结构未知',
  PROJECTION_EMPTY:'记录不可用', BUDGET_LIMITED:'上下文预算不足',
}

export function mxSummary(usage:Pick<Usage,'mx_news'|'mx_news_verified'>) {
  if (!usage.mx_news?.length) return null
  const calls=usage.mx_news.filter(r=>r.mode==='call' && r.sent!==false)
  const attempted=calls.filter(r=>r.sent===true)
  const unknown=attempted.length!==calls.length
  const confirmed=calls.filter(r=>r.delivered && r.status==='SUCCESS' && r.shown>0)
  const known=calls.filter(r=>r.received!=null)
  const received=known.reduce((v,r)=>v+(r.received??0),0)
  const valid=known.reduce((v,r)=>v+r.valid,0)
  const shown=confirmed.reduce((v,r)=>v+r.shown,0)
  const gate=usage.mx_news_verified
  return {
    requests:unknown?null:attempted.length,
    http:unknown?null:attempted.filter(r=>r.http!=null && r.http>=200 && r.http<300).length,
    business:unknown?null:attempted.filter(r=>r.business===true).length,
    received:known.length?received:null, valid:known.length?valid:null, shown,
    partial:known.length!==calls.length, coverage:received?100*valid/received:null,
    saved:confirmed.reduce((v,r)=>v+r.saved,0),
    gate:gate==null?'未核验':gate?'通过':'未通过',
    local:usage.mx_news.length-calls.length,
  }
}
