import assert from 'node:assert/strict'
import { test } from 'node:test'
import { roleComparison, stageComparison } from './swe-breakdown.ts'
import { type Outcome, pairedCases, type SweCase } from './swe-report.ts'
import { type ToolCounts, type ToolTurn } from './swe-tools.ts'

type Category = Exclude<keyof ToolCounts, 'total'>
type Response = ToolTurn['responses'][number]
function response(input: number, cached: number, ...actions: Category[][]): Response {
  const stages = new Set(actions.flat())
  return {
    stage: stages.size > 1 ? 'mixed' : actions[0]?.[0] ?? 'final',
    elapsed_ms: 5, input_tokens: input, cached_input_tokens: cached, output_tokens: 1,
    tools: actions.map(stages => ({
      stages, actions: [], kind: 'commandExecution', status: 'completed',
      elapsed_ms: 1, timing: 'reported', output_bytes: null, output_chars: null, estimated_tokens: null,
    })),
  }
}
function result(...turns: ToolTurn[]): Outcome {
  const rows = turns.flatMap(turn => turn.responses)
  const counts: ToolCounts = { total: 0, search: 0, read: 0, edit: 0, verify: 0, other: 0 }
  const stages = new Map<string, NonNullable<Outcome['stages']>[number]>()
  for (const { tools, stage, elapsed_ms, input_tokens, cached_input_tokens, output_tokens } of rows) {
    const sum = stages.get(stage) ?? { stage, responses: 0, elapsed_ms: 0, input_tokens: 0,
      cached_input_tokens: 0, output_tokens: 0 }
    sum.responses++
    sum.elapsed_ms += elapsed_ms
    sum.input_tokens += input_tokens
    sum.cached_input_tokens += cached_input_tokens
    sum.output_tokens += output_tokens
    stages.set(stage, sum)
    counts.total += tools.length
    for (const tool of tools) for (const key of tool.stages) counts[key]++
  }
  return {
    tool_counts: counts, stages: [...stages.values()],
    status: 'resolved', fixed: 1, retained: 1, request_id: null, reason: '通过',
    elapsed_ms: rows.length * 5, output_tokens: rows.length,
    input_tokens: rows.reduce((n, row) => n + row.input_tokens, 0), tool_trace: turns,
  }
}

const item: SweCase = {
  id: 'A', title: '测试', requirement: '示例', base: '1'.repeat(40), reference: '2'.repeat(40), red: 1, green: 1,
  direct: result({ role: 'direct', responses: [
    response(30, 12, ['read', 'search'], ['search']), response(10, 8, ['search'], ['read']), response(0, 0),
  ] }),
  platform: result(
    { role: 'intent', responses: [response(10, 2)] },
    { role: 'project_manager', responses: [
      response(20, 5, ['search', 'read']), response(15, 1), response(8, 0, ['other', 'verify', 'read']),
    ] },
    { role: 'project_manager', responses: [response(0, 0, ['search'])] },
  ),
}
const single = {
  ...item, id: 'B', direct: result({ role: 'direct', responses: [response(0, 0)] }),
  platform: result({ role: 'intent', responses: [response(0, 0)] }),
}

test('固定十阶段，单项计数包含组合调用，互斥响应按输入加权且全程去重', () => {
  const stats = stageComparison(pairedCases([item, single]))
  assert.equal(stats.measured.paired, 2)
  assert.equal(stats.traced.paired, 2)
  assert.deepEqual(stats.rows.map(row => row.label),
    ['检索', '阅读', '检索与阅读', '修改', '测试', '检查', '组合验证', '其他组合', '无工具响应', '其他操作'])
  const [search, read, both, edit, , , validation, , final] = stats.rows
  assert.deepEqual(both.direct, {
    responses: 1, input: 20, cached: 10, uncached: 10, output: 1, total: 21, hitRate: 0.5, elapsed: 5,
  })
  assert.deepEqual(search.tools, { direct: 1.5, platform: 1 })
  assert.deepEqual(read.tools, { direct: 1, platform: 1 })
  assert.deepEqual(both.tools, { direct: 2, platform: 0.5 })
  assert.deepEqual(edit.tools, { direct: 0, platform: 0 })
  assert.equal(search.direct, null)
  assert.equal(validation.direct, null)
  assert.equal(validation.platform?.total, 4.5)
  assert.equal(final.direct?.hitRate, null)
  for (const side of ['direct', 'platform'] as const) {
    for (const field of ['responses', 'input', 'output', 'elapsed', 'total'] as const) {
      assert.equal(stats.rows.reduce((sum, row) => sum + (row[side]?.[field] ?? 0), 0), stats.overall[side]?.[field])
    }
  }
  assert.deepEqual(stats.overall.tools, { direct: 2, platform: 1.5 })
})

