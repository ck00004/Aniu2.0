<template>
  <div class="rd-stats">
    <div>总资产（元）<b>{{money(p?.assets??null)}}</b></div>
    <div>现金余额（元）<b>{{money(p?.cash??null)}}</b></div>
    <div>总仓位<b>{{percent(p?.ratio??null)}}</b></div>
    <div>前三大持仓合计<b>{{percent(p?.top3??null)}}</b></div>
  </div>
  <MarketBoard v-if="record.snapshot.overview" :saved="record.snapshot.overview"/>
  <p v-for="msg in record.snapshot.breadth_issues" :key="msg" class="rd-warn">{{msg}}</p>
  <section class="rd-surface">
    <h2>持仓快照</h2>
    <table v-if="p?.positions?.length">
      <thead><tr><th>证券</th><th>持仓 / 可卖</th><th>现价 / 成本</th><th>当日盈亏</th><th>持仓盈亏</th><th>仓位</th></tr></thead>
      <tbody><tr v-for="r in p.positions" :key="r.symbol">
        <td>{{r.name}}　{{r.symbol}}</td><td>{{r.volume}} / {{r.available_volume}}</td>
        <td>{{money(r.current_price)}} / {{money(r.cost_price)}}</td>
        <td :class="tone(r.day_profit)">{{money(r.day_profit,true)}}</td><td :class="tone(r.profit)">{{money(r.profit,true)}}</td>
        <td>{{percent(r.position_ratio)}}</td>
      </tr></tbody>
    </table>
    <p v-else>该轮没有可用的持仓明细。</p>
  </section>
  <section class="rd-surface">
    <h2>决策档案</h2>
    <div v-if="record.snapshot.breadth" class="rd-row">快照情绪　<strong>{{record.snapshot.breadth.phase}} · {{record.snapshot.breadth.score}}</strong>　{{record.snapshot.breadth.leader}}</div>
    <p v-if="!record.dossiers?.length">本轮没有可归档的动作。</p>
    <details v-for="doc in record.dossiers" :key="doc.id">
      <summary>{{doc.id}}　{{doc.action}}　{{doc.symbol}}　{{doc.quantity||''}}　{{label(doc.status)}}</summary>
      <p>{{doc.reason||'未提供独立理由'}}</p><p>关联依据　{{doc.evidence_ids.map(label).join(' · ')||'缺少可匹配的证据'}}</p>
      <p>审查依据　{{doc.review_refs.map(label).join(' · ')||'无'}}</p>
    </details>
    <h2>持仓观察</h2>
    <p class="rd-muted">按持仓快照统计，浮盈和浮亏为观察区间极值。下次复核为建议时间。</p>
    <details v-for="(item,code) in record.tracking" :key="code">
      <summary>{{code}}　{{item.latest?.stance||'待补充观点'}}　观察 {{item.days}} 天　高点 {{percent(item.peak)}}　低点 {{percent(item.trough)}}</summary>
      <p v-if="item.origin?.length">剩余仓位最早建仓距今 {{item.held_days}} 天 · 按可见成交先进先出核对</p>
      <p v-for="o in item.origin" :key="o.plan">{{o.time}}　{{o.plan}}　均价 {{o.price}} · 剩余 {{o.remaining}} 股　{{o.reason}}　{{o.evidence.map(label).join(' · ')}}</p>
      <small v-if="!item.origin?.length">成交记录与当前数量尚未完整配对，建仓依据待核实。</small>
      <p>初次假设　{{item.initial?.reason||'待补充'}}</p>
      <p>最新判断　{{item.latest?.reason||'待补充'}}　失效条件　{{item.latest?.invalidate||'未知'}}</p>
      <p>建议复核　{{item.next_check}}</p>
      <table><tbody><tr v-for="x in item.timeline" :key="x.run"><td>#{{x.run}}</td><td>{{x.time}}</td><td>{{x.volume}} 股</td><td>{{x.stance}}</td><td>{{percent(x.ratio)}}</td></tr></tbody></table>
    </details>
    <h2>逐股跟踪</h2>
    <article v-for="row in rows" :key="row.symbol" class="rd-observation">
      <div class="rd-row"><strong>{{row.symbol}}</strong>
        <span v-for="note in row.notes" :key="note.role" class="rd-tag">{{label(note.role)}} · {{note.stance}}</span>
      </div>
      <p v-if="row.prior">上次观点 #{{row.prior.run_id}}　{{row.prior.stance}} · {{row.prior.reason}}</p>
      <p v-for="note in row.notes" :key="note.role">{{note.reason}}　<span class="rd-warn">失效条件　{{note.invalidate}}</span></p>
    </article>
    <p v-if="!rows.length">本轮没有结构化个股假设。启用协作后，可查看研究角色提出的验证条件。</p>
  </section>
  <section class="rd-surface">
    <h2>研究依据</h2>
    <details v-for="item in record.snapshot.feeds" :key="item.source"><summary>{{label(item.source)}} · {{item.total}} 条 · 新增 {{item.new}} · 修订 {{item.revised}} · 复用 {{item.cached}} · {{label(item.status)}}{{item.incomplete?" · 分页不全":""}}</summary>
      <pre>{{item.summary || '本轮没有可用诊断。'}}</pre>
      <p v-for="e in item.events" :key="e.id">E{{e.id}}　{{e.time}}　{{e.title}}</p>
    </details>
    <details v-for="key in (['market','stocks'] as const)" :key="key">
      <summary>{{label(key)}} · 行情摘录</summary><pre>{{record.snapshot[key] || '没有可用行情'}}</pre>
    </details>
    <details v-if="record.snapshot.memory?.length"><summary>关联经验 · {{record.snapshot.memory.length}} 条</summary>
      <p v-for="m in record.snapshot.memory" :key="m.id">M{{m.id}}　{{m.kind}} {{m.weight}}　{{m.content}}</p>
    </details>
    <details v-if="record.snapshot.feedback?.length"><summary>关联成交经验</summary>
      <p v-for="f in record.snapshot.feedback" :key="f.symbol">{{f.symbol}}　{{f.count}} 组配对 · 亏损 {{f.losses}} 组 · 毛盈亏 {{money(f.gross)}}　{{f.reminder}}</p>
    </details>
    <details v-for="tool in record.snapshot.tools" :key="tool.id">
      <summary>{{tool.id}} · {{tool.tool}}　{{tool.ok?'读取成功':'读取失败'}}　{{tool.query}}</summary>
      <pre>{{tool.sample || '完整调用记录请查看 AI 分析。'}}</pre>
    </details>
  </section>
</template>
<script setup lang="ts">
import {computed} from 'vue'
import MarketBoard from './MarketBoard.vue'
import {money,tone,percent} from '@/components/overview/portfolio'
import type { RecordDetail } from './types'
import { label } from './display'
const props=defineProps<{record:RecordDetail}>()
const p=computed(()=>props.record.snapshot.portfolio)
const rows=computed(()=>{
  const ideas=Object.entries(props.record.notes).flatMap(([role,n])=>(n.ideas??[]).map(i=>({...i,role})))
  return [...new Set(ideas.map(a=>a.symbol))].map(symbol=>({
    symbol,notes:ideas.filter(i=>i.symbol===symbol),prior:props.record.snapshot.prior?.find(i=>i.symbol===symbol),
  }))
})
</script>
