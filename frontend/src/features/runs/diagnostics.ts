import type { DiagnosticMetric, NewsSourceDiagnostic, RunDetail } from '../../types.ts'
import { getNumberValue, getStringValue, isRecord } from './payload.ts'

const background: Record<string, string> = {
  background_pending: '本时段批次尚未就绪',
  background_stale: '资讯快照已过期',
  background_revised: '资讯已修订，需重新核验',
  background_unavailable: '本时段来源不完整',
  background_partial: '仅有部分资讯可用',
  background_failed: '后台预处理失败',
  background_interrupted: '后台预处理因服务重启中断',
}

function formatMetricNumber(value: number | null) {
  return typeof value === 'number' ? String(value) : null
}

function normalizeJin10BaseUrl(url: string | null) {
  if (!url) {
    return null
  }

  try {
    const parsed = new URL(url)
    const pathname = parsed.pathname.replace(/\/api\/news\/?$/, '')
    return `${parsed.origin}${pathname}`
  } catch {
    return url.replace(/\/api\/news(?:\?.*)?$/, '')
  }
}

function normalizeClsBaseUrl(url: string | null) {
  if (!url) {
    return null
  }

  try {
    const parsed = new URL(url)
    const pathname = parsed.pathname.replace(/\/api\/cls\/(telegraphs|export)\/?$/, '')
    return `${parsed.origin}${pathname}`
  } catch {
    return url.replace(/\/api\/cls\/(telegraphs|export)(?:\?.*)?$/, '')
  }
}

function getSourceBaseUrl(sourceKey: string, fullUrl: string | null) {
  if (sourceKey === 'cls') {
    return normalizeClsBaseUrl(fullUrl)
  }
  return normalizeJin10BaseUrl(fullUrl)
}

function getSourceLabel(sourceKey: string, meta: Record<string, unknown>) {
  const fromMeta = getStringValue(meta.source_label)
  if (fromMeta) {
    return fromMeta
  }
  return sourceKey === 'cls' ? 'CLS' : 'Jin10'
}

