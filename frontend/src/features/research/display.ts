import type { Plan, RecordDetail, Run } from './types.ts'
export const names: Record<string, string> = {
  ready:'已就绪', partial:'部分可用', pending:'准备中', stale:'已过期', revised:'已修订',
  running:'处理中', unavailable:'不可用', interrupted:'已中断',
  portfolio:'持仓快照', watch:'自选与持仓', prior:'历史假设', memory:'关联经验', verified:'已核对', executing:'执行中', cancel_pending:'撤单待核对', submitted_untracked:'已提交待核对',
  jin10: '金十', cls: '财联社', market: '市场环境', stocks: '个股研究', holdings: '持仓管理', strategy: '策略决策',
  review: '反方审查', shadow: '影子策略', PASS:'审查通过', BLOCK:'已否决', RECHECK:'要求复核', UNKNOWN:'待确认',
  NO_ACTION:'无写操作', SUBMITTED:'已提交', VERIFIED:'已回查', NOT_CALLED:'未执行', INCOMPLETE:'数据不全',
  BUY:'买入', SELL:'卖出', CANCEL:'撤单', MANAGE_SELF_SELECT:'调整自选', initial:'初始计划',
  required_tools:'数据补查', trade_consistency:'交易复核', self_select_consistency:'自选复核',
  empty:'无动作', current:'当前版本', withdrawn:'已撤回', superseded:'已替代', blocked:'已拦截',
  collection:'研究采集',filled:'已成交', failed:'失败', canceled:'已撤', partially_filled:'部分成交', canceled_partial:'部分成交后撤单',
  unknown:'待确认', submitted:'已提交', cached:'已复用', fetch_failed:'获取失败', no_items:'无新增',
  fallback_raw_context:'已回退原文', ok:'已分析', llm_unavailable:'模型不可用', completed:'已结束'
}
export function label(key?:string) { return key ? (names[key] || key) : '—' }
export function describe(p:Plan) {
  if (p.query) return p.query
  return [label(p.action), p.symbol, p.order_id, p.quantity ? p.quantity+' 股' : '', p.price ? '@ '+p.price : ''].filter(Boolean).join(' ')
}
export function decisionStatus(d:RecordDetail) {
  const report = d.execution
  if (d.usage.stop && [report?.trades,report?.self_selects,report?.cancels].some(rows=>rows?.length)) return '部分已执行'
  if (d.usage.stop || d.blocked || d.execution?.blocked_actions?.length) return '已拦截'
  if (d.revisions?.some(r => r.status === 'withdrawn') && !d.plans?.length) return '计划已撤回'
  return label(d.execution?.overall_status)
}
export function eventsQuery(day:string, source:string, q:string, history:boolean, before?:number) {
  const params = new URLSearchParams({day, history:String(history)})
  if (source) params.set('source',source)
  if (q.trim()) params.set('q',q.trim())
  if (before) params.set('before',String(before))
  return params
}

export function runQuality(rows: Run[]) {
  const withNews = rows.filter(r => !!r.news_state)
  const validated = rows.filter(r => r.validated != null)
  return {
    count: rows.length,
    validation: validated.length ? validated.filter(r => r.validated === 1).length + ' / ' + validated.length : '—',
    news: withNews.length ? withNews.filter(r => r.news_state === 'ready').length + ' / ' + withNews.length : '—',
    expired: withNews.filter(r => r.news_state === 'ready' && r.news_eligible === 0).length,
    degraded: rows.filter(r => (r.degraded ?? 0) > 0).length,
    unsent: rows.reduce((n, r) => n + (r.unsent ?? 0), 0),
    unresolved: rows.reduce((n, r) => n + (r.unresolved ?? 0), 0),
  }
}
