<template>
  <section class="rd-surface">
    <div class="rd-row"><h2>运行消耗</h2><small>含资讯预处理和后续复核，约数表示缺少完整用量回执。</small></div>
    <table>
      <thead><tr><th>环节</th><th>请求耗时</th><th>请求 / 失败</th><th>推理等级</th><th>Token</th></tr></thead>
      <tbody><tr v-for="(stat,key) in usage.stages" :key="key">
        <td>{{label(String(key))}}</td>
        <td><i class="rd-track"><i :style="{width:(100*stat.ms/maximum)+'%'}" /></i>{{(stat.ms/1000).toFixed(1)}} s</td>
        <td>{{stat.requests}} / {{stat.failures}}</td>
        <td>{{stat.efforts.map(v=>v==='default'?'未指定':v).join(' → ')}}</td>
        <td>{{stat.estimated?'约 ':''}}{{stat.tokens.toLocaleString()}}</td>
      </tr></tbody>
    </table>
    <p v-if="!Object.keys(usage.stages).length">暂无已完成的模型请求。</p>
  </section>
</template>
<script setup lang="ts">
import {computed} from 'vue'
import type {Usage} from './types'
import {label} from './display'
const props=defineProps<{usage:Usage}>()
const maximum=computed(()=>Math.max(1,...Object.values(props.usage.stages).map(s=>s.ms)))
</script>
