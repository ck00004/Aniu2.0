<template>
  <MxNews :usage="usage"/>
  <section v-if="usage.context_rounds?.length" class="rd-surface context-report">
    <div class="rd-row">
      <h2>主模型逐轮上下文</h2>
      <span class="rd-tag">已发送 {{summary.sent}} 次</span>
      <span :class="summary.blocked ? 'rd-warn' : 'rd-muted'">已拦截 {{summary.blocked}} 次</span>
      <strong class="rd-right">{{summary.estimated?'约 ':''}}{{summary.total.toLocaleString()}} Token</strong>
    </div>
    <p v-if="summary.mismatch" class="rd-warn">逐轮统计与主模型汇总不一致，请核对回执。此处沿用主模型汇总。</p>
    <small>主模型消耗已计入运行总量。输入与工具摘录均为估算，未发送的请求不计消耗。展开可核对每条消息。</small>
    <details v-for="(r,i) in usage.context_rounds" :key="i" :open="r.status==='blocked'">
      <summary>
        <span :class="{'rd-warn':r.reason}">第 {{i+1}} 轮 · {{roundStatus(r)}}</span>
        <span v-if="r.request_reason">{{evidenceLabel(r.request_reason)}}</span>
        <span v-if="r.elapsed_ms!=null">{{(r.elapsed_ms / 1000).toFixed(2)}} 秒</span>
        <span>输入 {{r.input.toLocaleString()}} / {{r.limit.toLocaleString()}}</span>
        <span>消耗 {{r.tokens==null?'—':(r.estimated?'约 ':'')+r.tokens.toLocaleString()}}</span>
      </summary>
      <p v-if="r.seconds_left">发起时剩余时间 · {{ remaining(r.seconds_left) }}</p>
      <p>工具定义 {{r.definitions.toLocaleString()}} · 消息 {{(r.input-r.definitions).toLocaleString()}}
        <span v-if="r.remaining!=null"> · 已用 {{r.used?.toLocaleString()}} · 并发预留 {{r.reserved?.toLocaleString()}} · 总预算剩余 {{r.remaining.toLocaleString()}}</span>
      </p>
      <div class="context-scroll">
        <table>
          <thead><tr><th>角色或工具 / 调用编号</th><th>精简前</th><th>精简后</th><th>展示 / 收到</th><th>去重 / 无效 / 省略</th></tr></thead>
          <tbody><tr v-for="(m,j) in r.messages" :key="j">
            <td>{{m.tool||m.role}}<small v-if="m.call_id">{{m.call_id}}</small></td>
            <td>{{m.before.toLocaleString()}}</td><td>{{m.after.toLocaleString()}}</td>
            <td>{{m.shown==null?'—':m.shown+' / '+m.received}}</td>
            <td>{{m.shown==null?'—':[m.duplicates,m.invalid,m.omitted].join(' / ')}}</td>
          </tr></tbody>
        </table>
      </div>
    </details>
  </section>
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
      <div v-if="usage.repeat_counts && Object.keys(usage.repeat_counts).length" class="rd-refs">
        <span>同角色同参数重复调用（含必要复核）</span>
        <span v-for="(n,k) in usage.repeat_counts" :key="k">{{k}} × {{n}}</span>
      </div>
      <div class="rd-refs"><span v-for="(n,k) in usage.tool_counts" :key="k">{{label(String(k))}} · {{n}} 次工具调用</span></div>
      <table><thead><tr><th>相对开始</th><th>角色</th><th>事件</th><th>模型 / 工具</th></tr></thead>
        <tbody><tr v-for="(e,i) in usage.events" :key="i"><td>{{(e.ms/1000).toFixed(2)}} s</td><td>{{label(e.role)}}</td><td>{{eventNames[e.kind]||e.kind}}</td><td>{{e.name}}</td></tr></tbody></table>
    </details>
  </section>
</template>
<script setup lang="ts">
import {evidenceLabel,remaining} from './freshness'
import {contextSummary,roundStatus} from './contextUsage'
import {computed} from 'vue'
import NewsUsage from './NewsUsage.vue'
import MxNews from './MxNews.vue'
import type {Usage} from './types'
import {label} from './display'
const eventNames:Record<string,string>={tool:'调用工具',start:'请求',done:'完成',failed:'失败'}
const props=defineProps<{usage:Usage}>()
const summary=computed(()=>contextSummary(props.usage))
const maximum=computed(()=>Math.max(1,...Object.values(props.usage.stages).map(s=>s.ms)))
</script>

<style scoped>
.context-report { min-width:0 }
.context-report summary span { display:inline-block; margin-right:20px; line-height:1.9; font-variant-numeric:tabular-nums }
.context-scroll { overflow:auto; max-height:360px }
.context-scroll table { min-width:570px }
.context-scroll td:first-child { max-width:240px }
.context-scroll small { display:block }
</style>
