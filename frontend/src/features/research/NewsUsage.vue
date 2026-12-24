<template>
  <section class="rd-surface news-usage" aria-label="新闻 Token 消耗">
    <div class="rd-row">
      <h2>新闻 Token 消耗</h2>
      <span v-if="stats.requests" class="rd-muted">本轮有 {{stats.requests}} 次主模型请求包含新闻</span>
      <span v-if="stats.percent !== null" class="rd-tag rd-right">新闻输入减少 {{stats.percent.toFixed(1)}}%</span>
    </div>
    <div class="totals">
      <div>
        新闻预分析
        <b>{{tokens(stats.preprocessing, stats.estimated)}}</b>
        <small>{{stats.estimated ? '部分请求缺少回执，含估算' : '金十与财联社的输入和输出'}}</small>
      </div>
      <div>
        主模型新闻输入
        <b>{{estimate(stats.after)}}</b>
        <small>{{stats.tracked ? '去重前 ' + estimate(stats.before) : '旧记录未统计新闻输入'}}</small>
      </div>
      <div>
        去重节省
        <b class="rd-good">{{estimate(stats.saved)}}</b>
        <small>{{stats.tracked ? '使用简短引用 ' + stats.references.toLocaleString() + ' 次' : '旧记录未统计节省量'}}</small>
      </div>
    </div>
    <div class="sources">
      <table aria-label="分来源新闻 Token 用量">
        <thead><tr><th>来源</th><th>预分析</th><th>去重前输入</th><th>去重后输入</th><th>节省量</th></tr></thead>
        <tbody>
          <tr v-for="row in stats.rows" :key="row.source">
            <td>{{label(row.source)}}</td>
            <td>{{tokens(row.preprocessing, row.estimated)}}</td>
            <td>{{estimate(row.before)}}</td>
            <td>{{estimate(row.after)}}</td>
            <td :class="{'rd-good': row.saved}">{{estimate(row.saved)}}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <small class="note">预分析用量已计入模型总用量。主模型新闻输入按成功请求中可识别的诊断和原文摘录估算，节省量已扣除引用开销。实际计费以服务商为准。</small>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { Usage } from './types'
import { label } from './display'
import { newsUsage } from './newsUsage'

const props = defineProps<{ usage: Usage }>()
const stats = computed(() => newsUsage(props.usage))
const tokens = (count: number, estimated: boolean) =>
  (estimated && count ? '约 ' : '') + count.toLocaleString()
const estimate = (count: number) => stats.value.tracked ? tokens(count, true) : '—'
</script>

<style scoped>
.news-usage { min-width: 0; font-variant-numeric: tabular-nums }
.totals { display: flex; flex-wrap: wrap; gap: 18px; margin: 21px 0 6px }
.totals > div { flex: 1 1 140px; font-size: 13px; color: var(--dim) }
.totals b { display: block; font-size: 23px; font-weight: 630; color: var(--text); margin-top: 5px }
.totals b.rd-good { color: var(--accent) }
.sources { overflow-x: auto; white-space: nowrap }
.note { line-height: 1.7; margin-top: 12px }
</style>
