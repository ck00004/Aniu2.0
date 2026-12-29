<template>
  <div class="rd">
    <header class="rd-row">
      <h1>研究工作台</h1>
      <span v-if="desk" class="rd-tag">{{desk.options.collaborate?'协作已启用':'标准模式'}}</span>
      <div class="rd-right rd-row">
        <select v-if="desk?.runs.length && showRecord" v-model.number="id" aria-label="选择研究记录" @change="select(id)">
          <option v-for="run in desk.runs" :key="run.run_id" :value="run.run_id">
            #{{run.run_id}}　{{formatMinuteTime(run.started_at)}} · {{run.run_type==='trade'?'交易':'分析'}} · {{run.assisted?'协作':'标准'}}{{run.analysis_status?' · '+analysisLabel(run.analysis_status):''}}
          </option>
        </select>
        <button class="control" v-if="desk?.before && showRecord" @click="load(true)">更早记录</button>
        <button class="control" @click="refresh" :disabled="busy" aria-label="刷新工作台"><RefreshCw :size="15"/>刷新</button>
      </div>
    </header>
    <div class="rd-tabs" role="group" aria-label="工作台视图">
      <button v-for="t in tabs" :key="t.key" :aria-pressed="tab===t.key" @click="tab=t.key">
        <component :is="t.icon" :size="16"/>{{t.label}}
      </button>
    </div>
    <div v-if="error" role="alert">{{error}}</div>
    <div v-if="desk?.live.length" class="rd-live">
      <div v-for="u in desk.live" :key="u.run_id" class="rd-row">
        <span class="rd-dot"/>运行中 #{{u.run_id}}　{{u.seconds}} s　{{u.tokens.toLocaleString()}} Token　工具 {{u.tools}} 次
        <span v-for="key in u.active" :key="key" class="rd-tag">{{label(key)}} 请求中</span>
        <span class="rd-muted">已返回　{{Object.keys(u.stages).map(label).join(' / ') || '等待响应'}}</span>
      </div>
    </div>
    <details v-if="quality.count && showRecord" class="rd-surface">
      <summary>运行质量 · 已加载 {{quality.count}} 轮研究记录</summary>
      <div class="rd-stats">
        <div>写入数据校验通过<b>{{quality.validation}}</b></div>
        <div>资讯读取就绪<b>{{quality.news}}</b></div>
        <div>就绪后失效<b>{{quality.expired}} 轮</b></div>
        <div>角色降级<b>{{quality.degraded}} 轮</b></div>
        <div>已拦截未发送<b>{{quality.unsent}} 笔</b></div>
        <div>执行报告待确认<b>{{quality.unresolved}} 笔</b></div>
      </div>
      <p>按当轮记录统计，缺失字段不计入分母。待确认数以当时的执行报告为准，最新状态请查看委托对账。</p>
    </details>
    <details v-if="desk?.news_preparations?.length" class="rd-surface">
      <summary>独立后台资讯准备 · 最近 {{desk.news_preparations.length}} 批（不重复计入交易任务）</summary>
      <table><thead><tr><th>批次</th><th>开始</th><th>阶段</th><th>耗时</th><th>状态</th><th>Jin10</th><th>CLS</th><th>Token（缺回执为估算）</th></tr></thead>
      <tbody><tr v-for="batch in desk.news_preparations" :key="batch.id"><td>#{{batch.id}}</td><td>{{formatTime(batch.started_at)}}</td>
        <td>{{batch.usage.preparation_stage === 'warm' ? '预热' : batch.usage.preparation_stage === 'slot' ? '临近任务' : '—'}}</td>
        <td>{{batch.usage.preparation_seconds == null ? '—' : batch.usage.preparation_seconds + ' 秒'}}
          <details v-if="batch.usage.news_steps?.length"><summary>分块耗时</summary>
            <div v-for="(step,i) in batch.usage.news_steps" :key="i">{{newsStep(step)}}</div>
          </details>
        </td>
        <td>{{label(batch.status)}}</td><td>{{label(batch.source_status.jin10)}}</td><td>{{label(batch.source_status.cls)}}</td>
        <td>{{batch.usage.tokens == null ? '未确认' : batch.usage.tokens.toLocaleString()}}</td></tr></tbody></table>
    </details>
    <EventFeed v-if="tab==='events'" ref="feed"/>
    <JournalView v-else-if="tab==='journal'" />
    <MarketBoard v-else-if="tab==='quotes'" />
    <MarketStudy v-else-if="tab==='market'" />
    <Settings v-else-if="tab==='settings' && desk" :options="desk.options" @saved="desk.options=$event"/>
    <div v-else-if="!d && busy" class="rd-empty">正在读取研究记录…</div>
    <section v-else-if="!d" class="rd-surface rd-empty">
      <Workflow :size="35"/><h2>暂无研究快照</h2>
      <p>新版任务完成后会在这里显示。可前往配置开启多 Agent 协作，或查看事件档案。</p>
      <button class="control" @click="tab='settings'">查看配置</button>
    </section>
    <template v-else>
      <div class="rd-row rd-info">
        <span>模型 {{d.model}}</span><span>策略版本 {{d.profile}}</span>
        <span>快照 {{formatTime(d.snapshot.as_of)}}</span>
        <span class="rd-right">{{d.options.collaborate?'多 Agent 协作':'标准分析'}} · {{label(selected?.status)}}</span>
      </div>
      <div v-if="warning" class="rd-block" role="status"><ShieldAlert :size="17"/>{{warning}}</div>
      <template v-if="tab==='agents'">
        <div class="rd-stats">
          <div>本轮执行状态<b :class="warning?'rd-warn':'rd-good'">{{decisionStatus(d)}}</b>
            <small>{{d.plan_id || '没有最终版本'}} · {{d.plans?.length || 0}} 项动作</small></div>
          <div>运行用时<b>{{d.usage.seconds}} <em>秒</em></b><small>本轮上限 {{d.options.seconds}} 秒</small></div>
          <div>模型总用量<b>{{d.usage.tokens.toLocaleString()}} <em>Token</em></b>
            <small>预算 {{d.options.tokens.toLocaleString()}} · {{Object.values(d.usage.stages).some(m=>m.estimated)?'含估算':'按回执统计'}}</small></div>
          <div>研究与决策工具<b>{{d.usage.tools}} <em>次</em></b><small>上限 {{d.options.tools}} 次</small></div>
        </div>
        <section v-if="d.analysis_outcome || d.market_data_state || d.news_preparation || d.watch_checks?.length || d.usage.memory_reads?.length || d.minute_diagnostics?.length" class="rd-surface">
          <h2>研究资料与写入资格</h2>
          <div v-if="d.analysis_outcome">
            <strong>{{ sessionLabel(d.analysis_outcome.phase) }} · {{ analysisLabel(d.analysis_outcome.status) }}</strong>
            <p v-for="note in d.analysis_outcome.notes" :key="note">{{note}}</p>
          </div>
          <p v-for="(count,key) in d.snapshot.historical_close?.failures" :key="key">{{ diagnosticLabel(String(key)) }} · {{count}} 只</p>
          <p v-if="d.snapshot.historical_close?.gateway_issue">收盘采集 · {{diagnosticLabel(d.snapshot.historical_close.gateway_issue)}}</p>
          <details v-if="d.minute_diagnostics?.length">
            <summary>分钟线首轮异常与补查 · {{ d.minute_diagnostics.length }} 只</summary>
            <p v-for="item in d.minute_diagnostics" :key="item.symbol">{{minuteSummary(item)}}</p>
          </details>
          <p v-if="d.usage.memory_reads?.length">记忆检索 · {{memorySummary(d.usage.memory_reads)}}</p>
          <div v-if="d.watch_checks?.length">
            <strong>自选逐项核验</strong>
            <p>此处只显示计划审核结果，实际变更请查看任务执行记录。</p>
            <p v-for="(item,i) in d.watch_checks" :key="i">
              {{ item.symbol }} · {{ item.operation==='ADD'?'添加':item.operation==='REMOVE'?'移除':'方向待核实' }}
              · {{item.status==='approved'?'计划通过':item.status==='blocked'?'已拦截':'待核验'}}
              <span v-if="item.reason"> · {{item.reason}}</span>
              <span v-if="watchAudit(item)" style="display:block;overflow-wrap:anywhere">{{watchAudit(item)}}</span>
            </p>
            <p v-if="d.freshness?.watch_repair">引用修复 {{d.freshness.watch_repair.accepted}} / {{d.freshness.watch_repair.requested}} 项</p>
          </div>
          <details v-if="d.snapshot.overview?.date_checks?.length || Object.keys(d.snapshot.overview?.filtered ?? {}).length">
            <summary>行情日期与过滤统计</summary>
            <p v-for="(check,i) in d.snapshot.overview?.date_checks" :key="i">
              {{ diagnosticLabel(check.endpoint) }} · 预期 {{check.expected}} · 服务器 {{check.server_day ?? '未返回'}} · {{diagnosticLabel(check.status)}}
              <span v-if="check.reason"> · {{diagnosticLabel(check.reason)}}</span>
            </p>
            <p v-for="(count,key) in d.snapshot.overview?.filtered" :key="key">{{diagnosticLabel(String(key))}} {{count}}</p>
          </details>
          <p v-if="d.market_data_state">实时行情 {{d.market_data_state.acquisition==='available'?'有报价':'无报价'}} · 覆盖 {{d.market_data_state.coverage_complete?'完整':'不完整'}} · 时效 {{d.market_data_state.fresh?'有效':'缺失/过期'}} · 历史研究 {{d.market_data_state.historical_research_allowed?'有闭盘证据':'无已核验历史快照'}} · 行情写入资格 {{d.market_data_state.write_eligible_market?'通过行情项（其他门禁仍需验证）':'未通过'}}</p>
          <p v-if="d.news_preparation">后台资讯批次 {{d.news_preparation.preparation_id ?? '—'}} · {{label(d.news_preparation.background_snapshot_state)}} · {{d.news_preparation.write_eligible?'通过资讯项':'未确认写入资格'}}
            <span v-if="d.news_preparation.used_sources"> · 分析来源 {{d.news_preparation.used_sources.join(' / ') || '无'}}</span>
            <span v-if="d.news_preparation.background_age_seconds != null"> · 读取时已过 {{d.news_preparation.background_age_seconds}} 秒</span>
            <span v-if="d.news_preparation.decision_age_seconds != null"> · 决策时已过 {{d.news_preparation.decision_age_seconds}} 秒</span>
          </p>
          <p v-if="d.research_degraded?.length" class="rd-warn">研究降级：{{d.research_degraded.join('、')}}</p>
        </section>
        <section class="rd-surface">
          <div class="rd-row"><h2>研究意见</h2><span class="rd-muted">各角色独立读取同一快照，只有主决策可以生成执行草案。</span>
            <button class="control rd-right" @click="tab='study'">查看依据 <ArrowUpRight :size="14"/></button>
          </div>
          <div class="rd-grid">
            <article v-for="(key,i) in ['market','stocks','holdings']" :key="key">
              <div class="rd-row"><span class="rd-index">0{{i+1}}</span><strong>{{label(key)}}</strong>
                <span class="rd-right rd-muted">{{d.notes[key]?.summary?'只读':d.notes[key]?.error?'不可用':'未启用'}}</span>
              </div>
              <p>{{d.notes[key]?.summary || d.notes[key]?.error || '本轮未获得独立研究意见。'}}</p>
              <small v-if="d.notes[key]?.risks?.length" class="rd-warn">{{d.notes[key].risks.join(' · ')}}</small>
              <div class="rd-refs"><span v-for="ref in d.notes[key]?.evidence" :key="ref">{{label(ref)}}</span></div>
            </article>
          </div>
          <div class="rd-grid rd-pair">
            <article><div class="rd-row"><BrainCircuit :size="18"/><strong>策略决策</strong><span class="rd-right rd-muted">计划形成时</span></div>
              <p class="rd-text">{{d.answer || '未获得决策结论。'}}</p></article>
            <article><div class="rd-row"><ShieldCheck :size="18"/><strong>反方审查</strong>
              <span class="rd-right rd-tag">{{d.review?label(d.review.verdict):d.blocked?'未放行':'未调用'}}</span></div>
              <p>{{d.review?.summary || d.blocked || '协作模式下，仅对通过数据核验的写入草案调用复核。'}}</p>
              <small v-for="risk in d.review?.risks" :key="risk" class="rd-warn">{{risk}}</small>
              <div class="rd-refs" v-if="d.review"><span v-for="ref in d.review.evidence" :key="ref">{{label(ref)}}</span></div>
            </article>
          </div>
        </section>
        <small v-if="d.slot" class="rd-muted">定时计划 #{{d.slot.schedule_id}} · 原时段 {{d.slot.original_due?formatTime(d.slot.original_due):'未知'}} · 第 {{d.slot.retry+1}} 次尝试
          <span v-if="d.slot.prior_run"> · 上次运行 #{{d.slot.prior_run}}</span> · 截止 {{formatTime(d.slot.deadline)}}</small>
        <section v-if="d.freshness" class="rd-surface">
          <h3>决策证据时效</h3>
          <p v-for="(check,i) in d.freshness.news_checks" :key="i">资讯{{evidenceLabel(check.stage)}} · {{check.valid?'有效':'未核验'}} · 余量 {{check.seconds}} 秒 · 预留 {{check.reserve}} 秒 · 主模型样本 {{check.samples}} 次</p>
          <p v-if="d.freshness.scope==='watchlist'">自选按标的核验，交易权限不适用。</p>
          <p v-else-if="d.freshness.eligible!=null && d.analysis_outcome?.plans!==0">决策时证据核验 · {{d.freshness.eligible ? "通过，发送前仍需复核" : "未通过，本轮只读"}} {{d.freshness.block_reasons?.length?'':d.freshness.reason}}</p>
          <ul v-if="d.freshness.block_reasons?.length"><li v-for="issue in d.freshness.block_reasons" :key="issue">{{issue}}</li></ul>
          <p v-if="d.freshness.review_reserve_s!=null">复核预留 {{d.freshness.review_reserve_s}} 秒 · 近期样本 {{d.freshness.review_samples ?? 0}} 次
            <span v-if="d.freshness.review_left_s!=null"> · 复核前最短余量 {{d.freshness.review_left_s}} 秒 · 行情余量 {{d.freshness.review_market_s}} 秒</span>
            <span v-if="d.freshness.review_end_s!=null"> · 复核结束余量 {{d.freshness.review_end_s}} 秒</span>
          </p>
          <div v-for="(w,i) in d.freshness.waits" :key="i">
            {{w.kind==='slot'?'等待正式批次':'补采'}} {{w.ms}} 毫秒 · {{w.producer?'本批采集中':'未发现本批采集'}} · {{w.warm_active?'预热运行中':'预热空闲'}} · 采集锁{{w.lock_busy?'已占用':'空闲'}}
            <span v-if="w.lock_wait_ms!=null"> · 锁等待 {{w.lock_wait_ms}} 毫秒</span>
          </div>
          <details v-if="d.usage.news_steps?.length"><summary>本轮资讯分块耗时</summary>
            <div v-for="(step,i) in d.usage.news_steps" :key="i">{{newsStep(step)}}</div>
          </details>
          <p>有效期 {{d.freshness.max_age}} 秒 · 重新决策 {{d.freshness.renewals}} 次
            <span v-if="d.freshness.remaining!=null"> · 最终可用时间 {{d.freshness.remaining}} 秒</span>
          </p>
          <div style="overflow:auto"><table>
            <thead><tr><th>时间</th><th>阶段</th><th>资讯批次</th><th>行情采集</th><th>当时剩余时间</th></tr></thead>
            <tbody><tr v-for="(e,i) in d.freshness.events" :key="i">
              <td>{{formatTime(e.at)}}</td><td>{{evidenceLabel(e.stage)}}<span v-if="e.reason"> · {{evidenceLabel(e.reason)}}</span></td>
              <td>{{e.preparation_id ?? '—'}} · {{evidenceLabel(e.state)}}</td>
              <td>{{e.market_at ? formatTime(e.market_at) : '—'}}</td><td>{{remaining(e.seconds)}}</td>
            </tr></tbody>
          </table></div>
        </section>
        <Metrics :usage="d.usage"/>
      </template>
      <Strategy v-else-if="tab==='study'" :record="d"/>
      <PortfolioLab v-else-if="tab==='simulation'" :record="d" :key="d.run_id" @reload="reload"/>
      <template v-else-if="tab==='audit'">
        <section class="rd-surface">
          <div class="rd-row"><h2>计划版本</h2><span class="rd-tag">{{decisionStatus(d)}}</span><small>仅记录当时决策，后续变化请核对委托。</small></div>
          <div v-for="rev in d.revisions" :key="rev.revision" class="rd-rev">
            <strong>V{{rev.revision}}　{{label(rev.stage)}}</strong>
            <div><p v-for="(a,i) in rev.actions" :key="i">{{describe(a)}}　<small class="rd-inline">{{a.reason}}</small></p>
            <span v-if="!rev.actions.length">无写入动作</span></div>
            <span class="rd-end">{{label(rev.status)}}</span>
          </div>
          <h3>最新委托核对</h3>
          <p>显示本地意图最后同步的状态，刷新此页不会向远端查询。委托数量不代表成交数量。</p>
          <div v-for="(i,k) in d.intents" :key="k" class="rd-row rd-observation">
            <strong>{{label(i.side.toUpperCase())}}</strong>
            <span v-if="i.side!=='CANCEL'">{{i.symbol}} · 委托 {{i.quantity}} 股</span>
            <small v-if="i.action_id">动作 #{{i.action_id}}</small>
            <span>委托号 {{i.order_id || '待确认'}}</span><span>{{label(i.status.toLowerCase())}}</span>
            <span class="rd-right">{{formatTime(i.updated_at)}}</span>
          </div>
          <p v-if="!d.intents.length">没有关联的交易意图记录。已提交的委托还需要核实成交。</p>
        </section>
        <section class="rd-surface">
          <h2>账户已平仓样本</h2>
          <p>根据该轮可见委托计算，按证券汇总，不含手续费。该统计不代表本轮策略收益。</p>
          <div v-if="performance?.count" class="rd-stats">
            <div>已平仓标的<b>{{performance.count}}</b></div><div>毛收益<b>{{money(performance.gross,true)}}</b></div>
            <div>胜率<b>{{percent(performance.win_rate)}}</b></div><div>平均盈亏比<b>{{money(performance.payoff)}}</b></div>
          </div>
          <table v-if="performance?.count"><thead><tr><th>股票</th><th>股数</th><th>买入均价</th><th>卖出均价</th><th>盈亏</th><th>收益率</th></tr></thead>
          <tbody><tr v-for="c in d.snapshot.portfolio?.closed" :key="c.symbol"><td>{{c.name}} {{c.symbol}}</td><td>{{c.volume}}</td>
          <td>{{money(c.buy_price)}}</td><td>{{money(c.sell_price)}}</td><td :class="tone(c.profit)">{{money(c.profit,true)}}</td><td>{{percent(c.profit_ratio,true)}}</td></tr></tbody></table>
          <p v-else>没有可验证的完整平仓记录。</p>
          <p v-if="d.snapshot.portfolio?.excluded?.length" class="rd-warn">未纳入统计（成交记录不完整或存在歧义）　{{d.snapshot.portfolio.excluded.join('、')}}</p>
        </section>
        <ReplayLab :record="d" :key="d.run_id" @reload="reload"/>
      </template>
    </template>
  </div>
