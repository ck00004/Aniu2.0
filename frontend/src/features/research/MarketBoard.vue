<template>
  <section class="rd-surface">
    <div class="rd-row">
      <h2>{{saved?'自选行情快照':'行情与集合竞价'}}</h2>
      <span class="rd-tag">gotdx · 只读</span>
      <small class="rd-right" v-if="report?.as_of">采集于 {{report.as_of.replace('T',' ').slice(0,19)}}</small>
    </div>
    <form v-if="!saved" class="rd-row lookup" @submit.prevent="lookup">
      <input aria-label="股票代码" placeholder="输入六位代码，使用逗号分隔，最多 40 只" v-model.trim="query" required/>
      <button class="button primary" :disabled="busy">{{busy?'读取中…':'查询行情与竞价'}}</button>
    </form>
    <p v-if="error" role="alert">{{error}}</p>
    <p v-if="!saved" class="rd-muted">查询只发给后端配置的行情网关。分析任务会另外读取全部自选，按每批 40 只核对覆盖。</p>
    <template v-if="report">
      <div class="rd-refs">
        <span>行情覆盖　{{report.quotes.length}} / {{report.total??'未知'}}</span>
        <span v-if="report.auction_requested">有竞价参考　{{report.quotes.filter(q=>q.auction?.state==='indicative').length+(report.auction_only?.length??0)}} 只</span>
        <span v-for="(ix,code) in report.indices" :key="code">{{indexName[String(code)]}}　{{ix.price.toFixed(2)}}　{{percent(ix.price/ix.prev_close-1,true)}}</span>
      </div>
      <p v-for="msg in report.issues" :key="msg" class="rd-warn">{{msg}}</p>
      <p v-if="report.missing.length" class="rd-warn">行情缺失或过期　{{report.missing.join('、')}}</p>
      <p v-if="report.auction_missing.length" class="rd-warn">竞价未确认　{{report.auction_missing.join('、')}}</p>
      <p v-for="row in report.auction_only" :key="row.symbol">仅竞价参考　{{row.symbol}}　{{row.auction?.time}}　{{row.auction?.price}} 元 · 常规行情未确认</p>
      <div class="quotes" v-if="report.quotes.length">
        <table>
          <thead><tr><th>证券</th><th>行情时间</th><th>昨收</th><th>现价</th><th>涨跌幅</th><th>竞价时间</th><th>参考价</th><th>较 09:20 前</th><th>已匹配</th><th>未匹配</th><th>未匹配侧</th></tr></thead>
          <tbody><tr v-for="q in report.quotes" :key="q.symbol">
            <td>{{q.symbol}}</td><td>{{q.clock.slice(0,8)}}</td><td>{{q.prev_close.toFixed(2)}}</td><td>{{q.price?.toFixed(2)??'—'}}</td>
            <td>{{q.price?percent(q.price/q.prev_close-1,true):'—'}}</td>
            <td>{{q.auction?.time??states[q.auction?.state??'']??'—'}}</td><td>{{q.auction?.price?.toFixed(2)??'—'}}</td>
            <td>{{percent(q.auction?.after_0920_change??null,true)}}</td>
            <td>{{q.auction?.matched?.toLocaleString()??'—'}}</td><td>{{q.auction?.unmatched?.toLocaleString()??'—'}}</td><td>{{q.auction?.side??'—'}}</td>
          </tr></tbody>
        </table>
      </div>
    </template>
    <p class="rd-muted">竞价快照仅供参考。协议只返回时分秒，服务器日期用于辅助核验。数量按原始单位显示，不累计各时点匹配量。09:30 前不以昨收代替现价。</p>
  </section>
</template>
<script setup lang="ts">
import {computed,ref} from 'vue'
import {api} from '@/services/api'
import {percent} from '@/components/overview/portfolio'
import type {MarketReport} from './types'
const props=defineProps<{saved?:MarketReport}>()
const states:Record<string,string>={invalid:'异常',unavailable:'无数据',upstream:'上游不可用',timeout:'超时',truncated:'截断',stale:'过期'}
const indexName:Record<string,string>={'000001':'上证','399001':'深成','399006':'创业板'}
const query=ref(''),error=ref(''),busy=ref(false),live=ref<MarketReport>()
const report=computed(()=>props.saved??live.value)
async function lookup(){
  if(busy.value)return
  error.value='';live.value=undefined
  const codes=[...new Set(query.value.split(/[,，、\s]+/).filter(Boolean))]
  if(!codes.length||codes.length>40||codes.some(c=>!/^\d{6}$/.test(c))){error.value='请输入 1 至 40 个六位证券代码';return}
  try{busy.value=true;live.value=await api.marketLookup(codes)}
  catch(e){error.value=String(e)}
  finally{busy.value=false}
}
</script>
<style scoped>
.lookup{margin:18px 0}
.lookup input{flex:1;min-width:260px}
.quotes{overflow:auto;max-height:480px}
.quotes table{font-variant-numeric:tabular-nums;white-space:nowrap}
</style>
