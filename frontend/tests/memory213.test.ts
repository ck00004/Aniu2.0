import test from 'node:test'
import assert from 'node:assert/strict'
import { useMemories } from '../src/composables/useMemories.ts'
import { api } from '../src/services/api.ts'
import type { MemoryItem } from '../src/types.ts'

function example(): MemoryItem {
  return { id: 7, version: 3, category: 'strategy', content: '示例', reason: null,
    created_at: '', updated_at: '', support_days: [], counter_days: [] }
}

test('分类筛选在追加分页时保留，切换分类后从第一页加载', async (t) => {
  const calls: unknown[] = []
  t.mock.method(api, 'listMemories', async (options: unknown) => {
    calls.push(options)
    return { total: 21, items: [example()] }
  })
  const m = useMemories()
  m.category.value = 'strategy'
  await m.loadMemories()
  await m.loadMoreMemories()
  m.category.value = 'execution'
  await m.refreshCurrentTab()
  assert.deepEqual(calls, [
    { category: 'strategy', limit: 20, offset: 0, query: undefined },
    { category: 'strategy', limit: 20, offset: 20, query: undefined },
    { category: 'execution', limit: 20, offset: 0, query: undefined },
  ])
})

test('登记验证使用编辑时的版本号和后端确认日期，保留人工等级', async (t) => {
  const item = example()
  const m = useMemories()
  m.memories.value = [item]
  m.openEvidence(item)
  t.mock.method(api, 'recordMemoryEvidence', async (id: number, payload: unknown) => {
    assert.equal(id, item.id)
    assert.deepEqual(payload, { expected_version: 3, run_id: 17, note: '独立样本', verdict: 'counter' })
    return { support_days: [], counter_days: ['2026-12-23'] }
  })
  Object.assign(m.evidence.value!, { run: '17', verdict: 'counter', note: '独立样本' })
  await m.saveEvidence()
  assert.equal(m.evidence.value, null)
  assert.deepEqual(m.memories.value[0]?.counter_days, ['2026-12-23'])
  assert.equal(m.memories.value[0]?.version, 3)
})

test('空依据不提交，版本冲突不显示验证成功', async (t) => {
  const m = useMemories()
  m.openEvidence(example())
  let calls = 0
  t.mock.method(api, 'recordMemoryEvidence', async () => {
    calls++
    throw new Error('版本冲突')
  })
  await m.saveEvidence()
  assert.equal(calls, 0)
  Object.assign(m.evidence.value!, { run: '17', note: '独立依据' })
  await m.saveEvidence()
  assert.equal(calls, 1)
  assert.match(m.errorMessage.value, /版本冲突/)
  assert.ok(m.evidence.value)
  assert.equal(m.noticeMessage.value, '')
})
