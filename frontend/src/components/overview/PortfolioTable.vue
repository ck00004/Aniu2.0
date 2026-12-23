<template>
  <section class="surface holdings">
    <div class="table-tools">
      <div class="tabs-ledger" role="group" aria-label="账户记录">
        <button v-for="(item, key) in tabs" :key="key" :aria-pressed="active === key"
          @click="active = key; query = ''">
          {{ item.label }}<span>{{ item.count }}</span>
        </button>
      </div>
      <label class="stock-search">
        <Search :size="15" />
        <input v-model="query" type="search" aria-label="搜索名称或代码" placeholder="搜索名称或代码" />
      </label>
    </div>
    <div class="table-scroll">
      <table v-if="active === 'positions'" aria-label="当前持仓">
        <thead>
          <tr>
            <th>证券名称 / 代码</th>
            <th v-for="col in columns" :key="col.key"
              :aria-sort="sortKey === col.key ? (descending ? 'descending' : 'ascending') : 'none'">
              <button class="sort" @click="toggleSort(col.key)">
                {{ col.label }}
                <ArrowDownUp v-if="sortKey !== col.key" :size="12" />
                <ArrowDown v-else-if="descending" :size="13" />
                <ArrowUp v-else :size="13" />
              </button>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in positions" :key="p.symbol">
            <th scope="row">{{ p.name }}<small>{{ p.symbol }}</small></th>
            <td>{{ money(p.amount) }}</td>
            <td>{{ count(p.volume) }}<small>{{ count(p.available_volume) }}</small></td>
            <td>{{ money(p.current_price) }}<small>{{ money(p.cost_price) }}</small></td>
            <td :class="tone(p.day_profit)">{{ money(p.day_profit, true) }}<small :class="tone(p.day_profit_ratio)">{{ percent(p.day_profit_ratio, true) }}</small></td>
            <td :class="tone(p.profit)">{{ money(p.profit, true) }}<small :class="tone(p.profit_ratio)">{{ percent(p.profit_ratio, true) }}</small></td>
            <td>
              <span class="weight"><span class="track"><span :style="{ width: weight(p.position_ratio) }" /></span>{{ percent(p.position_ratio) }}</span>
            </td>
          </tr>
        </tbody>
      </table>
      <table v-else-if="active === 'orders'" aria-label="委托记录">
        <thead><tr>
          <th>证券名称 / 代码</th><th>委托时间</th><th>方向</th><th>委托价 / 数量</th><th>成交价 / 数量</th><th>委托状态</th>
        </tr></thead>
        <tbody>
          <tr v-for="o in orders" :key="o.order_id">
            <th scope="row">{{ o.name }}<small>{{ o.symbol }}</small></th>
            <td>{{ o.order_time || '—' }}</td>
            <td :class="{ gain: o.side === 'buy', loss: o.side === 'sell' }">{{ o.side_text }}</td>
            <td>{{ money(o.order_price) }}<small>{{ count(o.order_quantity) }} 股</small></td>
            <td>{{ money(o.filled_price) }}<small>{{ count(o.filled_quantity) }} 股</small></td>
            <td><span class="order-state" :class="{ filled: o.status_text === '已成交' }">{{ o.status_text || '—' }}</span></td>
          </tr>
        </tbody>
      </table>
      <table v-else aria-label="已平仓交易">
        <thead><tr>
          <th>证券名称 / 代码</th><th>买入时间</th><th>卖出时间</th><th>成交股数</th><th>卖出 / 买入均价</th><th>卖出 / 买入金额</th><th>收益 / 收益率</th>
        </tr></thead>
        <tbody>
          <tr v-for="(t, i) in trades" :key="[t.symbol, t.closed_at, i].join('-')">
            <th scope="row">{{ t.name }}<small>{{ t.symbol }}</small></th>
            <td>{{ formatMinuteTime(t.opened_at) }}</td><td>{{ formatMinuteTime(t.closed_at) }}</td>
            <td>{{ count(t.volume) }}</td>
            <td>{{ money(t.sell_price) }}<small>{{ money(t.buy_price) }}</small></td>
            <td>{{ money(t.sell_amount) }}<small>{{ money(t.buy_amount) }}</small></td>
            <td :class="tone(t.profit)">{{ money(t.profit, true) }}<small :class="tone(t.profit_ratio)">{{ percent(t.profit_ratio, true) }}</small></td>
          </tr>
        </tbody>
      </table>
      <div v-if="!visibleCount" class="ledger-empty" role="status">
        <Layers3 :size="29" />
        {{ loading ? '正在读取账户…' : query.trim() ? '未找到匹配的证券' : tabs[active].empty }}
        <button v-if="query.trim()" class="control" @click="query = ''">清除搜索</button>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { ArrowDownUp, ArrowDown, ArrowUp, Search, Layers3 } from '@lucide/vue'
import type { AccountOverview } from '@/types'
import { formatMinuteTime } from '@/utils/formatters'
import { filterStocks, money, percent, sortPositions, tone, type SortKey } from './portfolio'

const props = defineProps<{ account: AccountOverview, loading: boolean }>()
const query = ref('')
const sortKey = ref<SortKey | null>(null)
const descending = ref(true)
const columns: Array<{ key: SortKey, label: string }> = [
  { key: 'amount', label: '持仓市值' },
  { key: 'volume', label: '持仓 / 可卖 (股)' },
  { key: 'current_price', label: '现价 / 成本' },
  { key: 'day_profit', label: '当日盈亏' },
  { key: 'profit', label: '持仓盈亏' },
  { key: 'position_ratio', label: '仓位占比' },
]
const holdings = computed(() => props.account.positions.filter(p => (p.volume ?? 0) > 0))
const tabs = computed(() => ({
  positions: { label: '当前持仓', count: holdings.value.length, empty: '暂无持仓数据，请检查账户配置或刷新账户。' },
  orders: { label: '委托记录', count: props.account.orders.length, empty: '暂无委托记录' },
  trades: { label: '已平仓交易', count: props.account.trade_summaries.length, empty: '买入后全部卖出的交易会出现在这里。' },
}))
const active = ref<keyof typeof tabs.value>('positions')
const positions = computed(() => sortPositions(filterStocks(holdings.value, query.value), sortKey.value, descending.value))
const orders = computed(() => filterStocks(props.account.orders, query.value))
const trades = computed(() => filterStocks(props.account.trade_summaries, query.value))
const visibleCount = computed(() => ({ positions, trades, orders })[active.value].value.length)

function toggleSort(key: SortKey) {
  descending.value = sortKey.value === key ? !descending.value : true
  sortKey.value = key
}
function count(v: number | null) { return v?.toLocaleString('zh-CN') ?? '—' }
function weight(v: number | null) { return Math.max(0, Math.min(100, (v ?? 0) * 100)) + '%' }
</script>
