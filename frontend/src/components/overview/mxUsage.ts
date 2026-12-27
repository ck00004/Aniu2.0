import { computed, ref } from 'vue'
import { api } from '../../services/api.ts'

type Counts = { success: number; failed: number; quota_errors: number }
type Source = Counts & { source: string; run_id: number | null; schedule_id: number | null }
type Endpoint = Counts & { operation: string; sources: Source[] }
type Group = Counts & {
  name: string; limit: number | null; remaining: number | null; first_113: string | null; endpoints: Endpoint[]
}
export interface Revision {
  symbol: string; operation: 'ADD' | 'REMOVE'; updated_at: string
}
export type Outcome = 'verified' | 'failed'
export type Disposition = Revision & { outcome: Outcome; evidence: string; confirmed: boolean }
export interface WatchRow extends Revision {
  id: number; run_id: number | null; status: string; manual: boolean; request_time: string
  auto_checks: number; last_check_at: string | null; next_check_at: string | null
  review: null | { user: string; at: string; previous: string; evidence: string; outcome: Outcome }
}
export interface Usage {
  day: string; reset_at: string; max_checks: number; groups: Group[]; pending: WatchRow[]; history: WatchRow[]
}

const sources: Record<string, string> = {
  account: '账户总览', main: '主模型', research: '研究团队', execution: '执行器', pre_trade: '任务前委托核验',
  idle_watch: '后台自选对账', idle_trade: '后台委托对账', manual: '手动操作',
  manual_retry: '手动重试', manual_review: '人工复核', unknown: '历史来源未知',
}
export function sourceLabel(row: Source) {
  return [sources[row.source] ?? row.source, row.schedule_id && '定时 #' + row.schedule_id,
    row.run_id && '运行 #' + row.run_id].filter(Boolean).join(' · ')
}

function revision({symbol, operation, updated_at}: WatchRow): Revision {
  return {symbol, operation, updated_at}
}
function message(e: unknown) {
  return e instanceof Error ? e.message : '操作失败，请刷新后核对。'
}

export function useMxUsage() {
  const data = ref<Usage>()
  const busy = ref(false)
  const notice = ref('')
  const error = ref('')
  const selected = ref(0)
  const group = computed(() => data.value?.groups[selected.value])
  const paused = computed(() => Boolean(data.value?.groups[0]?.quota_errors))
  const reviewCount = computed(() => data.value?.pending.filter(row => row.manual).length ?? 0)
  const form = ref<{ row: WatchRow; outcome: Outcome | ''; evidence: string; confirmed: boolean }>()
  const ready = computed(() => Boolean(form.value?.confirmed && form.value.outcome &&
    form.value.evidence.trim().length >= 6 && form.value.evidence.length <= 500))

  async function update(action?: () => Promise<string>) {
    if (busy.value) return
    busy.value = true
    error.value = notice.value = ''
    try {
      if (action) notice.value = await action()
    } catch (e) {
      error.value = message(e)
    } finally {
      form.value = undefined
      try { data.value = await api.mxUsage() }
      catch (e) { data.value = undefined; error.value += ' 无法刷新统计。' + message(e) }
      busy.value = false
    }
  }
  function edit(row: WatchRow) {
    if (busy.value || !row.manual) return
    error.value = notice.value = ''
    form.value = { row, outcome: '', evidence: '', confirmed: false }
  }
  async function check(row: WatchRow) {
    if (!row.manual || paused.value || busy.value) return
    await update(async () => {
      const result = await api.checkWatch(row.id, revision(row))
      return result.verified ? row.symbol + ' 已核实目标状态。' : row.symbol + ' 仍无法确认，继续阻止重复操作。'
    })
  }
  async function resolve() {
    if (!ready.value || !form.value?.outcome || busy.value) return
    const { row, evidence, confirmed, outcome } = form.value
    await update(async () => {
      await api.resolveWatch(row.id, { ...revision(row), outcome: outcome as Outcome, evidence: evidence.trim(), confirmed })
      return row.symbol + ' 已记录人工结论，未向妙想发送写请求。'
    })
  }
  return { data, busy, error, notice, selected, group, paused, reviewCount, form, ready, update, edit, check, resolve }
}
