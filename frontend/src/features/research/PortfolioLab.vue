<template>
  <div v-if="error" role="alert">{{error}}</div>
  <section class="rd-surface">
    <div class="rd-row"><h2>对照组</h2><span class="rd-tag">独立虚拟资金</span>
      <button v-if="record.options.collaborate" class="control rd-right" :disabled="busy" @click="compare">运行已配置的对照组</button></div>
    <p>对照组使用本轮冻结快照。点击运行会调用配置的模型服务并产生额外费用。勾选已有意见可直接回测，无需重新调用模型。</p>
    <div class="rd-options">
      <label class="rd-check"><input type="checkbox" checked disabled/>主计划 · {{record.model}}</label>
      <label v-for="s in record.shadows" :key="s.id" class="rd-check"><input type="checkbox" v-model="selected" :value="s.id" :disabled="selected.length>=6&&!selected.includes(s.id)"/>
        <span>#{{s.id}} · {{s.model}}<small>{{s.strategy}}</small></span></label>
    </div>
  </section>
  <form class="rd-surface" @submit.prevent="run">
    <div class="rd-row"><h2>组合回测</h2>
      <button type="button" class="control rd-right" :disabled="busy" @click="history('gotdx')">读取 gotdx 分钟线</button>
      <button type="button" class="control" :disabled="busy" @click="history('mx')">查询妙想分钟行情</button>
      <label class="control">选择 CSV<input hidden type="file" accept=".csv" @change="read"/></label>
      <button class="button primary" :disabled="busy||!csvText||(gaps.length>0&&!acceptGaps)">{{busy?'处理中…':'开始回测'}}</button>
    </div>
    <p>查询只向所选数据源发送本轮最多 12 个代码及日期区间。gotdx 使用未复权 1 分钟线，妙想查询可能仅返回日线。开始回测时将行情提交至当前 Aniu 后端，只保存参数、文件摘要和结果。</p>
    <p v-if="source" class="rd-tag">{{source}} · {{csvText.trim().split('\n').length-1}} 行</p>
    <details v-if="gaps.length" class="rd-warn"><summary>已收盘分钟线有 {{gaps.length}} 处缺口，按标的和交易日列出</summary>
      <p>盘中只核对截至行情快照时间应收盘的分钟线，午休不计入。收盘后按全天 240 条核对。</p>
      <ul><li v-for="gap in gaps" :key="gap">{{gap}}</li></ul>
    </details>
    <label v-if="gaps.length" class="rd-check"><input type="checkbox" v-model="acceptGaps">已核对缺口，按可见行情估算</label>
    <div class="rd-inputs"><label v-for="x in inputs" :key="x.key">{{x.name}}
      <input type="number" v-model.number="cfg[x.key]" required :min="x.min" :max="x.max" :step="x.step" /></label></div>
    <details><summary>撮合规则、行情格式及补充日历</summary>
      <p>各组以空仓开始。主计划只模拟未被拦截的买入草案，影子组按看多买入，看空或失效卖出。可接续后续研究记录，在决策时间之后按相同模型和策略匹配对照组。按后续首个有行情的交易日买入，达到持有期后尝试卖出。可用后续卖出草案提前退出。无仓位、当日买入和撤单草案不会产生卖出成交。按时间、证券代码排序，共享组内资金。停牌不成交，封涨停不买、封跌停不卖，同一日允许分次成交，买单余量当日失效。</p>
      <pre>symbol,time,price,volume,benchmark,locked
