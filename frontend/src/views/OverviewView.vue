<template>
  <div class="dashboard tab-content">
    <div class="overview-heading">
      <h1>账户总览</h1>
      <span v-if="account.open_date" class="opened">开户于 {{ account.open_date }}</span>
      <span v-if="account.operating_days != null" class="age">运行 {{ account.operating_days }} 天</span>
      <span class="date"><CalendarDays :size="15" />{{ dateText }}</span>
      <button type="button" class="control" :disabled="accountRefreshing || !canManualRefreshAccount"
        :title="canManualRefreshAccount ? '手动刷新账户信息' : accountRefreshCooldownText + '后可刷新'"
        @click="handleManualRefresh">
        <RefreshCw :class="{ spinning: accountRefreshing }" :size="14" />
        {{ accountRefreshing ? '刷新中' : canManualRefreshAccount ? '刷新账户' : accountRefreshCooldownText + '后可刷新' }}
      </button>
    </div>

    <div v-if="account.errors?.length" class="account-warnings" role="status">
      <CircleAlert :size="16" /><div><div v-for="(msg, i) in account.errors" :key="i">{{ msg }}</div></div>
    </div>

    <div class="summary-row">
      <section class="surface capital">
        <svg class="contours" viewBox="0 0 240 137" aria-hidden="true">
          <path v-for="i in 21" :key="i"
            :d="'M -4 ' + (120 + i * 2) + ' C 74 ' + (124 - i * 3) + ', 123 ' + (8 + i * 6) + ', 250 ' + (8 + i * 3)" />
        </svg>
        <div class="asset-label">总资产 <span>(CNY)</span></div>
        <div class="total"><span>¥</span>{{ money(account.total_assets) }}</div>
        <div class="returns">
          <div>
            <div class="sub">当日盈亏 <small v-if="account.daily_profit_trade_date">{{ account.daily_profit_trade_date.slice(5) }}</small></div>
            <strong :class="tone(account.daily_profit)">{{ money(account.daily_profit, true) }}</strong>
            <span :class="tone(account.daily_return_ratio)">{{ percent(account.daily_return_ratio, true) }}</span>
          </div>
          <div>
            <div class="sub">累计盈亏</div>
            <strong :class="tone(profit)">{{ money(profit, true) }}</strong>
            <span :class="tone(account.total_return_ratio)">{{ percent(account.total_return_ratio, true) }}</span>
          </div>
        </div>
        <div class="footer-line">
          <span>初始资金 <b>{{ money(account.initial_capital) }}</b></span>
          <span title="初始净值 1.000">当前净值 <b>{{ account.nav?.toFixed(3) ?? '—' }}</b></span>
        </div>
      </section>

      <section class="surface allocation">
        <h2><ChartPie :size="17" />资产分布</h2>
        <div class="balance">
          <div class="ring">
            <svg viewBox="0 0 120 120" aria-hidden="true">
              <circle cx="60" cy="60" r="51" :stroke="ratio == null ? 'var(--line)' : 'var(--cash)'" />
              <circle v-if="ratio != null" cx="60" cy="60" r="51" pathLength="100" stroke="var(--accent)"
                :stroke-dasharray="Math.min(100, Math.max(0, ratio * 100)) + ' 100'" transform="rotate(-90,60,60)" />
            </svg>
            <strong>{{ percent(ratio) }}</strong><span>总仓位</span>
          </div>
          <div class="legend">
            <div><span>持仓市值</span><b>{{ money(account.total_market_value) }}</b></div>
            <div><span>现金余额</span><b>{{ money(account.cash_balance) }}</b></div>
          </div>
        </div>
        <div class="footer-line">
          <span>今日成交 <b>{{ todayTrades }} 笔</b></span>
          <span title="已平仓交易中收益为正的比例">交易胜率 <b>{{ percent(winRate) }}</b></span>
        </div>
      </section>
      <RuntimeStats :runtime="runtimeOverview" />
    </div>
    <PortfolioTable :account="account" :loading="loading" />
    <MxUsage />
    <LastRun :run="runtimeOverview.last_run" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { storeToRefs } from 'pinia'
import { CalendarDays, ChartPie, CircleAlert, RefreshCw } from '@lucide/vue'
import { useAppStore } from '@/stores/legacy'
import { getBeijingDateKey } from '@/utils/formatters'
import RuntimeStats from '@/components/overview/RuntimeStats.vue'
import PortfolioTable from '@/components/overview/PortfolioTable.vue'
import MxUsage from '@/components/overview/MxUsage.vue'
import LastRun from '@/components/overview/LastRun.vue'
import { allocationRatio, money, percent, tone } from '@/components/overview/portfolio'

const store = useAppStore()
const { account, runtimeOverview, errorMessage, accountRefreshing, canManualRefreshAccount, accountRefreshCooldownText } = storeToRefs(store)
const now = ref(new Date())
const loading = ref(false)
const dateText = computed(() => new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: 'long', day: 'numeric', weekday: 'long', timeZone: 'Asia/Shanghai',
}).format(now.value))
const profit = computed(() => {
  const { total_assets, initial_capital } = account.value
  return total_assets == null || initial_capital == null ? null : total_assets - initial_capital
})
const ratio = computed(() => allocationRatio(account.value))
const winRate = computed(() => {
  const trades = account.value.trade_summaries
  return trades.length ? trades.filter(row => row.profit > 0).length / trades.length : null
})
const todayTrades = computed(() => {
  const date = getBeijingDateKey(now.value)
  return date ? account.value.orders.filter(order => order.order_time?.startsWith(date) && (order.filled_quantity ?? 0) > 0).length : 0
})
let timer: number | undefined
onMounted(async () => {
  timer = window.setInterval(() => {
    now.value = new Date()
    store.touchAccountRefreshTick()
  }, 60_000)
  const tasks = [store.refreshRuntimeOverview()]
  if (!account.value.positions.length) {
    loading.value = true
    tasks.push(store.refreshAccountData().finally(() => { loading.value = false }))
  }
  const results = await Promise.allSettled(tasks)
  const failed = results.find((r): r is PromiseRejectedResult => r.status === 'rejected')
  if (failed) errorMessage.value = failed.reason instanceof Error ? failed.reason.message : '总览数据加载失败'
})
onUnmounted(() => window.clearInterval(timer))

async function handleManualRefresh() {
  if (!canManualRefreshAccount.value || accountRefreshing.value) return
  try {
    await store.refreshAccountDataWithCooldown()
  } catch {
    // The store reports the failure through the shared error banner.
  }
}
</script>

<style src="../styles/overview.css"></style>
