<template>
  <section class="rd-surface">
    <form class="rd-row" @submit.prevent="load">
      <h2>成交配对与净收益估算</h2>
      <label class="rd-right">单边费用 bp <input type="number" v-model.number="fee" min="0" max="500" step="0.1" required /></label>
      <label>单边滑点 bp <input type="number" v-model.number="slip" min="0" max="500" step="0.1" required /></label>
      <button class="control" :disabled="busy">计算</button>
    </form>
    <p v-if="error" role="alert">{{error}}</p>
    <template v-if="data">
      <p class="rd-muted">最近 {{data.window}} 轮。仅使用终态委托的累计成交均价，按先进先出配对。按买入时环境分组，模型、角色与资讯关联不代表因果贡献。费用及额外滑点共 {{applied}} bp，来自本次输入。</p>
      <div class="rd-stats"><div>配对样本<b>{{data.stats.count}}</b></div><div>估算净盈亏<b>{{money(data.stats.gross,true)}}</b></div><div>胜率<b>{{percent(data.stats.win_rate)}}</b></div><div>平均盈亏比<b>{{data.stats.payoff?.toFixed(2)??'—'}}</b></div></div>
      <div class="rd-row">
        <button v-for="(name,key) in dims" :key="key" class="rd-filter" :aria-pressed="dimension===key" @click="dimension=key">{{name}}</button>
      </div>
      <table v-if="rows.length"><thead><tr><th>分组</th><th>样本</th><th>净盈亏</th><th>胜率</th><th>盈亏比</th></tr></thead>
        <tbody><tr v-for="r in rows" :key="r.key"><td>{{r.key}}</td><td>{{r.count}}</td><td :class="tone(r.gross)">{{money(r.gross,true)}}</td><td>{{percent(r.win_rate)}}</td><td>{{r.payoff?.toFixed(2)??'—'}}</td></tr></tbody></table>
      <div v-else class="rd-empty">暂无可配对成交。买卖两端均需保留计划、意图和成交快照。</div>
      <p v-if="data.excluded.length" class="rd-warn">证据不足或冲突，已排除 {{data.excluded.join('、')}}</p>
    </template>
  </section>
  <section v-if="data?.samples.length" class="rd-surface">
    <h2>已实现成交明细</h2>
    <table><thead><tr><th>证券</th><th>计划</th><th>买入 / 卖出</th><th>股数</th><th>持有天数</th><th>毛盈亏</th><th>成本</th><th>净盈亏</th></tr></thead>
      <tbody><tr v-for="r in data.samples" :key="r.buy+'-'+r.sell"><td>{{r.symbol}}</td><td>{{r.buy}} → {{r.sell}}</td><td>{{r.entry}} / {{r.exit}}</td><td>{{r.qty}}</td><td>{{r.days}}</td><td>{{money(r.gross,true)}}</td><td>{{money(r.cost)}}</td><td>{{money(r.profit,true)}}</td></tr></tbody></table>
  </section>
  <section v-if="data?.candidates.length" class="rd-surface"><h2>被拦截与未采纳的候选</h2>
    <p v-for="(x,i) in data.candidates" :key="i">#{{x.run}}　{{x.symbol}}　<span class="rd-tag">{{x.kind}}</span>　{{x.reason}}</p>
  </section>
</template>
<script setup lang="ts">
import {computed,onMounted,ref} from 'vue'
import {api} from '@/services/api'
import {money,tone,percent} from '@/components/overview/portfolio'
import type {Journal} from './types'
const dims={strategy:'任务',profile:'策略版本',model:'模型',prompt:'提示词',industry:'行业',time:'时段',source:'资讯',roles:'研究角色',regime:'市场'}
const dimension=ref('strategy'),data=ref<Journal>(),fee=ref(0),slip=ref(0),applied=ref(0),busy=ref(false),error=ref('')
const rows=computed(()=>data.value?.groups.filter(r=>r.dimension===dimension.value)??[])
async function load(){
  const a=fee.value,b=slip.value
  try{busy.value=true;error.value='';data.value=await api.journal(a,b);applied.value=a+b}
  catch(e){error.value=String(e)}finally{busy.value=false}
}
onMounted(load)
</script>
<style scoped>input{width:74px}</style>
