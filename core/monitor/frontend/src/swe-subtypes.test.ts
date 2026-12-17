import assert from 'node:assert/strict'
import { test } from 'node:test'
import { type Outcome, type SweCase, pairedCases, toolComparison } from './swe-report.ts'
import {
  groupKeys, subtypeKeys, subtypeLabels, toolGroups, toolMeans, toolSubtypes, type ToolTurn, traceLabels, traceRows, validTools,
} from './swe-tools.ts'

type Tool = ToolTurn['responses'][number]['tools'][number]
const command: Tool = {
  kind: 'commandExecution', stages: ['search', 'read'], actions: ['rg', 'Get-Content'],
  status: 'completed', elapsed_ms: 12, timing: 'reported', output_bytes: 6, output_chars: 5, estimated_tokens: 2,
}
const mixed = { stage: 'mixed', elapsed_ms: 20, input_tokens: 55, cached_input_tokens: 32, output_tokens: 8 } as const
const counts = { total: 1, search: 1, read: 1, edit: 0, verify: 0, other: 0 }

test('两侧接受旧回执及多标签新回执，拒绝未知、重复、缺失和跨阶段子类', () => {
  for (const side of ['direct', 'platform'] as const) {
    const role = side === 'direct' ? 'direct' : 'project_manager'
    const valid = (extra: object) => validTools(counts, [{
      role, responses: [{ ...mixed, tools: [{ ...command, ...extra }] }],
    }], [{ ...mixed, responses: 1 }], null, side)
    assert.ok(valid({}) && valid({ subtypes: null }))
    assert.ok(valid({ subtypes: ['source', 'config', 'text_search'] }))
    assert.ok(!valid({ subtypes: ['source', 'text_search'], raw: 'x' }))
    for (const subtypes of [
      [], 0, 'source', ['read', 'search'], ['text_search'], ['source', 'text_search', 'patch'],
      ['text_search', 'source', 'source'], ['source', null], ['source', 'constructor'], ['source', '__proto__'],
    ]) assert.ok(!valid({ subtypes }))
  }
})

test('旧标签只做确定分类，子类优先采用已采集值，未显示的阶段保留未细分', () => {
  const classify = (stages: Tool['stages'], ...actions: string[]) => toolSubtypes({ ...command, stages, actions })
  assert.deepEqual(toolSubtypes(command), ['text_search', 'file_read'])
  assert.deepEqual(classify(['read', 'search'], 'Get-Content', 'cat', 'git status'), ['file_read', 'git_read', 'search_other'])
  assert.deepEqual(classify(['search'], 'rg --files', 'git ls-files', 'Get-ChildItem'), ['file_search', 'directory'])
  assert.deepEqual(classify(['edit'], 'Set-Content', 'uv run ruff format'), ['file_edit', 'format'])
  assert.deepEqual(classify(['verify'], 'python -m pytest', 'uv run ruff format --check', 'tsc'), ['tests', 'lint', 'typecheck'])
  assert.deepEqual(classify(['verify'], 'git diff --check', 'npm run build', 'npm run check'), ['diff_check', 'build', 'verify_other'])
  assert.deepEqual(classify(['other'], 'git', 'Get-Command', 'python'), ['git', 'environment', 'other_tool'])
  assert.deepEqual(classify(['read', 'edit', 'verify']), ['read_other', 'edit_other', 'verify_other'])
  assert.deepEqual(toolSubtypes({ ...command, kind: 'fileChange', stages: ['edit'], actions: [] }), ['patch'])
  assert.deepEqual(toolSubtypes({ ...command, kind: 'webSearch', stages: ['search'], actions: [] }), ['web_search'])
  assert.deepEqual(toolSubtypes({ ...command, subtypes: ['source', 'text_search'] }), ['source', 'text_search'])
  assert.deepEqual(toolSubtypes({ ...command, subtypes: null }), toolSubtypes(command))
  for (const key of subtypeKeys) assert.equal(traceLabels[key], subtypeLabels[key])
})

