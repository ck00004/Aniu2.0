import type { PositionOverview } from '../../types.ts'

export interface Options {
  models?:Record<string,string>
  variants?:{strategy:string,model:string}[]
  auto_shadow?:boolean
  collaborate: boolean
  parallel: boolean
  incremental: boolean
  memory: boolean
  seconds: number
  tokens: number
  tools: number
  repeats: number
  max_orders: number
  max_age: number
  effort: 'low' | 'medium' | 'high' | 'max'
}
export interface NewsInput {
  before: number
  after: number
  saved: number
  references: number
}
export interface ContextRound {
  elapsed_ms?:number
  request_reason?:string
  seconds_left?:Record<string,number>
  status:'blocked'|'sent'|'failed'|'done'
  reason?:string|null
  definitions:number
  input:number
  limit:number
  remaining?:number
  used?:number
  reserved?:number
  estimated?:boolean
  tokens?:number
  messages:{
    role:string, tool?:string, call_id?:string, before:number, after:number,
    shown?:number, received?:number, omitted?:number, invalid?:number, duplicates?:number
  }[]
}
export interface MxNewsCall {
  n:number, mode:'call'|'blocked'|'replay', status:string, sent:boolean|null,
  http:number|null, business:boolean|null, received:number|null,
  valid:number, invalid:number, duplicates:number, shown:number, omitted:number,
  saved:number, delivered:boolean
}
export interface Usage {
  memory_reads?:{status:string,reused?:boolean,count?:number}[]
  repeat_counts?:Record<string,number>
  mx_news?: MxNewsCall[] | null
  mx_news_verified?: boolean | null
  context_rounds?: ContextRound[]
  news_steps?: {source:string,kind:string,index:number,chunks:number,ms:number,status:string}[]
  preparation_seconds?: number
  preparation_stage?: 'warm' | 'slot'
  news?: { requests: number, sources: Partial<Record<'jin10' | 'cls', NewsInput>> }
  active?:string[]
  events?:{role:string,kind:string,name:string,ms:number}[]
  tool_counts?:Record<string,number>
  run_id?: number
  seconds: number
  tokens: number
  tools: number
  stop?: string
  stages: Record<string, {
    ms: number, tokens: number, requests: number, estimated: boolean, failures: number, efforts: string[], failed_tokens?: number, max_input_estimate?: number
  }>
}
export interface Run {
  run_id: number, started_at: string, model: string, profile: string, status: string, run_type: string,
  tokens: number, outcome: string, assisted: number
  analysis_status?:string|null, validated?:number|null, news_state?:string|null, news_eligible?:number|null,
  unsent?:number|null, unresolved?:number|null, degraded?:number|null
}
export interface NewsPreparation { id:number, started_at:string, finished_at:string|null, status:string,
  usage:Partial<Usage>, source_status:Record<string,string> }
