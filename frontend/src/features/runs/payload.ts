export function formatJsonBlock(value: unknown) {
  if (!value || typeof value !== 'object') {
    return null
  }
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

export function getStringValue(value: unknown) {
  const text = String(value ?? '').trim()
  return text || null
}

export function getObjectValue(value: unknown) {
  return isRecord(value) ? value : null
}

export function getNumberValue(value: unknown) {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    return null
  }
  return value
}

export function getApiToolText(name: string) {
  const mapping: Record<string, { label: string, summary: string }> = {
    mx_get_positions: { label: '获取持仓', summary: '读取当前账户持仓与仓位分布。' },
    mx_get_balance: { label: '获取资产', summary: '读取账户总资产、现金和收益情况。' },
    mx_get_orders: { label: '获取委托', summary: '读取近期委托和成交记录，用于判断交易状态。' },
    mx_get_self_selects: { label: '获取自选', summary: '读取当前自选股列表，辅助观察候选标的。' },
    mx_query_market: { label: '查询行情', summary: '获取目标股票的实时行情和基础市场数据。' },
    mx_search_news: { label: '搜索资讯', summary: '查询相关新闻或公告，辅助判断市场事件影响。' },
    mx_screen_stocks: { label: '筛选股票', summary: '按条件筛选候选标的，缩小分析范围。' },
    mx_manage_self_select: { label: '管理自选', summary: '增删自选股，维护后续关注列表。' },
    mx_moni_trade: { label: '提交模拟交易', summary: '向模拟交易系统提交买入或卖出指令。' },
    mx_moni_cancel: { label: '撤销委托', summary: '撤销尚未完成的模拟委托单。' },
  }
  return mapping[name] ?? { label: name || '未命名调用', summary: '执行一次系统或妙想工具调用。' }
}
