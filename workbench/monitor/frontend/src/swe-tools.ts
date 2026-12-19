import { type CacheCall, count, validRole } from './swe-cache.ts'
import { isObject } from './workflow.ts'

export const stageLabels = {
  search: '检索', read: '阅读', edit: '修改', verify: '验证', mixed: '混合', other: '其他', final: '无工具',
}
export const toolLabels = {
  commandExecution: '命令', fileChange: '文件修改', mcpToolCall: 'MCP 工具',
  dynamicToolCall: '动态工具', webSearch: '网络搜索', collabAgentToolCall: '协作调用',
}
export const statusLabels = {
  completed: '完成', failed: '失败', declined: '已拒绝', unknown: '状态未知', incomplete: '未完成',
}
export const timingLabels = { reported: '协议返回', observed: '事件间隔' }
const categories = ['search', 'read', 'edit', 'verify', 'other'] as const
const metrics = ['elapsed_ms', 'input_tokens', 'cached_input_tokens', 'output_tokens'] as const
type Category = typeof categories[number]
export const subtypeLabels = {
  file_search: '文件查找', text_search: '文本检索', directory: '目录扫描', web_search: '网络检索', search_other: '检索未细分',
  source: '源码阅读', document: '文档阅读', config: '配置读取', file_read: '文件读取', git_read: 'Git 查询',
  path_check: '路径检查', read_other: '阅读未细分',
  patch: '补丁应用', file_edit: '文件操作', format: '格式化', edit_other: '修改未细分',
  tests: '测试', lint: '静态检查', typecheck: '类型检查', diff_check: '差异检查', build: '构建', verify_other: '验证未细分',
  git: 'Git 操作', environment: '环境操作', other_tool: '其他未细分',
}
type Subtype = keyof typeof subtypeLabels
export const subtypeKeys = Object.keys(subtypeLabels) as Subtype[]
const parentStage: Record<Subtype, Category> = {
  file_search: 'search', text_search: 'search', directory: 'search', web_search: 'search', search_other: 'search',
  source: 'read', document: 'read', config: 'read', file_read: 'read', git_read: 'read', path_check: 'read', read_other: 'read',
  patch: 'edit', file_edit: 'edit', format: 'edit', edit_other: 'edit',
  tests: 'verify', lint: 'verify', typecheck: 'verify', diff_check: 'verify', build: 'verify', verify_other: 'verify',
  git: 'other', environment: 'other', other_tool: 'other',
}
const uncategorized: Record<Category, Subtype> = {
  search: 'search_other', read: 'read_other', edit: 'edit_other', verify: 'verify_other', other: 'other_tool',
}
export function isSubtype(value: unknown): value is Subtype {
  return typeof value === 'string' && Object.hasOwn(subtypeLabels, value)
}
export type Stage = Record<typeof metrics[number], number> & {
  stage: keyof typeof stageLabels; responses: number
}
export type ToolCounts = Record<'total' | Category, number>
export type ToolDetail = {
  kind: keyof typeof toolLabels; stages: Category[]; actions: string[]; status: keyof typeof statusLabels
  subtypes?: Subtype[] | null
  elapsed_ms: number | null; timing: keyof typeof timingLabels | null
  output_bytes: number | null; output_chars: number | null; estimated_tokens: number | null
}
type ToolResponse = Omit<Stage, 'responses'> & { tools: ToolDetail[] }
export type ToolTurn = { role: CacheCall['role']; responses: ToolResponse[] }
export const groupLabels = {
  files: '文件查找', text: '文本检索', reading: '文件读取', changes: '文件修改',
  vcs: 'Git 操作', testing: '测试工具', checking: '代码检查', misc: '其他工具',
}
type ToolGroup = keyof typeof groupLabels
export const groupKeys = Object.keys(groupLabels) as ToolGroup[]
export const traceLabels = { ...stageLabels, ...toolLabels, ...subtypeLabels, ...groupLabels, total: '全程' }
export type TraceStage = keyof typeof traceLabels
export const toolStages = [...categories, 'mixed', 'final'] as const
export const toolKinds = Object.keys(toolLabels) as (keyof typeof toolLabels)[]

