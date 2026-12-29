import type { ApiDetail, DiagnosticMetric, NewsSourceDiagnostic, RawToolPreview, TradeDetail } from '../../types.ts'

export interface AnalysisRunViewModel {
  interrupted?: boolean
  id: number
  analysisType: string
  startTime: string
  endTime: string | null
  duration: string
  status: string
  apiCalls: number
  tradeCount: number
  inputTokens: string
  outputTokens: string
  totalTokens: string
  apiDetails: ApiDetail[]
  rawToolPreviews: RawToolPreview[]
  tradeDetails: TradeDetail[]
  output: string | null
  originalOutput: string | null
  revisedOutput: string | null
  hasConsistencyRevision: boolean
  summary: string
  detailLoaded: boolean
  sourceDiagnostics: NewsSourceDiagnostic[]
  jin10BaseUrl: string | null
  jin10SourceSummary: string | null
  jin10DiagnosisText: string | null
  jin10Metrics: DiagnosticMetric[]
  jin10FailureReason: string | null
  selfSelectAdditions: SelfSelectChange[]
  selfSelectRemovals: SelfSelectChange[]
  executionSummary: ExecutionSummaryViewModel | null
  backendExecutionReport: BackendExecutionReportViewModel | null
  runActions: RunActionViewModel[]
}

export interface BackendExecutionReportViewModel {
  overallStatus: string
  overallStatusText: string
  overallTone: ActionTone
  verified: boolean
  trades: Array<{ symbol: string, action: string, quantity: number, statusText: string, tone: ActionTone }>
  cancels: Array<{ orderId: string, stockCode: string | null, statusText: string, tone: ActionTone }>
  watchResults: Array<{ audit:string, symbol: string, query: string, status: string, statusText: string, tone: ActionTone, reason: string }>
  selfSelects: Array<{ query: string, statusText: string, tone: ActionTone }>
  notCalledClaims: Array<{ action: string, target: string }>
  blockedActions: Array<{ toolName: string, actionType: string, reason: string, target?:string, writeAttempts?:number }>
  unresolvedActions: Array<{ symbol: string, action: string, quantity: number, reason: string }>
  unresolvedCount: number
  missingRequiredTools: string[]
  blockReasons?: string[]
  marketReason?: string | null
  analysis?: {status:string, phase:string, notes:string[], noAction:boolean}
  dataValidationPassed: boolean
}

export interface ExecutionSummaryViewModel {
  totalPlanned: number
  totalExecuted: number
  fullyExecuted: boolean
  unresolvedCount: number
  statusCounts: Array<{ key: string, label: string, value: number, tone: ActionTone }>
  errorMessage: string | null
}

export interface RunActionViewModel {
  id: number
  sequenceNo: number
  title: string
  toolLabel: string
  toolName: string
  status: string
  statusText: string
  tone: ActionTone
  resultSummary: string | null
  errorMessage: string | null
  argumentsText: string | null
  plannedText: string | null
  executedText: string | null
  attempts: RunActionAttemptViewModel[]
}

export interface RunActionAttemptViewModel {
  id: number
  attemptNo: number
  status: string
  statusText: string
  tone: ActionTone
  summary: string
  errorMessage: string | null
  finishedAt: string | null
}

export type ActionTone = 'neutral' | 'running' | 'success' | 'warning' | 'error'

export interface SelfSelectChange {
  action: 'add' | 'remove'
  target: string
  rawQuery: string
}