600001,2026-01-05 10:00:00,10,2000,3200,up
600001,2026-01-06 10:00:00,11,3000,3210,</pre>
      <p>使用上海时间和单段成交股数，最多 50,000 行。后两列可省略。locked 可填 up、down、halt 或留空。未提供封板标记时按普通行情估算。仅在内置日历没有对应月份时采用下列交易日。</p>
      <input v-model="extraDays" class="days" placeholder="补充交易日，用逗号分隔，如 2025-01-02,2025-01-03"/>
    </details>
  </form>
  <section v-if="result" class="rd-surface">
    <div class="rd-row"><h2>收益曲线</h2>
      <select class="rd-right" aria-label="实验记录" v-model="selectedId">
        <option v-for="r in records" :key="r.id" :value="r.id">实验 #{{r.id}} · {{r.bars}} 条行情 · {{r.fingerprint.slice(0,8)}}</option>
      </select>
    </div>
    <p>起点 {{result.start}}　初始资金 {{money(result.settings.cash)}}　持有 {{result.settings.hold}} 个观测交易日　费用及滑点 {{result.settings.fee+result.settings.slippage}} bp　参与率 {{percent(result.settings.participation)}}</p>
    <small>接续任务 {{result.following_runs?.join("、")||"无"}}。曲线按起始资金归一化，虚线为 0%。未平仓部分按最后可见价格估值。过往快照的对照属于事后研究。</small>
    <svg class="lab-chart" viewBox="0 0 920 208" role="img" aria-label="各虚拟组合累计收益率">
      <line x1="70" x2="916" :y1="y(0)" :y2="y(0)" stroke="#6e7b8d" stroke-dasharray="5,4"/>
      <text x="1" y="20">{{percent(scale)}}</text><text x="1" y="199">{{percent(-scale)}}</text>
      <polyline v-for="(t,i) in result.trials" :key="i" fill="none" :stroke="colors[i]" stroke-width="2.4" :points="points(t)" />
    </svg>
    <table><thead><tr><th>试验组</th><th>收益率</th><th>最大回撤</th><th>平仓胜率</th><th>盈亏比</th><th>成交 / 日</th><th>持有日</th><th>成本</th><th>研究耗时</th></tr></thead>
      <tbody><tr v-for="(t,i) in result.trials" :key="i"><td :style="{color:colors[i]}">{{t.name}}</td>
        <td :class="tone(t.net)">{{percent(t.net,true)}}</td><td>{{percent(t.drawdown)}}</td><td>{{percent(t.win_rate)}}</td>
        <td>{{t.payoff?.toFixed(2)??'—'}}</td><td>{{t.frequency.toFixed(2)}}</td><td>{{t.avg_days?.toFixed(1)??'—'}}</td><td>{{money(t.cost)}}</td><td>{{t.latency_ms!=null?t.latency_ms+' ms':'—'}}</td>
      </tr></tbody>
    </table>
    <details v-for="(t,i) in result.trials" :key="i"><summary>{{t.name}} · {{t.rounds}} 轮 · {{t.orders}} 笔成交 · 期末权益 {{money(t.end)}} · 现金 {{money(t.cash)}}</summary>
      <p>{{t.strategy}}　{{t.tokens??'—'}} Token</p>
      <div class="rd-refs"><span v-for="(v,k) in t.reasons" :key="k">{{k}} × {{v}}</span><span v-for="(v,k) in t.holdings" :key="k">持仓 {{k}} · {{v}} 股</span></div>
      <small>最多展示前 250 笔</small>
      <table v-if="t.fills.length"><thead><tr><th>时间</th><th>证券</th><th>方向</th><th>数量</th><th>价格</th><th>剩余资金</th></tr></thead><tbody>
        <tr v-for="(f,j) in t.fills" :key="j"><td>{{formatTime(f.time)}}</td><td>{{f.symbol}}</td><td>{{f.action==='BUY'?'买入':'卖出'}}</td><td>{{f.qty}}</td><td>{{f.price}}</td><td>{{money(f.cash)}}</td></tr>
      </tbody></table>
    </details>
  </section>
  <section class="rd-surface" v-if="result?.observations.length">
    <h2>候选与卖出计划的后续表现</h2>
    <p>按决策后第一条有效价格计算涨跌幅和相对指数变动。已拦截、未采纳和卖出计划的后续表现均不计入实际收益。</p>
    <table><thead><tr><th>标的</th><th>类别</th><th>5 分钟 / 超额</th><th>15 分钟 / 超额</th><th>30 分钟 / 超额</th><th>最高</th><th>最低</th><th>回撤</th></tr></thead>
      <tbody><tr v-for="r in result.observations" :key="r.symbol+r.kind"><td>{{r.symbol}}</td><td>{{r.kind}}</td>
        <td v-for="m in r.reactions" :key="m.minutes">{{percent(m.move,true)}} / {{percent(m.excess,true)}}</td><td>{{percent(r.best,true)}}</td><td>{{percent(r.worst,true)}}</td><td>{{percent(r.drawdown)}}</td></tr></tbody></table>
  </section>