test('混合及单一响应均按子类筛选，保留整次响应用量和原编号，阶段与全程不重复计数', () => {
  const combined: Tool = { ...command, subtypes: ['file_search', 'source', 'document'] }
  const config: Tool = { ...command, stages: ['read'], actions: ['cat'], subtypes: ['config'] }
  const turns: ToolTurn[] = [{ role: 'direct', responses: [
    { ...mixed, tools: [combined, config, command] },
    { ...mixed, stage: 'read', tools: [config] },
  ] }]
  assert.deepEqual(traceRows(turns, 'source')[0].tools, [combined])
  assert.deepEqual(traceRows(turns, 'config').map(row => [row.index, row.tools]), [[1, [config]], [2, [config]]])
  assert.equal(traceRows(turns, 'file_read')[0].response.input_tokens, mixed.input_tokens)
  assert.equal(traceRows(turns, 'patch').length, 0)
  for (const key of ['document', 'source', 'file_search'] as const) {
    assert.equal(toolMeans(turns, key, 1).bytes.value, 6)
  }
  assert.equal(toolMeans(turns, 'read', 1).bytes.value, 24)
  assert.equal(toolMeans(turns, 'commandExecution', 1).calls.value, 4)
  assert.equal(toolMeans(turns, 'total', 1).calls.value, 4)
})

test('工具分组依据已采集子类，旧动作可回退，复合命令每组只计一次', () => {
  const search: Tool = { ...command, stages: ['search'], actions: ['git grep', 'git ls-files', 'rg'] }
  assert.deepEqual([...toolGroups(search)], ['text', 'files', 'vcs'])
  assert.deepEqual([...toolGroups({ ...search, stages: ['search', 'other'] })], ['text', 'files', 'vcs'])
  assert.deepEqual([...toolGroups({ ...command, stages: ['search', 'other'], actions: ['rg', 'python'] })],
    ['text', 'misc'])
  assert.deepEqual([...toolGroups(command)], ['text', 'reading'])
  assert.deepEqual([...toolGroups({ ...command, stages: ['verify'], actions: ['python -m unittest', 'uv lock --check'] })],
    ['testing', 'checking'])
  const both: Tool = { ...command, stages: ['verify'], subtypes: ['lint', 'build', 'tests'] }
  assert.deepEqual([...toolGroups(both)], ['checking', 'testing'])
  const tools: Tool[] = [search, both, { ...command, subtypes: ['document', 'source', 'text_search'] },
    { ...command, stages: ['edit'], subtypes: ['format'] }, { ...command, stages: ['other'], actions: [] }]
  const turns: ToolTurn[] = [{ role: 'direct', responses: [{ ...mixed, tools }] }]
  assert.deepEqual(groupKeys.map(key => traceLabels[key]), [
    '文件查找', '文本检索', '文件读取', '文件修改', 'Git 操作', '测试工具', '代码检查', '其他工具',
  ])
  assert.deepEqual(groupKeys.map(key => toolMeans(turns, key, 1).calls.value), [1, 2, 1, 1, 1, 1, 1, 1])
  assert.equal(toolMeans(turns, 'total', 1).calls.value, 5)
  assert.deepEqual(traceRows(turns, 'checking')[0].tools, [both])
})

test('旧回执无法判断读取的文件种类，新旧子类不比较升降，原始工具与全程仍可比较', () => {
  const recorded: Tool = { ...command, subtypes: ['source', 'text_search'] }
  const outcome = (role: ToolTurn['role'], tool: Tool): Outcome => ({
    status: 'resolved', reason: '通过', request_id: null, fixed: 1, retained: 1,
    elapsed_ms: 20, input_tokens: 55, output_tokens: 8,
    stages: [{ ...mixed, responses: 1 }], tool_counts: counts,
    tool_trace: [{ role, responses: [{ ...mixed, tools: [tool] }] }],
  })
  const item: SweCase = {
    id: 'A', title: '测试', requirement: '示例', base: '1'.repeat(40), reference: '2'.repeat(40), red: 1, green: 1,
    direct: outcome('direct', command), platform: outcome('test_engineer', recorded),
  }
  const { summary } = toolComparison(pairedCases([item]))
  assert.equal(summary('source')?.direct.calls.value, null)
  assert.equal(summary('source')?.platform.calls.value, 1)
  assert.equal(summary('source')?.comparable, false)
  assert.equal(summary('reading')?.comparable, false)
  assert.equal(summary('read')?.comparable, true)
  assert.equal(summary('total')?.comparable, true)
  const fresh = toolComparison(pairedCases([{ ...item, direct: outcome('direct', recorded) }]))
  assert.equal(fresh.summary('config')?.direct.calls.value, 0)
  assert.equal(fresh.summary('source')?.comparable, true)
})
