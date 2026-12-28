<template>
  <section v-if="s" class="rd-surface mx-news" aria-label="妙想新闻检索">
    <div class="rd-row">
      <h2>妙想新闻检索</h2>
      <span :class="usage.mx_news_verified===false?'rd-warn':'rd-tag'">新闻必需项 · {{s.gate}}</span>
      <small v-if="s.local">本地处理 {{s.local}} 次</small>
      <small class="rd-right">摘录估算节省 {{s.saved.toLocaleString()}} Token</small>
    </div>
    <div class="totals">
      <div>请求 / HTTP 成功 / 业务成功<b>{{s.requests??'—'}} / {{s.http??'—'}} / {{s.business??'—'}}</b></div>
      <div>原始 / 可用 / 送达模型<b>{{s.received??'—'}} / {{s.valid??'—'}} / {{s.shown}}</b></div>
      <div>可用占比{{s.partial?'（已知部分）':''}}<b>{{s.coverage==null?'—':s.coverage.toFixed(1)+'%'}}</b></div>
    </div>
    <p v-if="s.partial" class="rd-warn">部分响应无法确定原始条数，未计入可用占比。</p>
    <details :open="usage.mx_news?.some(r=>r.status!=='SUCCESS')">
      <summary>逐次核对 · {{usage.mx_news?.length}} 次工具调用</summary>
      <div class="scroll">
        <table>
          <thead><tr><th>序号</th><th>HTTP / 业务</th><th>解析状态</th><th>原始 / 可用 / 送达</th><th>重复 / 无效 / 省略</th></tr></thead>
          <tbody><tr v-for="r in usage.mx_news" :key="r.n">
            <td>#{{r.n}}</td>
            <td v-if="r.mode==='replay'">本地重解析</td>
            <td v-else-if="r.sent===false">本地拦截</td>
            <td v-else>{{r.http??'—'}} / {{r.business==null?'—':r.business?'成功':'失败'}}</td>
            <td :class="{'rd-warn':r.status!=='SUCCESS'}">{{descriptions[r.status]??r.status}}<small>{{r.status}}</small></td>
            <td>{{r.received??'—'}} / {{r.received==null?'—':r.valid}} / {{r.shown}}</td>
            <td>{{r.received==null?'—':[r.duplicates,r.invalid,r.omitted].join(' / ')}}</td>
          </tr></tbody>
        </table>
      </div>
    </details>
    <small>可用占比按已知原始记录计算。每次检索只计成功请求中送达最多的一轮。失败、本地拦截和重解析不计节省，金十和财联社另计。</small>
  </section>
</template>

<script setup lang="ts">
import {computed} from 'vue'
import {descriptions,mxSummary} from './mxNews'
import type {Usage} from './types'
const props=defineProps<{usage:Usage}>()
const s=computed(()=>mxSummary(props.usage))
</script>

<style scoped>
.mx-news { min-width:0; font-variant-numeric:tabular-nums }
.totals { display:flex; flex-wrap:wrap; gap:16px; margin:18px 0 }
.totals > div { flex:1 1 170px; color:var(--dim); font-size:13px }
.totals b { display:block; font-size:23px; color:var(--text); margin-top:5px }
.scroll { overflow-x:auto; white-space:nowrap }
td small { display:block }
.mx-news > small { display:block; line-height:1.7; margin-top:10px }
</style>