export interface Desk { runs: Run[], options: Options, live: Usage[], before: number | null, news_preparations?:NewsPreparation[] }
export interface News {
  id: number, kind: string, time: string, title: string, source: string, version: number, important: boolean
}
export interface EventRow extends News {
  content: string, first_seen: number, active: boolean, related: string[], analyzed: boolean
}
export interface EventPage { items: EventRow[], before: number | null, day: string, counts: Record<string, number> }
export interface Idea { symbol: string, stance: string, reason: string, invalidate: string }
export interface Opinion { summary: string, risks: string[], evidence: string[], ideas?: Idea[], error?: string }
export interface Plan { symbol?: string, action: string, quantity?: number, price?: number, reason?: string, query?: string, order_id?: string }
export interface MarketQuote {
  symbol:string,clock:string,price:number|null,prev_close:number,open?:number,high?:number,low?:number,
  auction?:{before_0920?:number|null,after_0920_change?:number|null,state:string,time?:string,price?:number,matched?:number,unmatched?:number,side?:string,points?:number}
}
export interface MarketReport {
  date_checks?:{endpoint:string,expected:number|string,server_day:string|null,status:string,reason?:string|null,count:number}[]
  filtered?:Record<string,number>
  source:string,as_of?:string,complete:boolean,total:number|null,quotes:MarketQuote[],auction_only?:Pick<MarketQuote,'symbol'|'auction'>[],missing:string[],issues:string[],auction_missing:string[],auction_requested?:boolean,
  indices?:Record<string,{price:number,prev_close:number,clock:string}>
}
export interface ObservationPreview {
  ready:boolean,values:Record<string,number>,missing:string[],issues:string[],as_of:string
}
export interface OrderAudit {ok:boolean,historical?:boolean,multiple_days?:boolean,matched_fills?:boolean,reason?:string}
export interface Regime {
  as_of:string, phase:string, score:number, coverage:number, breadth:number, promotion:number|null,
  broken_rate:number|null, negative:number|null, height:number, leader:string, streak:number,
  style:string|null, inflow:number|null, turnover:number|null
}
export interface RegimeHistory {rows:Regime[],validation:{phase:string,count:number,mean:number,positive:number}[]}
export interface RecordDetail {
  analysis_outcome?:{status:string,phase?:string|null,notes:string[],plans:number,expired:string[],degraded:boolean,history_verified:boolean,research_only:boolean}
  minute_diagnostics?:import('./freshness.ts').MinuteDiagnostic[]
  watch_checks?:{resolved_refs?:Record<string,string>,evidence_roles?:Record<string,string[]>,correction?:string,original_invalid_refs?:string[],symbol:string,operation?:string,status:string,reason?:string,invalid_refs?:string[],verdict?:string}[]
  freshness?:{ scope?:string,watch_repair?:{requested:number,accepted:number},max_age:number, eligible?:boolean, reason?:string, remaining?:number, renewals:number, slot?:string|null,
    news_checks?:{stage:string,seconds:number,reserve:number,samples:number,valid:boolean}[]
    review_reserve_s?:number, review_left_s?:number, review_market_s?:number, review_end_s?:number, review_samples?:number,
    background_candidates?:number, block_reasons?:string[],
    waits?:{kind:string,ms:number,lock_busy:boolean,warm_active:boolean,producer:boolean,lock_wait_ms?:number}[],
    events:{stage:string, reason?:string|null, at:string, preparation_id?:number|null,
      state?:string|null, market_at?:string|null, seconds:Record<string,number>}[] }
  slot?:{schedule_id:number,original_due?:string|null,retry:number,prior_run?:number,deadline:string}
  dossiers?: {id:string,action:string,symbol:string,quantity:number,reason:string,evidence_ids:string[],review_refs:string[],status:string}[]
  tracking?: Record<string,{origin?:{plan:string,run:number,time:string,price:number,remaining:number,reason:string,evidence:string[]}[], held_days?:number,since:string,days:number,initial?:Idea,latest?:Idea,peak:number|null,trough:number|null,next_check:string,timeline:{run:number,time:string,stance:string,ratio:number|null,volume:number}[]}>
  run_id: number, options: Options, model: string, profile: string, answer?: string, plan_id?: string,
  market_data_state?:{acquisition:string,coverage_complete:boolean,fresh:boolean,historical_research_allowed:boolean,write_eligible_market:boolean}
  news_preparation?:{preparation_id?:number|null,background_snapshot_state:string,background_age_seconds?:number|null,decision_age_seconds?:number,
    preparation_seconds?:number,used_sources?:string[],write_eligible?:boolean}
  research_degraded?:string[]
  usage: Usage, blocked?: string, plans?: Plan[], revisions?: { revision: number, stage: string, status: string, actions: Plan[] }[],
  execution?: { overall_status: string, trades?: unknown[], cancels?: unknown[], self_selects?: unknown[], missing_required_tools: string[], blocked_actions: {reason:string}[] },
  notes: Record<string, Opinion>, review?: Opinion & { verdict: string },
  snapshot: {
    historical_close?:{failures?:Record<string,number>,gateway_issue?:string}
    overview?:MarketReport,breadth_issues?:string[],breadth?:Regime, as_of?: string, watch?: string[], market?: string, stocks?: string, prior?: (Idea & {run_id: number})[],
    feeds?: { source: string, events: News[], used: boolean, new: number, revised: number, cached: number,
      total: number, incomplete: boolean, status: string, summary: string }[],
    portfolio?: {
      assets: number | null, cash: number | null, ratio: number | null, top3: number | null, positions: PositionOverview[],
      excluded?: string[], closed: {name:string, symbol:string, volume:number, buy_price:number, sell_price:number, profit:number, profit_ratio:number}[],
      stats: {count:number, gross:number|null, win_rate:number|null, payoff:number|null}
    },
    tools?: { id: string, tool: string, query?: string, ok: boolean, sample?: string }[],
    memory?: { id: number, content: string, kind?:string, weight?:number, trust_level?:string }[]
    feedback?:{symbol:string,count:number,gross:number,losses:number,last_entry:string,reminder:string}[]
  },
  intents: { action_id?:number, symbol: string, side: string, quantity: number, status: string, updated_at: string, order_id?:string }[],
  shadows: { id: number, model: string, strategy: string, result: Opinion & {usage: Usage, memory_comparison?: {
    as_of:string, without_l3:Opinion, unverified:number, empty_account:boolean|null, evidence_complete:boolean,
    quotes:number, requested:number|null, changes:{symbol:string, with_l3:string|null, without_l3:string|null}[]
  }}, created_at: string }[]
}

export interface EventTrail {
  stage:string,revision:number,allowed:string[],
  history:{at:string,stage:string,reason:string,evidence:number[]}[]
}
export interface Totals {count:number,gross:number|null,win_rate:number|null,payoff:number|null}
export interface Journal {
  stats:Totals, excluded:string[], window:number,
  samples:{symbol:string,date:string,buy:string,sell:string,qty:number,days:number,entry:number,exit:number,gross:number,cost:number,profit:number}[],
  groups:(Totals&{dimension:string,key:string})[],
  candidates:{run:number,symbol:string,kind:string,reason:string}[]
}

export interface Trial {
  rounds:number,name:string, cash:number, end:number, net:number, drawdown:number, orders:number, trades:number, frequency:number,
  cost:number, win_rate:number|null, payoff:number|null, avg_days:number|null, latency_ms?:number, tokens?:number, strategy?:string,
  curve:{time:string,value:number}[], holdings:Record<string,number>, reasons:Record<string,number>,
  fills:{symbol:string,action:string,time:string,qty:number,price:number,cash:number}[]
}
export interface Simulation{
  following_runs:number[],id:number,start:string,anchor:string,bars:number,fingerprint:string,settings:{cash:number,hold:number,fee:number,slippage:number,participation:number},
  trials:Trial[],observations:{symbol:string,kind:string,best:number,worst:number,drawdown:number,reactions:{move:number|null,excess:number|null,minutes:number}[]}[]
}