test('验证拆成测试和检查，子类优先于旧动作，同时含两类归组合验证，其他复合归其他组合', () => {
  const tests = response(10, 0, ['verify']), check = response(11, 0, ['verify'])
  tests.tools[0].actions = ['python -m pytest']
  check.tools[0].actions = ['python -m pytest']
  check.tools[0].subtypes = ['typecheck']
  const combo = response(12, 0, ['verify'])
  combo.tools[0].subtypes = ['tests', 'lint', 'build']
  const results = result({ role: 'direct', responses: [tests, check, combo, response(13, 0, ['edit', 'read'])] })
  const { rows } = stageComparison(pairedCases([{ ...item, direct: results }]))
  assert.deepEqual(rows.slice(4, 8).map(row => row.tools.direct), [2, 2, 1, 1])
  assert.deepEqual(rows.slice(4, 8).map(row => row.direct?.input), [10, 11, 12, 13])
})

test('角色按调用计合计，首响按每个调用重置，缺少缓存字符信息不补零', () => {
  const rows = roleComparison(pairedCases([item, single]))
  assert.deepEqual(rows.map(row => [row.label, row.calls, row.responses, row.tools, row.firstUncached]), [
    ['Codex 直连', 2, 4, 4, 18], ['JobPilot 工作台', 4, 6, 3, 23],
    ['意图识别', 2, 2, 0, 8], ['项目经理', 2, 4, 3, 15],
  ])
  assert.equal(rows[2].prefix, null)
  assert.deepEqual(rows.map(row => row.readStreak), [2, 1, 0, 1])
  assert.equal(rows[3].repeated, null)
  assert.equal(rows[3].elapsed, 20)
  assert.equal(rows[3].total, 47)
  assert.equal(rows[3].share, 47 / 59)
  assert.equal(rows[1].total, rows[2].total! + rows[3].total!)
})

test('旧报告各侧独立使用已判的原有阶段，无法拆出的组合不补零', () => {
  const skipped = [
    { ...item, direct: { ...item.direct!, stages: null, tool_trace: null, tool_counts: null } },
    { ...item, platform: null }, { ...item, direct: { ...item.direct!, status: 'blocked' as const } },
  ]
  const partial = stageComparison([single, ...skipped])
  assert.equal(partial.measured.direct.results.length, 2)
  assert.equal(partial.measured.platform.results.length, 3)
  assert.equal(partial.measured.paired, 1)
  assert.equal(partial.overall.comparable, false)
  const legacy = { ...item, platform: { ...item.platform!, tool_trace: null } }
  const stats = stageComparison(pairedCases([legacy]))
  assert.equal(stats.traced.paired, 0)
  assert.equal(stats.rows[0].tools.platform, 2)
  assert.equal(stats.rows[2].tools.platform, null)
  assert.equal(stats.rows[2].comparable, false)
  assert.equal(stats.overall.platform?.total, 58)
  const roles = roleComparison(pairedCases([legacy]))
  assert.equal(roles[1].calls, null)
  assert.equal(roles[1].firstUncached, null)
  assert.equal(roles[1].total, 58)
})

test('工具计数独立按本侧覆盖计算，局部缺测不能当作零次稀释组合', () => {
  const old = { ...item, id: 'old', platform: { ...item.platform!, tool_counts: null, tool_trace: null } }
  const stats = stageComparison(pairedCases([item, old]))
  assert.equal(stats.counted.paired, 1)
  assert.equal(stats.traced.paired, 1)
  assert.equal(stats.overall.comparable, true)
  assert.equal(stats.overall.toolsComparable, false)
  assert.deepEqual(stats.rows[0].tools, { direct: 3, platform: 2 })
  assert.deepEqual(stats.overall.tools, { direct: 4, platform: 3 })
  assert.equal(stats.rows[2].tools.direct, 4)
  assert.equal(stats.rows[2].platform, null)
  assert.equal(stats.rows[2].tools.platform, null)
  assert.equal(stats.rows[2].direct?.total, 42)
  assert.equal(stats.rows[2].comparable, false)
})

test('历史角色只有缓存调用记录时保留已知计数与字符数，不拿输入冒充角色总 Token', () => {
  const platform: Outcome = {
    ...single.platform, tool_trace: null,
    cache_calls: [{
      role: 'intent', responses: 1, first_elapsed_ms: 5, first_input_tokens: 0,
      first_cached_input_tokens: 0, input_tokens: 0, cached_input_tokens: 0,
      cache_write_input_tokens: null, prompt_chars: 100, prefix_chars: 0, repeated_chars: 0,
    }],
  }
  const [direct, summary, intent] = roleComparison(pairedCases([{ ...single, platform }]))
  assert.equal(direct.calls, 1)
  assert.equal(summary.total, 1)
  assert.equal(intent.label, '意图识别')
  assert.equal(intent.total, null)
  assert.equal(intent.tools, null)
  assert.equal(intent.readStreak, null)
  assert.equal(intent.elapsed, null)
  assert.equal(intent.prefix, 0)
  assert.equal(intent.hitRate, null)
  assert.equal(intent.firstUncached, 0)
})
