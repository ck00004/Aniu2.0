<template>
  <section class="surface last-run">
    <h2><Clock3 :size="17" />最近运行</h2>
    <span class="last-status" :class="run.status">{{ run.status_text || '暂无记录' }}</span>
    <template v-if="run.start_time && run.start_time !== '--'">
      <span>开始 <b>{{ stamp(run.start_time) }}</b></span>
      <span>结束 <b>{{ stamp(run.end_time) }}</b></span>
      <span>用时 <b>{{ run.duration }}</b></span>
      <span>输入 <b>{{ run.input_tokens }}</b></span>
      <span>输出 <b>{{ run.output_tokens }}</b></span>
      <span>总量 <b>{{ run.total_tokens }}</b></span>
    </template>
    <router-link to="/tasks">查看分析 <ArrowUpRight :size="15" /></router-link>
  </section>
</template>
<script setup lang="ts">
import { ArrowUpRight, Clock3 } from '@lucide/vue'
import { formatTime } from '@/utils/formatters'
import type { RuntimeLastRun } from '@/types'
defineProps<{ run: RuntimeLastRun }>()
function stamp(value: string) {
  const text = formatTime(value)
  return text.length === 19 ? text.slice(5) : text
}
</script>