</template>
<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { BrainCircuit, Workflow, Newspaper, ChartColumn, History, Settings2, RefreshCw, ShieldCheck, ArrowUpRight, ShieldAlert } from '@lucide/vue'
import { api } from '@/services/api'
import { formatMinuteTime,formatTime } from '@/utils/formatters'
import { money, percent, tone } from '@/components/overview/portfolio'
import { decisionStatus, describe, label, runQuality } from '@/features/research/display'
import type { Desk, RecordDetail } from '@/features/research/types'
import EventFeed from '@/features/research/EventFeed.vue'
import Settings from '@/features/research/Settings.vue'
import Strategy from '@/features/research/Strategy.vue'
import {analysisLabel,sessionLabel,diagnosticLabel,evidenceLabel,remaining,newsStep,minuteSummary,memorySummary,watchAudit} from '@/features/research/freshness'
import Metrics from '@/features/research/Metrics.vue'
import ReplayLab from '@/features/research/ReplayLab.vue'
import MarketBoard from '@/features/research/MarketBoard.vue'
import MarketStudy from '@/features/research/MarketStudy.vue'
import JournalView from '@/features/research/JournalView.vue'
import PortfolioLab from '@/features/research/PortfolioLab.vue'
const tabs=[
  {key:'agents',label:'Agent 协作',icon:Workflow},{key:'events',label:'情报中心',icon:Newspaper},
  {key:'quotes',label:'行情与竞价',icon:ChartColumn},
  {key:'market',label:'情绪周期',icon:ChartColumn},
  {key:'study',label:'策略研究',icon:ChartColumn},{key:'audit',label:'交易复盘',icon:History},
  {key:'journal',label:'收益归因',icon:ChartColumn},
  {key:'simulation',label:'组合实验',icon:Workflow},
  {key:'settings',label:'运行配置',icon:Settings2},
]
const tab=ref('agents'), id=ref(0), desk=ref<Desk>(), d=ref<RecordDetail>(), error=ref(''),busy=ref(false)
const feed=ref<InstanceType<typeof EventFeed>>()
const selected=computed(()=>desk.value?.runs.find(r=>r.run_id===id.value))
const quality=computed(()=>runQuality(desk.value?.runs ?? []))
const performance=computed(()=>d.value?.snapshot.portfolio?.stats)
const warning=computed(()=>d.value?.usage.stop || d.value?.blocked || d.value?.execution?.blocked_actions?.[0]?.reason)
const showRecord=computed(()=>!['events','settings','market','journal','quotes'].includes(tab.value))
let epoch=0, timer:number|undefined
async function select(runId:number) {
  const seq=++epoch
  id.value=runId;busy.value=true;error.value='';d.value=undefined
  try{const record=await api.researchRun(runId);if(seq===epoch)d.value=record}
  catch(e){if(seq===epoch)error.value=(e as Error).message}
  finally{if(seq===epoch)busy.value=false}
}
async function reload(runId:number){if(runId===id.value)await select(runId)}
async function load(older=false){
  const seq=++epoch
  busy.value=true;error.value=''
  try{
    const result=await api.research(older?desk.value?.before??undefined:undefined)
    if(seq!==epoch)return
    if(older) result.runs=[...(desk.value?.runs??[]),...result.runs]
    desk.value=result
    if(!older && result.runs.length)await select(result.runs[0].run_id)
    if(!result.runs.length)d.value=undefined
  }catch(e){if(seq===epoch)error.value=(e as Error).message}
  finally{if(seq===epoch)busy.value=false}
}
function refresh(){if(tab.value==='events')void feed.value?.refresh();else void load()}
onMounted(()=>{
  void load()
  timer=window.setInterval(async()=>{
    if(!desk.value || document.hidden||busy.value)return
    try{const live=await api.live()
      const finished=desk.value.live.length && !live.length
      desk.value.live=live
      if(finished && tab.value==='agents')void load()
    }catch{ /* A manual reload displays network errors. */ }
  },6000)
})
onUnmounted(()=>{epoch++;window.clearInterval(timer)})
</script>
<style src="../styles/research.css"></style>