// 旧报告只有最多三个白名单动作。仅识别确有记录的操作，不能从读取命令推断文件种类。
function legacyAction(action: string): Subtype {
  if (['rg --files', 'git ls-files'].includes(action)) return 'file_search'
  if (['rg', 'grep', 'Select-String', 'git grep'].includes(action)) return 'text_search'
  if (['ls', 'Get-ChildItem'].includes(action)) return 'directory'
  if (['cat', 'Get-Content'].includes(action)) return 'file_read'
  if (['git show', 'git status', 'git diff', 'git log'].includes(action)) return 'git_read'
  if (['Get-Item', 'Test-Path', 'Get-Location'].includes(action)) return 'path_check'
  if (['Set-Content', 'Add-Content', 'New-Item', 'Remove-Item', 'Move-Item', 'Copy-Item'].includes(action)) return 'file_edit'
  const task = action.replace(/^(?:uv run )?(?:python3? -m )?/, '')
  if (task === 'ruff format') return 'format'
  if (['ruff format --check', 'ruff check', 'npm run lint'].includes(task)) return 'lint'
  if (['pytest', 'unittest', 'npm test', 'npm run test', 'node --test'].includes(task)) return 'tests'
  if (['mypy', 'tsc', 'npx tsc', 'npm run typecheck'].includes(task)) return 'typecheck'
  if (action === 'git diff --check') return 'diff_check'
  if (action === 'npm run build') return 'build'
  if (['npm run check', 'uv lock --check'].includes(action) || task === 'ruff') return 'verify_other'
  if (action === 'git' || action.startsWith('git ')) return 'git'
  if (['Get-Command', 'Get-Process', 'Get-Date', 'Set-Location', 'uv sync', 'npm ci', 'npm install'].includes(action)) return 'environment'
  return 'other_tool'
}

export function toolSubtypes(tool: ToolDetail): Subtype[] {
  if (tool.subtypes) return tool.subtypes
  const found = new Set(tool.actions.map(legacyAction))
  if (tool.kind === 'fileChange') found.add('patch')
  if (tool.kind === 'webSearch') found.add('web_search')
  return tool.stages.flatMap(stage => {
    const matches = [...found].filter(key => parentStage[key] === stage)
    return matches.length ? matches : [uncategorized[stage]]
  })
}

const groupFor: Record<Subtype, ToolGroup> = {
  file_search: 'files', directory: 'files', path_check: 'files', text_search: 'text',
  source: 'reading', document: 'reading', config: 'reading', file_read: 'reading',
  patch: 'changes', file_edit: 'changes', format: 'changes', edit_other: 'changes',
  git_read: 'vcs', git: 'vcs', tests: 'testing', lint: 'checking', typecheck: 'checking',
  diff_check: 'checking', build: 'checking', verify_other: 'checking',
  web_search: 'misc', search_other: 'misc', read_other: 'misc', environment: 'misc', other_tool: 'misc',
}

export function toolGroups(tool: ToolDetail) {
  const groups = new Set(toolSubtypes(tool).map(key => groupFor[key]))
  if (tool.actions.some(action => action === 'git' || action.startsWith('git '))) groups.add('vcs')
  // 旧标签截断后补的“未细分”不代表又执行了其他工具。
  if (!tool.subtypes && groups.size > 1 && !tool.actions.some(action => groupFor[legacyAction(action)] === 'misc')) {
    groups.delete('misc')
  }
  return groups
}

// 分类按工具筛选，混合及无工具按整次响应筛选。编号始终来自原始调用。
export function traceRows(turns: ToolTurn[], stage: TraceStage) {
  return turns.flatMap((turn, i) => turn.responses.flatMap((response, j) => {
    const { tools } = response
    const row = { role: turn.role, call: i + 1, index: j + 1, response, tools }
    if (stage === 'total' || response.stage === stage) return [row]
    if (stage === 'mixed' || stage === 'final') return []
    const matching = tools.filter(tool => {
      if (isSubtype(stage)) return toolSubtypes(tool).includes(stage)
      if (Object.hasOwn(groupLabels, stage)) return toolGroups(tool).has(stage as ToolGroup)
      return tool.kind === stage || tool.stages.some(value => value === stage)
    })
    return matching.length ? [{ ...row, tools: matching }] : []
  }))
}

// 直接遍历每次调用中的工具，避免把多分类命令的耗时和返回量累加多次。
export function toolMeans(turns: ToolTurn[], stage: TraceStage, cases: number) {
  const tools = traceRows(turns, stage).flatMap(row => row.tools)
  // 旧标签只记录有限动作，未识别到具体子类时不能推断该子类为零次。
  const unknown = !tools.length && isSubtype(stage) && turns.some(turn => turn.responses.some(row =>
    row.tools.some(tool => !tool.subtypes && tool.stages.includes(parentStage[stage]))))
  const metric = (read: (tool: ToolDetail) => number | null) => {
    let sum = 0, observed = 0
    for (const tool of tools) {
      const value = read(tool)
      if (value == null) continue
      sum += value
      observed++
    }
    return { value: observed ? sum / cases : null, observed, total: tools.length }
  }
  return {
    calls: { value: !cases || unknown ? null : tools.length / cases, observed: tools.length, total: tools.length },
    failures: metric(t => t.status === 'unknown' || t.status === 'incomplete' ? null : Number(t.status === 'failed')),
    elapsed: metric(t => t.elapsed_ms),
    bytes: metric(t => t.output_bytes),
    estimate: metric(t => t.estimated_tokens),
  }
}

export type ToolMeans = ReturnType<typeof toolMeans>

