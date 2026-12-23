import type { AccountOverview, PositionOverview } from '../../types.ts'

const decimal = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
export function money(amount: number | null, signed = false): string {
  if (amount == null || !Number.isFinite(amount)) return '—'
  return (signed && amount > 0 ? '+' : '') + decimal.format(amount)
}
export function percent(ratio: number | null, signed = false): string {
  return ratio == null || !Number.isFinite(ratio) ? '—' : money(ratio * 100, signed) + '%'
}
export function tone(value: number | null) {
  return !value ? '' : value > 0 ? 'gain' : 'loss'
}

export function allocationRatio(account: AccountOverview) {
  const { total_position_ratio: ratio, total_assets: assets, total_market_value: invested } = account
  if (ratio != null && Number.isFinite(ratio)) return ratio
  return invested != null && assets != null && assets > 0 ? invested / assets : null
}

export function filterStocks<T extends { name: string, symbol: string }>(rows: T[], query: string): T[] {
  const key = query.trim().toUpperCase()
  return key ? rows.filter(row => [row.symbol, row.name].some(text => text?.toUpperCase().includes(key))) : rows
}

export type SortKey = 'amount' | 'volume' | 'profit' | 'day_profit' | 'current_price' | 'position_ratio'
export function sortPositions(rows: PositionOverview[], key: SortKey | null, descending: boolean) {
  if (!key) return rows
  return [...rows].sort((a, b) => {
    const left = a[key], right = b[key]
    if (left == null) return right == null ? 0 : 1
    if (right == null) return -1
    return descending ? right - left : left - right
  })
}
