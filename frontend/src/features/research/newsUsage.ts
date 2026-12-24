import type { Usage } from './types.ts'

// Pre-analysis is already included in the provider totals. Context estimates
// measure a subset of the strategy input and must not be added to usage.tokens.
export function newsUsage(usage: Usage) {
  const rows = (['jin10', 'cls'] as const).map(source => {
    const stage = usage.stages[source]
    const input = usage.news?.sources[source]
    return {
      source, preprocessing: stage?.tokens ?? 0, estimated: !!stage?.estimated,
      before: input?.before ?? 0, after: input?.after ?? 0,
      saved: input?.saved ?? 0, references: input?.references ?? 0,
    }
  })
  const totals = rows.reduce((sum, r) => ({
    preprocessing: sum.preprocessing + r.preprocessing,
    before: sum.before + r.before, after: sum.after + r.after,
    saved: sum.saved + r.saved, references: sum.references + r.references,
  }), {preprocessing: 0, before: 0, after: 0, saved: 0, references: 0})
  return {
    ...totals, rows, estimated: rows.some(r => r.estimated),
    tracked: !!usage.news, requests: usage.news?.requests ?? 0,
    percent: totals.before ? totals.saved / totals.before * 100 : null,
  }
}
