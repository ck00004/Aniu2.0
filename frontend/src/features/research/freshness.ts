const text: Record<string,string> = {
  review_deferred:'暂缓复核', review_start:'反方开始', review_end:'反方结束', review_short:'预留复核时间不足',
  candidate_ready:'背景候选已形成', superseded:'预热已让位', done:'完成', chunk:'分块', merge:'合并',
  read_only:'已停止补查，本轮只读', start:'开始', research_done:'研究完成', waiting:'等待本时段批次', fetch:'补采资讯',
  decision:'送交主模型', retired:'原草案已作废', renewing:'重新采集', live_refresh:'重采实时数据',
  final:'决策核验', market_expired:'行情已过期', news_expired:'资讯已过期',
  market_short:'行情剩余时间不足', news_short:'资讯剩余时间不足',
  batch_ready:'本时段批次已到达', news_revised:'资讯已修订',
  watch_repair:'自选引用修复', initial:'初次决策', redecision:'重新决策', tool_results:'回传工具结果', empty_retry:'空回复重试',
  required_tools:'补查必需工具', self_select:'自选一致性检查', trade:'交易一致性检查',
  ready:'就绪', pending:'等待中', stale:'已过期', revised:'已修订', failed:'预处理失败',
  partial:'部分可用', unavailable:'无可用来源', interrupted:'服务重启中断',
  before_frame:'重采前', after_frame:'重采后', after_fetch:'补采后',
  historical:'已收盘数据，仅供研究', task:'任务', news:'资讯', phase:'交易阶段', market:'行情', research:'研究快照',
}
export function evidenceLabel(value?:string|null) { return value ? text[value] ?? value : '—' }

export function newsStep(step:{source:string,kind:string,index:number,chunks:number,ms:number,status:string}) {
  const part = step.kind === 'chunk' ? '分块 '+step.index+'/'+step.chunks : '合并'
  return [step.source.toUpperCase(),part,(step.ms/1000).toFixed(2)+' 秒',step.status==='done'?'完成':'未完成'].join(' · ')
}

export function remaining(seconds?:Record<string,number>) {
  return Object.entries(seconds ?? {}).map(([k,v])=>
    evidenceLabel(k)+' '+(v<=0?'已到期':v.toFixed(1)+' 秒')).join(' · ')
}

export function validationMessage(missing:string[], reason?:string|null) {
  const issues: Record<string,string> = {
    expired:'行情已采集，决策或复核时已过期',
    pre_open:'盘前未取得可核验实时行情',
    server_day:'行情服务器日期与本交易日不符或无法确认',
    calendar_unknown:'本地交易日历未确认',
    upstream:'行情上游未返回可核验报价',
    incomplete:'行情覆盖不完整',
    non_trading:'非已知交易日，实时行情不可用',
    watch_changed:'自选清单已变化',
    phase:'任务已跨交易阶段',
    invalid_time:'行情时间无法核验',
  }
  const parts = missing.filter(k=>k!=='gotdx_overview')
  if (reason || missing.includes('gotdx_overview'))
    parts.push((issues[reason ?? ''] ?? '行情核验未通过')+'（gotdx_overview）')
  return (parts.length ? parts.join('、')+'，':'')+'本轮数据核验未通过。'
}

const analysis: Record<string,string> = {
  partial:'部分计划通过', completed:'分析完成', degraded:'数据降级', expired:'证据过期', blocked:'计划已拦截',
}
const phases: Record<string,string> = {
  pre:'盘前', auction:'集合竞价', morning:'上午交易', lunch:'午休', afternoon:'下午交易',
  closed:'盘后', non_trading:'非交易日', unknown:'日历未确认',
}
const diagnostics: Record<string,string> = {
  coverage:'分钟覆盖不足', forming:'含未收盘分钟', quarantined:'异常分钟已隔离', close:'收盘价无效', request_or_format:'请求或格式异常',
  overview:'自选行情', indices:'指数', match:'日期一致', mismatch:'日期不符', invalid:'日期无效', missing:'缺失',
  date:'日期未通过', invalid_code:'无效代码', prev_close:'昨收无效', clock:'时间异常', price:'价格异常',
  malformed:'格式异常', request:'请求异常', heartbeat_failed:'心跳失败', empty_heartbeat:'心跳为空',
  invalid_heartbeat:'心跳无效', busy:'网关繁忙',
}
export const analysisLabel = (key:string) => analysis[key] ?? '分析状态待确认'
export const sessionLabel = (key?:string|null) => phases[key ?? ''] ?? '时段未确认'
export const diagnosticLabel = (key:string) => diagnostics[key] ?? key