</template>
<script setup lang="ts">
import {ref,computed,onMounted} from 'vue'
import {api} from '@/services/api'
import {money,tone,percent} from '@/components/overview/portfolio'
import {formatTime} from '@/utils/formatters'
import type {RecordDetail,Simulation,Trial} from './types'
const props=defineProps<{record:RecordDetail}>()
const emit=defineEmits<{reload:[id:number]}>()
const id=props.record.run_id
const selected=ref(props.record.shadows.slice(0,3).map(s=>s.id)),records=ref<Simulation[]>([]),selectedId=ref(0)
const busy=ref(false),error=ref(''),csvText=ref(''),source=ref(''),extraDays=ref('')
const cfg=ref({cash:100000,fee:3,slippage:2,participation:.1,hold:1,lot:100,shadow_qty:100,following:0})
const inputs=[
  {key:'cash',name:'初始资金（元）',min:1,max:1e10,step:.01},{key:'fee',name:'单边费用（bp）',min:0,max:500,step:.1},
  {key:'slippage',name:'单边滑点（bp）',min:0,max:500,step:.1},{key:'participation',name:'最大成交参与率（0–1）',min:.001,max:1,step:.001},
  {key:'hold',name:'持有交易日',min:1,max:120,step:1},{key:'lot',name:'每手股数',min:1,max:1000,step:1},
  {key:'following',name:'接续轮数（0–30）',min:0,max:30,step:1},
  {key:'shadow_qty',name:'影子单标的股数',min:1,max:1000000,step:1}
] as const
const colors=['#4dd5ac','#87b4ff','#f7bb6e','#bfa6ff','#f99699','#79d9e2','#e4ef91']
const result=computed(()=>records.value.find(r=>r.id===selectedId.value))
const scale=computed(()=>{
  const r=result.value
  return r?Math.max(.005,...r.trials.flatMap(t=>t.curve.map(p=>Math.abs(p.value/r.settings.cash-1)))):.005
})
function y(v:number){return 104-90*v/scale.value}
function points(t:Trial){
  const initial=result.value!.settings.cash
  return '70,104 '+t.curve.map((p,i)=>[70+846*(i+1)/t.curve.length,y(p.value/initial-1)].join(',')).join(' ')
}
async function perform(fn:()=>Promise<void>){
  if(busy.value)return
  try{busy.value=true;error.value='';await fn()}catch(e){error.value=String(e)}finally{busy.value=false}
}
const gaps=ref<string[]>([]),acceptGaps=ref(false)
function resetInput(){csvText.value='';source.value='';gaps.value=[];acceptGaps.value=false}
function read(e:Event){
  const input=e.target as HTMLInputElement,f=input.files?.[0];input.value=''
  if(!f)return
  void perform(async()=>{resetInput();if(f.size>5000000)throw Error('行情文件不能超过 5 MB');csvText.value=await f.text();source.value=f.name})
}
function history(provider:'gotdx'|'mx'){return perform(async()=>{
  resetInput()
  const result=await api.historical(id,provider)
  csvText.value=result.csv_text;gaps.value=result.gaps??[];source.value=provider==='gotdx'?'gotdx · 未复权分钟线':'妙想分钟行情'
})}
function run(){return perform(async()=>{
  if(!csvText.value || (gaps.value.length&&!acceptGaps.value))return
  const res=await api.simulate(id,{...cfg.value,csv_text:csvText.value,shadow_ids:selected.value,sessions:extraDays.value.split(/[,，\s]+/).filter(Boolean)})
  records.value=[res,...records.value].slice(0,5);selectedId.value=res.id
})}
function compare(){return perform(async()=>{
  const responses=await api.compareVariants(id)
  const failures=responses.filter(r=>!r.ok)
  if(failures.length){throw Error(failures.length+' 个对照组未通过校验。已完成的组已保存，请刷新查看。')}
  emit('reload',id)
})}
onMounted(()=>perform(async()=>{records.value=await api.simulations(id);selectedId.value=records.value[0]?.id??0}))
</script>
<style scoped>
.lab-chart{width:100%;height:210px;margin:20px 0;background:linear-gradient(#15222c55,#14202b1c);border-radius:10px}
.lab-chart text{font-size:12px;fill:var(--dim)}.days{width:100%}
</style>