function getNewsSourceDiagnostic(sourceKey: string, meta: Record<string, unknown>): NewsSourceDiagnostic {
  const label = getSourceLabel(sourceKey, meta)
  const fullUrl = getStringValue(meta.url)
  const baseUrl = getSourceBaseUrl(sourceKey, fullUrl)
  const ok = typeof meta.ok === 'boolean' ? meta.ok : null
  const itemCount = getNumberValue(meta.item_count)
  const total = getNumberValue(meta.total)
  const hasMore = typeof meta.has_more === 'boolean' ? meta.has_more : null
  const requestCount = getNumberValue(meta.request_count)
  const params = isRecord(meta.params) ? meta.params : null
  const analysisMeta = isRecord(meta.analysis_meta) ? meta.analysis_meta : null
  const analysisText = getStringValue(meta.analysis_text)
  const analysisSummary = getStringValue(analysisMeta?.summary)
  const analysisError = getStringValue(analysisMeta?.failure_reason) || getStringValue(analysisMeta?.error)
  const chunkCount = getNumberValue(analysisMeta?.chunk_count)
  const analysisStatus = getStringValue(analysisMeta?.status)
  const fallbackUsed = typeof analysisMeta?.fallback_used === 'boolean' ? analysisMeta.fallback_used : null
  const date = getStringValue(params?.date)
  const startTime = getStringValue(params?.startTime)
  const endTime = getStringValue(params?.endTime)
  const startCtime = getStringValue(params?.startCtime)
  const endCtime = getStringValue(params?.endCtime)

  const segments: string[] = []
  if (typeof meta.new_count === 'number') {
    segments.push(`新增 ${meta.new_count} · 修订 ${meta.revised_count ?? 0} · 复用 ${meta.cached_count ?? 0}`)
  }
  if (date) {
    segments.push(`日期 ${date}`)
  } else if (startCtime && endCtime) {
    segments.push(`时间范围 ${startCtime} - ${endCtime}`)
  }
  if (startTime || endTime) {
    segments.push(`时间 ${startTime ?? '--'}-${endTime ?? '--'}`)
  }
  if (typeof itemCount === 'number') {
    let countText = `已获取 ${itemCount} 条`
    if (typeof total === 'number' && total > itemCount) {
      countText += `，共 ${total} 条`
    }
    if (hasMore) {
      countText += '，当前仅展示部分结果'
    }
    segments.push(countText)
  }

  const metrics: DiagnosticMetric[] = []
  const fetchCountParts: string[] = []
  const itemCountText = formatMetricNumber(itemCount)
  if (itemCountText) {
    fetchCountParts.push(itemCountText)
  }
  const totalText = formatMetricNumber(total)
  if (totalText && totalText !== itemCountText) {
    fetchCountParts.push(`总量 ${totalText}`)
  }
  if (fetchCountParts.length) {
    metrics.push({ label: '抓取条数', value: fetchCountParts.join(' / ') })
  }
  const requestCountText = formatMetricNumber(requestCount)
  if (requestCountText) {
    metrics.push({ label: '分页请求数', value: requestCountText })
  }
  const chunkCountText = formatMetricNumber(chunkCount)
  if (chunkCountText) {
    metrics.push({ label: '分块数', value: chunkCountText })
  }
  if (analysisStatus) {
    const statusLabelMap: Record<string, string> = {
      ok: '诊断完成',
      cached: '复用上次诊断',
      no_items: '无可用新闻',
      fetch_failed: '抓取失败',
      llm_unavailable: '模型未配置',
      failed: '诊断失败',
      fallback_raw_context: '诊断失败，已回退',
    }
    metrics.push({
      label: '诊断状态',
      value: background[analysisStatus] ?? statusLabelMap[analysisStatus] ?? analysisStatus,
      tone: analysisStatus === 'ok' || analysisStatus === 'cached' || analysisStatus === 'no_items' ? 'default' : 'warning',
    })
  }
  if (fallbackUsed) {
    metrics.push({ label: '回退策略', value: '已回退为原始新闻摘录', tone: 'warning' })
  }
  if (hasMore === true) {
    metrics.push({ label: '拉取完整性', value: '仍有后续分页未合并', tone: 'warning' })
  }

  let summary = `已注入 ${label} 新闻上下文`
  if (analysisStatus && Object.prototype.hasOwnProperty.call(background, analysisStatus)) {
    summary = background[analysisStatus]
  } else if (ok === false) {
    summary = analysisError ? `拉取失败：${analysisError}` : '拉取失败'
  } else if (analysisError) {
    summary = `已拉取 ${label} 新闻，但诊断失败：${analysisError}`
  } else if (segments.length) {
    summary = segments.join('；')
  }

  return {
    key: sourceKey,
    label,
    baseUrl: baseUrl ?? fullUrl,
    sourceSummary: summary,
    diagnosisText: analysisText || analysisSummary,
    metrics,
    failureReason: analysisError || (ok === false ? getStringValue(meta.error) : null),
  }
}

export function getSourceDiagnostics(detail: RunDetail): NewsSourceDiagnostic[] {
  const skillPayloads = isRecord(detail.skill_payloads) ? detail.skill_payloads : null
  const prefetchedSourceContext = isRecord(skillPayloads?.prefetched_context_sources)
    ? skillPayloads.prefetched_context_sources
    : null
  const sourceMap = isRecord(prefetchedSourceContext?.sources)
    ? prefetchedSourceContext.sources
    : null

  if (sourceMap) {
    const diagnostics: NewsSourceDiagnostic[] = []
    for (const [key, value] of Object.entries(sourceMap)) {
      if (!isRecord(value)) {
        continue
      }
      diagnostics.push(getNewsSourceDiagnostic(key, value))
    }
    return diagnostics
  }

  const prefetchedContext = isRecord(skillPayloads?.prefetched_context)
    ? skillPayloads.prefetched_context
    : null
  if (!prefetchedContext) {
    return []
  }
  return [getNewsSourceDiagnostic('jin10', prefetchedContext)]
}

export function getJin10SourceInfo(diagnostics: NewsSourceDiagnostic[]) {
  const jin10 = diagnostics.find((item) => item.key === 'jin10')
  if (!jin10) {
    return {
      jin10BaseUrl: null,
      jin10SourceSummary: null,
      jin10DiagnosisText: null,
      jin10Metrics: [],
      jin10FailureReason: null,
    }
  }

  return {
    jin10BaseUrl: jin10.baseUrl,
    jin10SourceSummary: jin10.sourceSummary,
    jin10DiagnosisText: jin10.diagnosisText,
    jin10Metrics: jin10.metrics,
    jin10FailureReason: jin10.failureReason,
  }
}

export function getTradeSourceLabels(diagnostics: NewsSourceDiagnostic[]) {
  return diagnostics
    .map((item) => item.label)
    .filter((item, index, items) => !!item && items.indexOf(item) === index)
}
