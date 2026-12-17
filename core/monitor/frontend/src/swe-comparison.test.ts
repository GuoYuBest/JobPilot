import assert from 'node:assert/strict'
import { test } from 'node:test'
import { compareCases, hasResults, type Picks, readPicks, resolvePicks, savePicks } from './swe-comparison.ts'
import { type Outcome, pairedCases, type SweCase, type SweReport } from './swe-report.ts'

const passed: Outcome = {
  status: 'resolved', elapsed_ms: 10, fixed: 1, retained: 2, input_tokens: 20, output_tokens: 5,
  request_id: null, reason: '通过',
}
const failed: Outcome = { ...passed, status: 'unresolved', retained: 1, reason: '回归失败' }
const row: SweCase = {
  id: 'JP-1', title: '样题', requirement: '修复问题', red: 1, green: 2, base: '1'.repeat(40),
  reference: '2'.repeat(40), direct: passed, platform: failed,
}
const before: SweReport = {
  version: 1, id: 'before', created: '2026-01-01T00:00:00Z', model: 'fixture', cases: [row],
}
const latest: SweReport = {
  ...before, id: 'latest', created: '2026-01-02T00:00:00Z', cases: [{ ...row, direct: null }],
}
const selected: Picks = { left: before.id, right: latest.id }

test('左侧仅选直连，右侧仅选工作台，受阻和异常有记录，待测无记录', () => {
  assert.equal(resolvePicks([], selected), null)
  assert.equal(hasResults(latest, 'direct'), false)
  assert.equal(hasResults(latest, 'platform'), true)
  assert.deepEqual(resolvePicks([latest, before], null), selected)
  const sameRound = { left: latest.id, right: latest.id }
  assert.deepEqual(resolvePicks([latest, before], sameRound), selected)
  assert.deepEqual(resolvePicks([latest], null), { left: '', right: latest.id })
  const direct = { ...before, cases: [{ ...row, platform: null }] }
  assert.deepEqual(resolvePicks([direct], selected), { left: before.id, right: '' })
  const pending = { ...latest, cases: [{ ...row, direct: null, platform: null }] }
  assert.deepEqual(resolvePicks([pending], selected), { left: '', right: '' })
  const partial: SweCase = {
    ...row, direct: { ...passed, status: 'blocked' }, platform: { ...failed, status: 'error' },
  }
  assert.deepEqual(resolvePicks([{ ...latest, cases: [partial] }, before], null), sameRound)
})

test('只存编号，暂缺只回退缺失一侧，旧选择只迁移符合固定方向的一侧', t => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'localStorage', original)
    else Reflect.deleteProperty(globalThis, 'localStorage')
  })
  const store = new Map<string, string>()
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true, value: {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => store.set(key, value),
    },
  })
  assert.equal(readPicks(), null)
  const extra = { ...selected, report: before }
  assert.ok(savePicks(extra))
  assert.deepEqual([...store.values()].map(value => JSON.parse(value)), [selected])
  assert.deepEqual(resolvePicks([latest], readPicks()), { left: '', right: latest.id })
  assert.deepEqual(resolvePicks([before], readPicks()), { left: before.id, right: before.id })
  assert.deepEqual(resolvePicks([latest, before], readPicks()), selected)
  const [key] = store.keys()
  for (const left of ['direct', 'platform']) {
    for (const right of ['direct', 'platform']) {
      store.set(key, JSON.stringify({ left: { id: before.id, arm: left }, right: { id: latest.id, arm: right } }))
      assert.deepEqual(readPicks(), {
        left: left === 'direct' ? before.id : '', right: right === 'platform' ? latest.id : '',
      })
    }
  }
  assert.ok(savePicks({ left: '', right: latest.id }))
  assert.deepEqual(readPicks(), { left: '', right: latest.id })
  assert.ok(savePicks(selected))
  assert.equal(savePicks({ ...selected, left: '../invalid' }), false)
  t.mock.method(localStorage, 'setItem', () => { throw new Error('存储空间不足') })
  assert.equal(savePicks({ ...selected, right: selected.left }), false)
  assert.deepEqual(readPicks(), selected)
  const badChoices = [
    null, { arm: 'direct', id: '' }, { arm: 'other', id: 'a' }, { arm: 'platform', id: 1 },
  ].map(right => JSON.stringify({ ...selected, right }))
  for (const invalid of ['{', '[]', '{}', 'null', '1', ...badChoices]) {
    store.set(key, invalid)
    assert.equal(readPicks(), null)
  }
  Object.defineProperty(globalThis, 'localStorage', { get() { throw new Error('禁用存储') } })
  assert.equal(readPicks(), null)
  assert.equal(savePicks(selected), false)
})

test('固定读取左直连右工作台，按左侧顺序和右侧余项排列，待测和缺题分别标识', () => {
  const left = { ...before, cases: [row, { ...row, id: 'JP-2' }, { ...row, id: 'JP-3' }] }
  const right = { ...latest, cases: [
    { ...row, id: 'JP-4' }, { ...row, id: 'JP-3', title: '新标题' }, { ...row, platform: null },
  ] }
  const rows = compareCases(left, right)
  assert.deepEqual(rows.map(item => [item.id, item.direct, item.platform, item.absent]), [
    ['JP-1', passed, null, undefined], ['JP-2', passed, null, 'right'],
    ['JP-3', passed, failed, undefined], ['JP-4', null, failed, 'left'],
  ])
  assert.deepEqual(pairedCases(rows).map(item => item.id), ['JP-3'])
  assert.deepEqual(compareCases(undefined, undefined), [])
  assert.deepEqual(compareCases(before, undefined), [{ ...row, platform: null, absent: 'right' }])
  assert.deepEqual(compareCases(undefined, before), [{ ...row, direct: null, absent: 'left' }])
  assert.equal(row.direct, passed)
  assert.equal(latest.cases[0].direct, null)
})

test('同号但起点、参考、需求、红绿数任一不同均拆开，未配对结果不进入均值', () => {
  for (const change of [
    { base: '3'.repeat(40) }, { reference: '4'.repeat(40) }, { requirement: '其他需求' },
    { red: 2 }, { green: 3 },
  ]) {
    const other = { ...row, ...change }
    const rows = compareCases(before, { ...latest, cases: [other] })
    assert.deepEqual(rows, [
      { ...row, platform: null, absent: 'right' }, { ...other, direct: null, absent: 'left' },
    ])
    assert.deepEqual(pairedCases(rows), [])
  }
})

test('最新只有工作台时，默认直连优先同一套题且不会覆盖用户指定的单题记录', () => {
  const second = { ...row, id: 'JP-2' }
  const full = { ...before, id: 'full', cases: [row, second] }
  const recent = { ...latest, cases: [...latest.cases, { ...second, direct: null }] }
  const reports = [recent, before, full]
  assert.equal(resolvePicks(reports, null)?.left, full.id)
  assert.equal(resolvePicks(reports, { left: '', right: recent.id })?.left, full.id)
  const choice: Picks = { left: before.id, right: recent.id }
  assert.deepEqual(resolvePicks(reports, choice), choice)
})
