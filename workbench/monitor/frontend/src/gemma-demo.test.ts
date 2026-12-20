import assert from 'node:assert/strict'
import { test } from 'node:test'
import { validAssist } from './gemma-assist.ts'
import { demoGroups } from './gemma-demo.ts'

test('三列各两轮模拟数据独立，计数、专项和缺测遵循辅助卷约束', () => {
  for (const method of ['static', 'gemma', 'codex'] as const) {
    const first = demoGroups(method, 1), second = demoGroups(method, 2)
    assert.notDeepEqual(first.map(g => g.passed), second.map(g => g.passed))
    for (const groups of [first, second]) {
      assert.ok(validAssist({
        id: 'assist-' + 'a'.repeat(32), head: 'b'.repeat(40), timestamp: '2026-01-01T00:00:00+00:00',
        bank_sha256: 'c'.repeat(64), snapshot: 'd'.repeat(64), model: 'gemma:demo', split: 'diagnostic', groups,
      }))
      for (const group of groups) {
        assert.equal(group.calls === 0, method === 'static')
        assert.equal(group.known_tokens === 0, method === 'static')
      }
    }
    first[0].metrics.exact.hits = 0
    assert.notEqual(demoGroups(method, 1)[0].metrics.exact.hits, 0)
    assert.throws(() => demoGroups(method, 3), RangeError)
  }
})

test('默认模拟列覆盖高、低、持平三种对比且切换基准后结果可变', () => {
  const baseline = demoGroups('codex', 1)
  const gemma = demoGroups('gemma', 2)
  const totals = [demoGroups('static', 1), gemma, baseline].map(groups => groups.reduce((sum, g) => sum + g.passed, 0))
  assert.deepEqual(totals, [83, 109, 110])
  assert.ok(gemma[0].passed > baseline[0].passed)
  assert.ok(gemma[0].passed < demoGroups('codex', 2)[0].passed)
  assert.ok(gemma[1].passed < baseline[1].passed)
  assert.deepEqual(gemma[0].metrics.empty, baseline[0].metrics.empty)
})
