<template>
  <section class="rd-surface">
    <div class="rd-row"><h2>市场情绪周期</h2><span class="rd-muted">按上海日期保留每日最后一次观察</span>
      <button class="control rd-right" :disabled="fetching" @click="collect">{{fetching?'正在查询…':'读取妙想情绪指标'}}</button>
      <label class="control">导入 JSON<input hidden type="file" accept=".json" @change="upload"></label>
    </div>
    <p v-if="error" role="alert">{{error}}</p>
    <p class="rd-muted">在线采集使用一次全 A 查询和三次选股。高位池取上个交易日至少两连板的股票，跌幅达到 5% 记为负反馈。</p>
    <article v-if="preview" class="rd-observation">
      <div class="rd-row"><b>{{preview.as_of.replace('T',' ').slice(0,19)}} · {{preview.ready?'采集完整':'暂不入库'}}</b>
        <button class="control rd-right" :disabled="fetching||!preview.ready" @click="save">保存本次观测</button></div>
      <div class="rd-refs"><span v-for="(name,key) in fields" :key="key">{{name}}　{{preview.values[key]??'缺失'}}</span></div>
      <p class="rd-warn" v-for="issue in preview.issues" :key="issue">{{issue}}</p>
    </article>
    <template v-if="latest">
      <div class="rd-stats">
        <div>情绪得分<b>{{latest.score}} · {{latest.phase}}</b>有效权重 {{latest.coverage}}%</div>
        <div>上涨占比<b>{{percent(latest.breadth)}}</b>高位负反馈 {{percent(latest.negative)}}</div>
        <div>主线连续观测<b>{{latest.leader||'暂无'}} · {{latest.streak}}</b>风格 {{latest.style||'未知'}}</div>
        <div>主线净流入（亿）<b>{{latest.inflow??'—'}}</b>成交额 {{latest.turnover??'—'}} 亿</div>
      </div>
      <div class="rd-bars"><span v-for="r in [...history.rows].reverse()" :key="r.as_of" :style="{height:Math.max(r.score,1)+'%'}" :title="r.as_of+' · '+r.phase+' '+r.score"></span></div>
      <table><thead><tr><th>时点</th><th>情绪</th><th>得分</th><th>连板高度</th><th>晋级率</th><th>炸板率</th><th>高位负反馈</th><th>主线</th></tr></thead>
        <tbody><tr v-for="r in history.rows" :key="r.as_of"><td>{{r.as_of.slice(0,16).replace('T',' ')}}</td><td>{{r.phase}}</td><td>{{r.score}}</td><td>{{r.height}}</td><td>{{percent(r.promotion)}}</td><td>{{percent(r.broken_rate)}}</td><td>{{percent(r.negative)}}</td><td>{{r.leader}}</td></tr></tbody></table>
    </template>
    <div v-else class="rd-empty">导入含时区的市场统计记录，查看历史情绪变化。单轮实时报价计算的读数保存在对应的策略研究快照。</div>
    <details><summary>导入格式与指标说明</summary>
      <p>按下方字段提供 JSON 数组。时间不能晚于当前时刻。同秒数据不能覆盖。晋级率使用上一个交易日涨停池，高位负反馈使用自定义高位股池，统计口径需保持一致。</p>
      <pre>{{example}}</pre>
      <p>上涨占比、涨停占比、晋级率、封板率、高位股抗跌比例和连板高度的权重分别为 35、15、20、10、10、10。权重不足 80 时不判定周期。评分为研究规则，未经收益有效性验证。</p>
    </details>
  </section>
  <section v-if="history.validation.length" class="rd-surface"><h2>下一观测日指数表现</h2>
    <table><thead><tr><th>情绪阶段</th><th>配对样本</th><th>平均变动</th><th>上涨比例</th></tr></thead>
      <tbody><tr v-for="v in history.validation" :key="v.phase"><td>{{v.phase}}</td><td>{{v.count}}</td><td>{{percent(v.mean)}}</td><td>{{percent(v.positive)}}</td></tr></tbody></table>
  </section>
</template>
<script setup lang="ts">
import {ref,computed,onMounted} from 'vue'
import {api} from '@/services/api'
import {percent} from '@/components/overview/portfolio'
import type {RegimeHistory,ObservationPreview} from './types'
const fields={up:'上涨',down:'下跌',limit_up:'涨停',limit_down:'跌停',broken:'炸板',height:'连板高度',eligible:'昨日涨停',promoted:'晋级',high_count:'高位股',high_loss:'高位大跌'}
const preview=ref<ObservationPreview>(),fetching=ref(false)
async function collect(){
  fetching.value=true;preview.value=undefined;error.value=''
  try{preview.value=await api.breadthPreview()}catch(e){error.value=String(e)}finally{fetching.value=false}
}
async function save(){
  if(!preview.value?.ready)return
  fetching.value=true
  try{
    await load([{...preview.value.values,as_of:preview.value.as_of}])
    if(!error.value)preview.value=undefined
  }finally{fetching.value=false}
}
const history=ref<RegimeHistory>({rows:[],validation:[]}), error=ref('')
const latest=computed(()=>history.value.rows[0])
const example=JSON.stringify([{as_of:'2025-01-02T15:00:00+08:00',up:2500,down:2200,limit_up:48,limit_down:9,broken:12,height:5,eligible:50,promoted:15,high_loss:2,high_count:12,leader:'示例行业',turnover:12000,inflow:1.2,small_return:.01,large_return:.005,index_close:3200}],null,2)
async function load(data?:unknown[]) {
  try{error.value='';history.value=await api.breadth(data)}catch(e){error.value=String(e)}
}
onMounted(()=>load())
async function upload(e:Event){
  const field=e.target as HTMLInputElement, f=field.files?.[0]
  if(!f)return
  field.value=''
  try{
    if(f.size>2000000)throw Error('文件不能超过 2 MB')
    const data=JSON.parse(await f.text())
    if(!Array.isArray(data))throw Error('需要 JSON 数组')
    await load(data)
  }catch(e){error.value=String(e)}
}
</script>
<style scoped>
.rd-bars{height:100px;display:flex;align-items:end;gap:4px;border-bottom:1px solid var(--line);margin:24px 0}
.rd-bars span{flex:1;max-width:38px;background:var(--accent);opacity:.76;border-radius:3px 3px 0 0}
.rd-bars span:hover{opacity:1}
</style>
