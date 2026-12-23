import type { PositionOverview } from '../../types.ts'

export interface Options {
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
export interface Usage {
  run_id?: number
  seconds: number
  tokens: number
  tools: number
  stop?: string
  stages: Record<string, {
    ms: number, tokens: number, requests: number, estimated: boolean, failures: number, efforts: string[]
  }>
}
export interface Run {
  run_id: number, started_at: string, model: string, profile: string, status: string, run_type: string,
  tokens: number, outcome: string, assisted: number
}
export interface Desk { runs: Run[], options: Options, live: Usage[], before: number | null }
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
export interface Regime {
  as_of:string, phase:string, score:number, coverage:number, breadth:number, promotion:number|null,
  broken_rate:number|null, negative:number|null, height:number, leader:string, streak:number,
  style:string|null, inflow:number|null, turnover:number|null
}
export interface RegimeHistory {rows:Regime[],validation:{phase:string,count:number,mean:number,positive:number}[]}
export interface RecordDetail {
  dossiers?: {id:string,action:string,symbol:string,quantity:number,reason:string,evidence_ids:string[],review_refs:string[],status:string}[]
  tracking?: Record<string,{since:string,days:number,initial?:Idea,latest?:Idea,peak:number|null,trough:number|null,next_check:string,timeline:{run:number,time:string,stance:string,ratio:number|null,volume:number}[]}>
  run_id: number, options: Options, model: string, profile: string, answer?: string, plan_id?: string,
  usage: Usage, blocked?: string, plans?: Plan[], revisions?: { revision: number, stage: string, status: string, actions: Plan[] }[],
  execution?: { overall_status: string, trades?: unknown[], cancels?: unknown[], self_selects?: unknown[], missing_required_tools: string[], blocked_actions: {reason:string}[] },
  notes: Record<string, Opinion>, review?: Opinion & { verdict: string },
  snapshot: {
    breadth?:Regime, as_of?: string, watch?: string[], market?: string, stocks?: string, prior?: (Idea & {run_id: number})[],
    feeds?: { source: string, events: News[], used: boolean, new: number, revised: number, cached: number,
      total: number, incomplete: boolean, status: string, summary: string }[],
    portfolio?: {
      assets: number | null, cash: number | null, ratio: number | null, top3: number | null, positions: PositionOverview[],
      excluded?: string[], closed: {name:string, symbol:string, volume:number, buy_price:number, sell_price:number, profit:number, profit_ratio:number}[],
      stats: {count:number, gross:number|null, win_rate:number|null, payoff:number|null}
    },
    tools?: { id: string, tool: string, query?: string, ok: boolean, sample?: string }[],
    memory?: { id: number, content: string, kind?:string, weight?:number }[]
    feedback?:{symbol:string,count:number,gross:number,losses:number,last_entry:string,reminder:string}[]
  },
  intents: { action_id?:number, symbol: string, side: string, quantity: number, status: string, updated_at: string, order_id?:string }[],
  shadows: { id: number, model: string, strategy: string, result: Opinion & {usage: Usage}, created_at: string }[]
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
