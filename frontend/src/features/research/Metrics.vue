<template>
  <NewsUsage :usage="usage"/>
  <section class="rd-surface">
    <div class="rd-row"><h2>运行消耗</h2><small>含资讯预处理和后续复核，约数表示缺少完整用量回执。</small></div>
    <table>
      <thead><tr><th>环节</th><th>请求耗时</th><th>请求 / 失败</th><th>推理等级</th><th>Token（失败请求估算）</th><th>单次输入峰值估算</th></tr></thead>
      <tbody><tr v-for="(stat,key) in usage.stages" :key="key">
        <td>{{label(String(key))}}</td>
        <td><i class="rd-track"><i :style="{width:(100*stat.ms/maximum)+'%'}" /></i>{{(stat.ms/1000).toFixed(1)}} s</td>
        <td>{{stat.requests}} / {{stat.failures}}</td>
        <td>{{stat.efforts.map(v=>v==='default'?'未指定':v).join(' → ')}}</td>
        <td>{{stat.estimated?'约 ':''}}{{stat.tokens.toLocaleString()}}<small v-if="stat.failed_tokens">（约 {{stat.failed_tokens.toLocaleString()}}）</small></td>
        <td>{{stat.max_input_estimate?.toLocaleString() ?? '—'}}</td>
      </tr></tbody>
    </table>
    <p v-if="!Object.keys(usage.stages).length">暂无已完成的模型请求。</p>
    <details v-if="usage.events?.length">
      <summary>调用时间线 · 最近 {{usage.events.length}} 个节点</summary>
      <div class="rd-refs"><span v-for="(n,k) in usage.tool_counts" :key="k">{{label(String(k))}} · {{n}} 次工具调用</span></div>
      <table><thead><tr><th>相对开始</th><th>角色</th><th>事件</th><th>模型 / 工具</th></tr></thead>
        <tbody><tr v-for="(e,i) in usage.events" :key="i"><td>{{(e.ms/1000).toFixed(2)}} s</td><td>{{label(e.role)}}</td><td>{{eventNames[e.kind]||e.kind}}</td><td>{{e.name}}</td></tr></tbody></table>
    </details>
  </section>
</template>
<script setup lang="ts">
import {computed} from 'vue'
import NewsUsage from './NewsUsage.vue'
import type {Usage} from './types'
import {label} from './display'
const eventNames:Record<string,string>={tool:'调用工具',start:'请求',done:'完成',failed:'失败'}
const props=defineProps<{usage:Usage}>()
const maximum=computed(()=>Math.max(1,...Object.values(props.usage.stages).map(s=>s.ms)))
</script>
