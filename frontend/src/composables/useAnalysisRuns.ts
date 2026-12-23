import { ref, watch } from 'vue'

import type { RawToolPreview, RawToolPreviewDetail, RunDetail, RunSummaryPage } from '../types.ts'
import { getMarkdownRenderer } from '../features/runs/markdown.ts'
import { mapRunDetailToViewModel, mapRunSummaryToViewModel, runsForShanghaiDay } from '../features/runs/mapping.ts'
import type { AnalysisRunViewModel } from '../features/runs/types.ts'
export type * from '../features/runs/types.ts'

const RUNS_PAGE_SIZE = 100

function getLatestRun(runs: AnalysisRunViewModel[]) {
  if (runs.length === 0) {
    return null
  }

  return runs.reduce((latest, current) => {
    const latestTime = new Date(latest.startTime).getTime()
    const currentTime = new Date(current.startTime).getTime()
    return currentTime > latestTime ? current : latest
  })
}

export function useAnalysisRuns(options: {
  listRunsPage: (options?: { limit?: number, date?: string, status?: string, beforeId?: number }) => Promise<RunSummaryPage>
  loadRunDetail: (runId: number, options?: { force?: boolean }) => Promise<RunDetail>
  loadRawToolPreview: (runId: number, previewIndex: number) => Promise<RawToolPreviewDetail>
}) {
  const selectedRun = ref<AnalysisRunViewModel | null>(null)
  const selectedRunLoading = ref(false)
  const renderedOutputHtml = ref('')
  const renderedOriginalOutputHtml = ref('')
  const renderedRevisedOutputHtml = ref('')
  const renderedOutputLoading = ref(false)
  const todayRuns = ref<AnalysisRunViewModel[]>([])
  const historyRuns = ref<AnalysisRunViewModel[]>([])
  const selectedDate = ref('')
  const loading = ref(false)
  const errorMessage = ref('')
  const runCache = new Map<number, AnalysisRunViewModel>()
  const markdownCache = new Map<string, string>()
  let historyRequest = 0
  const rawToolPreviewRequests = new Map<string, Promise<RawToolPreviewDetail>>()

  async function hydrateSelectedRun(runId: number, force = false) {
    selectedRunLoading.value = true

    try {
      const detail = await ensureRunDetail(runId, force)
      if (selectedRun.value?.id === runId) {
        selectedRun.value = detail
      }
    } finally {
      if (selectedRun.value?.id === runId) {
        selectedRunLoading.value = false
      }
    }
  }

  async function syncSelectedRun(runs: AnalysisRunViewModel[]) {
    if (selectedRun.value && runs.some((run) => run.id === selectedRun.value?.id)) {
      selectedRun.value = runs.find((run) => run.id === selectedRun.value?.id) ?? selectedRun.value
      await hydrateSelectedRun(selectedRun.value.id)
      return
    }

    selectedRun.value = getLatestRun(runs)
    if (selectedRun.value) {
      await hydrateSelectedRun(selectedRun.value.id)
      return
    }

    selectedRunLoading.value = false
  }

  async function ensureRunDetail(runId: number, force = false) {
    if (!force && runCache.has(runId)) {
      return runCache.get(runId)!
    }

    const detail = await options.loadRunDetail(runId, { force })
    const mapped = mapRunDetailToViewModel(detail)
    runCache.set(runId, mapped)
    return mapped
  }

  async function refreshRunDetail(runId: number) {
    const detail = await ensureRunDetail(runId, true)
    if (selectedRun.value?.id === runId) {
      selectedRun.value = detail
    }
    return detail
  }

  async function ensureRawToolPreview(runId: number, previewIndex: number): Promise<RawToolPreview> {
    const run = runCache.get(runId)
    const cachedPreview = run?.rawToolPreviews.find((item) => item.preview_index === previewIndex) ?? null
    if (cachedPreview && !cachedPreview.truncated) {
      return cachedPreview
    }

    const requestKey = `${runId}:${previewIndex}`
    const pendingRequest = rawToolPreviewRequests.get(requestKey)
    if (pendingRequest) {
      const detail = await pendingRequest
      return applyRawToolPreviewDetail(runId, detail)
    }

    const request = options.loadRawToolPreview(runId, previewIndex)
    rawToolPreviewRequests.set(requestKey, request)
    try {
      const detail = await request
      return applyRawToolPreviewDetail(runId, detail)
    } finally {
      rawToolPreviewRequests.delete(requestKey)
    }
  }

  function applyRawToolPreviewDetail(runId: number, detail: RawToolPreviewDetail): RawToolPreview {
    const run = runCache.get(runId)
    const nextPreview: RawToolPreview = {
      preview_index: detail.preview_index,
      tool_name: detail.tool_name,
      display_name: detail.display_name,
      summary: detail.summary,
      preview: detail.full_preview,
      truncated: false,
    }

    if (!run) {
      return nextPreview
    }

    const nextRun: AnalysisRunViewModel = {
      ...run,
      rawToolPreviews: run.rawToolPreviews.map((item) => (
        item.preview_index === detail.preview_index ? nextPreview : item
      )),
    }
    runCache.set(runId, nextRun)

    if (selectedRun.value?.id === runId) {
      selectedRun.value = nextRun
    }

    todayRuns.value = todayRuns.value.map((item) => (item.id === runId ? nextRun : item))
    historyRuns.value = historyRuns.value.map((item) => (item.id === runId ? nextRun : item))

    return nextPreview
  }

  async function loadInitialRuns(config: { syncSelection?: boolean } = {}) {
    const { syncSelection = true } = config
    loading.value = true
    errorMessage.value = ''

    try {
      const page = await options.listRunsPage({ limit: RUNS_PAGE_SIZE })
      todayRuns.value = runsForShanghaiDay(page.items, new Date()).map(mapRunSummaryToViewModel)

      if (syncSelection) {
        await syncSelectedRun(todayRuns.value)
      }
    } catch (error) {
      errorMessage.value = (error as Error).message
      todayRuns.value = []
      selectedRun.value = null
    } finally {
      loading.value = false
    }
  }

  async function selectRun(run: AnalysisRunViewModel, options?: { force?: boolean }) {
    selectedRun.value = run
    if (run.detailLoaded && !options?.force) {
      selectedRunLoading.value = false
      return
    }

    await hydrateSelectedRun(run.id, options?.force === true)
  }

  async function loadHistoryRuns() {
    const request = ++historyRequest
    const date = selectedDate.value
    historyRuns.value = []
    if (!date) return

    errorMessage.value = ''
    try {
      const page = await options.listRunsPage({ limit: RUNS_PAGE_SIZE, date })
      // Rapid date changes can resolve out of order, including A → B → A.
      if (request !== historyRequest || date !== selectedDate.value) return
      historyRuns.value = page.items.map(mapRunSummaryToViewModel)
      await syncSelectedRun(historyRuns.value)
    } catch (error) {
      if (request === historyRequest && date === selectedDate.value) {
        errorMessage.value = (error as Error).message
      }
    }
  }

  async function renderMarkdownContent(content: string | null) {
    if (!content) {
      return ''
    }

    const cached = markdownCache.get(content)
    if (cached) {
      return cached
    }

    const renderMarkdown = await getMarkdownRenderer()
    const sanitized = renderMarkdown(content)
    markdownCache.set(content, sanitized)
    return sanitized
  }

  async function renderSelectedOutput(run: AnalysisRunViewModel | null) {
    if (!run) {
      renderedOutputHtml.value = ''
      renderedOriginalOutputHtml.value = ''
      renderedRevisedOutputHtml.value = ''
      renderedOutputLoading.value = false
      return
    }

    renderedOutputLoading.value = true
    const [outputHtml, originalHtml, revisedHtml] = await Promise.all([
      renderMarkdownContent(run.output),
      renderMarkdownContent(run.originalOutput),
      renderMarkdownContent(run.revisedOutput),
    ])

    if (selectedRun.value?.id === run.id) {
      renderedOutputHtml.value = outputHtml
      renderedOriginalOutputHtml.value = originalHtml
      renderedRevisedOutputHtml.value = revisedHtml
      renderedOutputLoading.value = false
    }
  }

  watch(
    () => selectedRun.value,
    (run) => {
      void renderSelectedOutput(run)
    },
    { immediate: true },
  )

  return {
    selectedRun,
    selectedRunLoading,
    todayRuns,
    historyRuns,
    selectedDate,
    loading,
    errorMessage,
    renderedOutputHtml,
    renderedOriginalOutputHtml,
    renderedRevisedOutputHtml,
    renderedOutputLoading,
    loadInitialRuns,
    selectRun,
    refreshRunDetail,
    ensureRawToolPreview,
    loadHistoryRuns,
  }
}
