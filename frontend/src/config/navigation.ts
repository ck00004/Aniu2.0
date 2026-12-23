export interface AppNavItem {
  id: string
  name: string
  path: string
}

export const appNavigation: AppNavItem[] = [
  { id: 'overview', name: '账户总览', path: '/overview' },
  { id: 'tasks', name: 'AI 分析', path: '/tasks' },
  { id: 'research', name: '研究工作台', path: '/research' },
  { id: 'chat', name: 'AI 聊天', path: '/chat' },
  { id: 'memories', name: '记忆梦境', path: '/memories' },
  { id: 'schedule', name: '定时任务', path: '/schedule' },
  { id: 'settings', name: '系统设置', path: '/settings' },
]
