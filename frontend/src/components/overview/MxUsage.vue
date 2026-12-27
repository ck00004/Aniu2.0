<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Activity, RefreshCw } from '@lucide/vue'
import { sourceLabel, useMxUsage } from './mxUsage.ts'

const { data, busy, error, notice, group, selected, paused, reviewCount, form, ready, update, edit, check, resolve } = useMxUsage()
const details = ref(false)
function stamp(value?: string | null) { return value?.slice(5, 19).replace('T', ' ') ?? '—' }
function choose(index: number) {
  details.value = selected.value !== index || !details.value
  selected.value = index
}
onMounted(() => update())
</script>

<template>
  <section class="surface mx-panel">
    <div class="mx-line">
      <h2><Activity :size="17" />妙想接口用量</h2>
      <span v-if="data" class="hint">{{ data.day }} · 上海时间</span>
      <span v-if="reviewCount" class="warn">待人工复核 {{ reviewCount }}</span>
      <button class="control end" type="button" :disabled="busy" @click="update()">
        <RefreshCw :class="{ spinning: busy }" :size="14" />刷新本地统计
      </button>
    </div>
    <p v-if="error" role="alert" class="warn">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <template v-if="data">
      <div class="budgets">
        <button v-for="(g, i) in data.groups" :key="g.name" type="button" :aria-expanded="details && i === selected"
          aria-controls="mx-sources" @click="choose(i)">
          <span class="mx-line">{{ g.name }} <span class="end" :class="g.quota_errors ? 'warn' : 'hint'">
            {{ g.quota_errors ? '额度已用尽' : '余 ' + (g.remaining ?? '—') }}</span></span>
          <strong>{{ g.success }}</strong> <span class="hint">/ {{ g.limit ?? '—' }}</span>
          <div class="meter"><i :class="{ full: g.quota_errors }"
            :style="{ width: (g.quota_errors ? 100 : g.limit ? Math.min(100, 100 * g.success / g.limit) : 0) + '%' }" /></div>
          <span class="hint">失败 {{ g.failed }} 次 · 限额 {{ g.quota_errors }} 次</span>
        </button>
      </div>
      <p class="hint">点击查看各接口与调用来源。成功次数 / 每日参考额度，余量按本库成功记录估算。仅在收到上游 113 后暂停相应自动查询，次日零点恢复。</p>
      <div v-if="details && group" id="mx-sources">
        <div class="mx-line">
          <b>{{ group.name }} · 共 {{ group.success + group.failed }} 次</b>
          <span v-if="group.first_113" class="warn">首次 113 {{ stamp(group.first_113) }}</span>
        </div>
        <div class="scroll">
          <table>
            <thead><tr><th>接口</th><th>来源与任务</th><th>成功</th><th>失败</th><th>限额错误 113</th></tr></thead>
            <tbody v-for="endpoint in group.endpoints" :key="endpoint.operation">
              <tr class="subtotal"><td>{{ endpoint.operation }}</td><td>接口合计</td>
                <td>{{ endpoint.success }}</td><td>{{ endpoint.failed }}</td><td>{{ endpoint.quota_errors }}</td></tr>
              <tr v-for="(source, index) in endpoint.sources" :key="index">
                <td></td><td>{{ sourceLabel(source) }}</td>
                <td>{{ source.success }}</td><td>{{ source.failed }}</td><td>{{ source.quota_errors }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div class="mx-line review-head">
        <b>自选股对账</b><span class="hint">{{ data.pending.length ? '待确认 ' + data.pending.length : '没有待确认操作' }}</span>
        <span v-if="paused" class="warn">自选查询已暂停至明天 00:00</span>
      </div>
      <p v-if="data.pending.length" class="hint">未确认期间，添加和移除均受阻。自动核验最多 {{ data.max_checks }} 次，满 24 小时停止。人工查询消耗一次额度。</p>
      <article v-for="row in data.pending" :key="row.id">
        <div class="mx-line">
          <b>#{{ row.id }}　{{ row.operation === 'ADD' ? '添加' : '移除' }} {{ row.symbol }}</b>
          <span class="hint">{{ stamp(row.request_time) }} 发起 · {{ row.status }} {{ row.run_id ? '· 运行 #' + row.run_id : '' }}</span>
          <span v-if="row.manual" class="warn">人工复核</span>
          <template v-if="row.manual">
            <button class="control end" type="button" :disabled="busy || paused || !!form" @click="check(row)">查询一次</button>
            <button class="control" type="button" :disabled="busy || !!form" @click="edit(row)">登记结论</button>
          </template>
        </div>
        <span class="hint">自动核验 {{ row.auto_checks }}/{{ data.max_checks }} · 上次 {{ stamp(row.last_check_at) }}
          <template v-if="!row.manual"> · {{ paused ? '恢复后再核对' : '下次最早 ' + stamp(row.next_check_at) }}</template></span>
        <form v-if="form?.row.id === row.id" @submit.prevent="resolve">
          <div class="mx-line">
            <label>独立核实结果
              <select v-model="form.outcome" :disabled="busy" @change="form.confirmed = false">
                <option value="" disabled>选择结论</option>
                <option value="verified">已核实目标状态达成</option>
                <option value="failed">已核实原操作未执行</option>
              </select>
            </label>
            <span class="warn">超时或未查到目标不能证明未执行。</span>
          </div>
          <textarea v-model="form.evidence" aria-label="核实依据" required minlength="6" maxlength="500" :disabled="busy"
            placeholder="记录核对时间、来源和依据，至少 6 个字。不要填写密钥。" @input="form.confirmed = false" />
          <div class="mx-line">
            <label><input type="checkbox" v-model="form.confirmed" :disabled="busy" />我已在妙想独立核实 {{ row.symbol }}，确认解除阻塞。此操作会留下记录。</label>
            <button class="control end" type="button" :disabled="busy" @click="form = undefined">取消</button>
            <button class="control" type="submit" :disabled="!ready || busy">确认登记</button>
          </div>
        </form>
      </article>
      <details v-if="data.history.length">
        <summary>最近人工复核记录（最多 50 条）</summary>
        <p v-for="row in data.history" :key="row.id">
          {{ stamp(row.review?.at) }} · {{ row.review?.user }} · #{{ row.id }} {{ row.operation }} {{ row.symbol }} ·
          {{ row.review?.previous }} → {{ row.status }} · {{ row.review?.evidence }}
        </p>
      </details>
    </template>
  </section>
</template>

<style scoped>
.mx-panel { padding: 18px 22px; font-size: 13px; overflow-wrap: anywhere }
.mx-line { display: flex; align-items: center; flex-wrap: wrap; gap: 10px }
.end { margin-left: auto }
.hint, details { color: var(--muted); font-size: 12px }
.warn { color: #f5c984 }
.budgets { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin-top: 16px }
.budgets button, textarea, select { font: inherit; color: inherit; border: 1px solid var(--line); border-radius: 8px;
  background: var(--raised); text-align: left; padding: 11px 13px; min-width: 0 }
.budgets button:hover, .budgets button[aria-expanded=true] { border-color: var(--accent) }
.budgets strong { font-size: 22px; font-weight: 600; line-height: 1.8 }
.meter { background: #363d46; height: 4px; border-radius: 4px; margin-bottom: 7px }
.meter i { display: block; height: 100%; background: var(--accent); border-radius: inherit }
.meter .full { background: #f5c984 }
.review-head, article { border-top: 1px solid var(--line); margin-top: 12px; padding-top: 12px }
.scroll { max-height: 255px; overflow: auto; margin-top: 8px }
table { width: 100%; border-collapse: collapse; font-size: 12px }
th, td { padding: 7px 12px; border-bottom: 1px solid var(--line); text-align: left }
.subtotal { color: var(--accent) }
th { position: sticky; top: 0; background: var(--raised); color: var(--muted) }
details, form { margin-top: 12px }
summary { cursor: pointer }
textarea { width: 100%; margin: 10px 0 }
select { padding: 6px 10px; margin-left: 8px }
button:disabled { opacity: .5; cursor: default }
</style>
