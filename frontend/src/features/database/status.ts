export type Boot = {
  status: 'migrating' | 'ready' | 'failed'
  phase: string
  progress: number
  version: string
  error?: string
}

export type History = {
  version: string
  history: {
    id:number, previous:string, version:string, kind:string, applied_at:string,
    backup:string|null, counts:Record<string,number>
  }[]
}

const phases: Record<string, string> = {
  checking: '识别数据库版本', backup: '创建一致性备份', backup_check: '检查备份完整性',
  inventory: '记录迁移前的数据', schema: '创建缺少的表', repair: '补齐字段与索引',
  backfill: '分批回填历史任务', validate: '核对数据与外键', commit: '提交迁移',
  research: '升级研究数据表', self_select_review: '升级自选股对账和额度统计', schedule_deadline: '升级任务截止时间与记忆分级', restore: '恢复任务与交易意图', ready: '已就绪'
}
const failures: Record<string, string> = {
  space: '可用磁盘空间不足。请为数据库备份及事务日志预留空间。',
  unsupported_version: '当前程序无法识别该数据库版本。请核对程序版本及数据挂载路径。',
  not_aniu: '文件中缺少 Aniu 核心表。请核对数据库路径。',
  integrity: '数据库完整性检查未通过。请检查存储和备份。',
  foreign_key: '发现无法匹配的关联记录，请核对旧库外键。',
  counts: '升级前后行数不一致，迁移已中止。',
  data: '检测到关键记录被更改，迁移已中止。',
  schema: '表结构检查未通过，部分字段无法自动补齐。',
}
export function phaseName(key: string) { return phases[key] ?? '正在检查' }
export function failureText(key?: string) {
  return (key && failures[key]) || '请检查服务端启动日志，排除问题后重启服务。'
}
export function versionName(version:string) {
  return version === 'empty' ? '新建数据库' : version === 'legacy' ? '旧版' : version
}
export function stepName(kind:string) {
  return ({create:'初始化', repair:'结构修复', upgrade:'版本升级'} as Record<string,string>)[kind] ?? '结构变更'
}