function validCounts(raw: unknown): raw is ToolCounts {
  if (!isObject(raw) || Object.keys(raw).length !== categories.length + 1
    || !Object.hasOwn(raw, 'total') || !count(raw.total)) return false
  let sum = 0
  for (const kind of categories) {
    const calls = raw[kind]
    if (!Object.hasOwn(raw, kind) || !count(calls) || calls > raw.total) return false
    sum += calls
  }
  return sum >= raw.total
}

function validSubtypes(value: unknown, stages: Category[]) {
  if (value == null) return true
  if (!Array.isArray(value) || !value.length || value.length > subtypeKeys.length
    || !value.every(isSubtype) || new Set(value).size !== value.length) return false
  const parents = new Set(value.map(key => parentStage[key]))
  return parents.size === stages.length && stages.every(stage => parents.has(stage))
}

function validDetail(raw: unknown): raw is ToolDetail {
  if (!isObject(raw) || Object.keys(raw).length !== (Object.hasOwn(raw, 'subtypes') ? 10 : 9)) return false
  const { kind, status, stages, actions, elapsed_ms, timing, output_bytes, output_chars, estimated_tokens } = raw
  if (typeof kind !== 'string' || !Object.hasOwn(toolLabels, kind)
    || typeof status !== 'string' || !Object.hasOwn(statusLabels, status)
    || !Array.isArray(stages) || !stages.length || stages.length > categories.length
    || !stages.every(stage => categories.includes(stage)) || new Set(stages).size !== stages.length
    || !validSubtypes(raw.subtypes, stages)
    || !Array.isArray(actions) || actions.length > (kind === 'commandExecution' ? 3 : 0)
    || !actions.every(label => typeof label === 'string' && label.length <= 37
      && /^[a-zA-Z][a-zA-Z0-9-]*(?: [-a-zA-Z0-9]+)*$/.test(label))
    || new Set(actions).size !== actions.length) return false
  if (timing === null ? elapsed_ms !== null
    : typeof timing !== 'string' || !Object.hasOwn(timingLabels, timing) || !count(elapsed_ms)) return false
  if (output_bytes === null) return output_chars === null && estimated_tokens === null
  return count(output_bytes) && count(output_chars) && count(estimated_tokens)
    && output_chars <= output_bytes && output_bytes <= 4 * output_chars
    && (output_bytes === 0) === (estimated_tokens === 0)
}

function validResponse(row: unknown): row is ToolResponse {
  return isObject(row) && Object.keys(row).length === 6 && typeof row.stage === 'string'
    && Object.hasOwn(stageLabels, row.stage) && Array.isArray(row.tools) && row.tools.length <= 256
    && row.tools.every(validDetail) && count(row.input_tokens) && count(row.cached_input_tokens)
    && row.cached_input_tokens <= row.input_tokens && count(row.elapsed_ms) && count(row.output_tokens)
}

export function validTools(counts: unknown, trace: unknown, stages: Stage[] | null | undefined,
  calls: CacheCall[] | null | undefined, side: 'direct' | 'platform') {
  if (counts == null) return trace == null
  if (!stages?.length || !validCounts(counts)) return false
  if (trace == null) return true
  if (counts.total > 2048 || !Array.isArray(trace) || !trace.length || trace.length > 64
    || (calls && trace.length !== calls.length)) return false
  const pending = new Map(stages.map(row => [row.stage, { ...row }]))
  const remaining = { ...counts }
  let responses = 0
  for (const [index, turn] of trace.entries()) {
    if (!isObject(turn) || Object.keys(turn).length !== 2 || !validRole(turn.role, side)
      || !Array.isArray(turn.responses) || !turn.responses.length || turn.responses.length > 1024) return false
    responses += turn.responses.length
    if (responses > 2048) return false
    let input = 0, cached = 0
    for (const row of turn.responses) {
      if (!validResponse(row) || row.tools.length > remaining.total) return false
      input += row.input_tokens
      cached += row.cached_input_tokens
      const kinds = new Set<Category>()
      for (const tool of row.tools) {
        remaining.total--
        for (const kind of tool.stages) {
          kinds.add(kind)
          remaining[kind]--
        }
      }
      const stage = kinds.size > 1 ? 'mixed' : kinds.values().next().value ?? 'final'
      const expected = pending.get(stage)
      if (row.stage !== stage || !expected) return false
      expected.responses--
      for (const field of metrics) expected[field] -= row[field]
    }
    const call = calls?.[index], first = turn.responses[0]
    if (call && (call.role !== turn.role || call.responses !== turn.responses.length
      || call.first_elapsed_ms !== first.elapsed_ms || call.first_input_tokens !== first.input_tokens
      || call.first_cached_input_tokens !== first.cached_input_tokens
      || call.input_tokens !== input || call.cached_input_tokens !== cached)) return false
  }
  return Object.values(remaining).every(n => n === 0)
    && [...pending.values()].every(row => row.responses === 0 && metrics.every(field => row[field] === 0))
}
