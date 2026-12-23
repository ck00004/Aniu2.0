<template>
  <section class="surface runtime">
    <div class="runtime-title">
      <h2><Activity :size="17" />运行统计</h2>
      <div class="periods" role="group" aria-label="统计周期">
        <button v-for="(name, key) in periods" :key="key" :aria-pressed="period === key"
          @click="period = key">{{ name }}</button>
      </div>
    </div>
    <div class="runtime-metrics">
      <div><span>分析任务</span><strong>{{ stats.analysis_count }}</strong></div>
      <div><span>接口调用</span><strong>{{ stats.api_calls }}</strong></div>
      <div><span>交易次数</span><strong>{{ stats.trades }}</strong></div>
    </div>
    <div class="success"><span>运行成功率</span><b>{{ stats.analysis_count ? stats.success_rate + '%' : '—' }}</b></div>
    <div class="track"><div :style="{ width: stats.success_rate + '%' }" /></div>
    <div class="footer-line tokens">
      <span>输入 <b>{{ stats.input_tokens }}</b></span>
      <span>输出 <b>{{ stats.output_tokens }}</b></span>
      <span>总量 <b>{{ stats.total_tokens }}</b></span>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { Activity } from '@lucide/vue'
import type { RuntimeOverview } from '@/types'

const props = defineProps<{ runtime: RuntimeOverview }>()
const periods = { today: '今日', recent_3_days: '3 日', recent_7_days: '7 日' }
const period = ref<keyof typeof periods>('today')
const stats = computed(() => props.runtime[period.value])
</script>
