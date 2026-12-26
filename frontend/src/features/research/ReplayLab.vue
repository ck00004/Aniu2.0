<template>
  <section class="rd-surface">
    <div class="rd-row"><h2>影子研究</h2><span class="rd-tag">无交易权限</span></div>
    <p>使用所选任务的研究快照，独立评估另一种策略。不会读取后续委托结果或写入自选。每次运行会把快照交给已配置的模型服务，产生额外调用。</p>
    <form v-if="record.options.collaborate" class="rd-row" @submit.prevent="run">
      <input v-model.trim="model" aria-label="影子模型" maxlength="128" placeholder="模型名，可留空沿用当前设置" />
      <input class="rd-grow" v-model.trim="strategy" required minlength="2" maxlength="2000" aria-label="对照策略" placeholder="输入对照策略，例如仅考察可验证的新增政策消息" />
      <label v-if="record.snapshot.memory?.some(m => !m.trust_level || m.trust_level === 'L3')">
        <input v-model="compareMemory" type="checkbox" /> 同快照对照 L3 未验证记忆（两次模型调用，共用预算）
      </label>
      <button class="control" :disabled="pending">{{ pending?'正在评估…':'运行影子研究' }}</button>
    </form>
    <p v-else class="rd-warn">这轮未启用协作，没有完整的研究快照。请在配置中启用后选择新任务。</p>
    <p v-if="error" role="alert">{{error}}</p>
    <div v-for="s in record.shadows" :key="s.id" class="rd-observation">
      <strong>{{s.model}} · {{s.strategy}}</strong>
      <small>{{formatTime(s.created_at)}}　{{s.result.usage.tokens}} Token</small>
      <p>{{s.result.summary}}</p>
      <template v-if="s.result.memory_comparison">
        <p>同快照对照 · 移除 {{s.result.memory_comparison.unverified}} 条未验证记忆 · 报价
          {{s.result.memory_comparison.quotes}} / {{s.result.memory_comparison.requested ?? '未知'}} ·
          {{s.result.memory_comparison.evidence_complete ? '行情覆盖完整' : '证据有缺口'}} ·
          {{s.result.memory_comparison.empty_account == null ? '仓位未知' : (s.result.memory_comparison.empty_account ? '空仓' : '有持仓')}}</p>
        <p>仅保留复核记忆的结论　{{s.result.memory_comparison.without_l3.summary}}</p>
        <p v-for="change in s.result.memory_comparison.changes" :key="change.symbol">
          {{change.symbol}}　含 L3 时{{change.with_l3 ?? '未提及'}}，去除 L3 后{{change.without_l3 ?? '未提及'}}
        </p>
        <p v-if="!s.result.memory_comparison.changes.length">未观察到标的方向差异。</p>
        <details><summary>对照组风险和反例</summary>
          <p>{{s.result.memory_comparison.without_l3.risks.join(' · ')}}</p>
          <p v-for="idea in s.result.memory_comparison.without_l3.ideas" :key="idea.symbol">{{idea.symbol}}　{{idea.reason}}　失效条件为{{idea.invalidate}}</p>
        </details>
        <small>两次输出也可能受模型随机性影响，不能据此推断收益或自动升级记忆等级。</small>
      </template>
      <p class="rd-warn">{{s.result.risks.join(' · ')}}</p>
      <p v-for="idea in s.result.ideas" :key="idea.symbol">{{idea.symbol}} / {{idea.stance}}　{{idea.reason}}　失效条件为{{idea.invalidate}}</p>
    </div>
  </section>
  <section class="rd-surface">
    <div class="rd-row"><h2>行情回放</h2><span class="rd-muted">CSV 只在本机读取</span></div>
    <p>基准时刻之后第一条有成交量的记录作为观察起点，下一自然日或之后的第一条有效记录作为模拟退出点。仅用于单标的做多情景估算，未模拟涨跌停排队和部分成交。</p>
    <details><summary>查看 CSV 格式</summary><pre>symbol,time,price,volume,benchmark
600001,2026-12-22 10:00:00,20.50,300,3200</pre>
      <p>依次为六位股票代码、上海时间、价格、成交量、可选的同期指数点位。5、15、30 分钟观测允许向后偏移 60 秒，跨午休或缺数显示横线。</p>
    </details>
    <div class="rd-row rd-controls">
      <label>行情文件 <input type="file" accept=".csv" @change="read" /></label>
      <label>标的 <select v-model="symbol"><option v-for="s in codes" :key="s">{{s}}</option></select></label>
      <label>基准时刻 <select v-model="anchor"><option value="snapshot">研究快照</option><option v-for="e in events" :key="e.id" :value="String(e.id)">E{{e.id}} · {{e.time}}</option></select></label>
      <label>单边费率与滑点（bp） <input type="number" min="0" max="500" step="0.1" v-model.number="cost" /></label>
    </div>
    <p v-if="problem || result?.error" class="rd-warn">{{problem || result?.error}}</p>
    <template v-if="result?.data">
      <div class="rd-stats">
        <div v-for="point in result.data.reaction" :key="point.min">{{point.min}} 分钟涨跌
          <b>{{percent(point.move,true)}}</b><small>相对指数 {{percent(point.excess,true)}}</small>
        </div>
        <div>模拟净收益率<b>{{percent(result.data.net,true)}}</b><small>区间最大回撤 {{percent(result.data.drawdown)}}</small></div>
      </div>
      <p>起点 {{formatTime(new Date(result.data.entry.ms).toISOString())}} · {{result.data.entry.price}}
        <template v-if="result.data.exit">　退出 {{formatTime(new Date(result.data.exit.ms).toISOString())}} · {{result.data.exit.price}}</template>
        <template v-else>　缺少后续交易日数据，暂不计算净收益。</template>
      </p>
    </template>
  </section>
</template>
<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '@/services/api'
import { formatTime } from '@/utils/formatters'
import { percent } from '@/components/overview/portfolio'
import { parseBars, replay, type Bar } from './replay'
import type { RecordDetail } from './types'
const props=defineProps<{record:RecordDetail}>()
const emit=defineEmits<{reload:[id:number]}>()
const compareMemory=ref(false)
const model=ref(''), strategy=ref(''), pending=ref(false), error=ref('')
const bars=ref<Bar[]>([]),cost=ref(10), symbol=ref(''),problem=ref(''),anchor=ref('snapshot')
const codes=computed(()=>[...new Set(bars.value.map(b=>b.symbol))])
const events=computed(()=>props.record.snapshot.feeds?.flatMap(f=>f.events).filter(e=>/^\d\d:\d\d:\d\d$/.test(e.time))??[])
const result=computed(()=>{
  if(!bars.value.length) return
  const event=events.value.find(e=>String(e.id)===anchor.value)
  const base=props.record.snapshot.as_of??''
  const time=event ? base.slice(0,10)+'T'+event.time+'+08:00':base
  try { return {data:replay(bars.value,symbol.value,time,cost.value)} }
  catch(e) { return {error:(e as Error).message} }
})
async function read(e:Event){
  const file=(e.target as HTMLInputElement).files?.[0]
  if(!file) return
  problem.value=''
  bars.value=[]
  try{
    if(file.size>5000000) throw new Error('文件不能超过 5 MB')
    bars.value=parseBars(await file.text())
    symbol.value=codes.value[0]||''
  }catch(e){problem.value=(e as Error).message}
}
async function run(){
  pending.value=true
  error.value=''
  const id=props.record.run_id
  try{await api.shadow(id,model.value,strategy.value,compareMemory.value);emit('reload',id)}
  catch(e){error.value=(e as Error).message}
  finally{pending.value=false}
}
</script>
