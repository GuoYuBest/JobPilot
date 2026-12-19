import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  callLabel,
  cliStatus,
  clockTime,
  entryName,
  logFacts,
  logMessage,
  logSource,
  matchesLog,
  matchesRequest,
  stepCaption,
  stepTitle,
  title,
  tokens,
  toolCaller,
  toolList,
} from './labels.ts'
import { buildTraces, type LogEvent, type Step } from './trace.ts'

const event: LogEvent = {
  timestamp: '2026-01-01T11:12:13+08:00',
  request_id: 'test',
  event: 'agent.created',
  message: '创建',
  role: 'backend_developer',
  level: 'INFO',
}

test('角色按调用显示轮次及结果，仅快照也有记录，旧节点保留原状', () => {
  const [trace] = buildTraces([event])
  const legacy = trace.steps[0]
  const repair = {
    ...legacy, id: 'repair', agentCallId: 'b'.repeat(32), events: [], startedAt: '',
    call: { label: 'T2 · 第1轮修复', result: '已存回执' },
  }
  assert.equal(stepTitle(legacy), '后端开发')
  assert.equal(callLabel(legacy), '未见调用记录')
  assert.equal(stepTitle(repair), '后端开发 · T2 · 第1轮修复')
  assert.equal(stepCaption(repair, trace), '已存回执')
  assert.equal(callLabel(repair), '已记录，缺少开始时间')
  assert.equal(callLabel({ ...repair, calledAt: event.timestamp }), '已调用')
})

test('工具按父节点和调用编号显示所属轮次，冲突时不借用其他同角色的标签', () => {
  const [trace] = buildTraces([event])
  const steps = ['首测', '第1轮复测'].map((label, index) => ({
    ...trace.steps[0], id: 'test-' + index, role: 'test_engineer', agentCallId: String(index).repeat(32),
    call: { label: 'T3 · ' + label, result: index ? '已签收' : '发现缺陷' },
  }))
  const tool: Step = {
    ...steps[1], kind: 'tool', call: undefined, parentId: steps[1].id, toolName: 'pytest',
  }
  const linked = { ...trace, steps: [...steps, tool] }
  assert.equal(toolCaller(tool, linked), '测试工程师 · T3 · 第1轮复测')
  assert.equal(stepTitle(tool), 'pytest')
  assert.equal(toolCaller({ ...tool, parentId: steps[0].id }, linked), '测试工程师')
  assert.equal(toolCaller({ ...tool, agentCallId: undefined }, linked), '测试工程师')
  assert.equal(toolCaller({ ...tool, role: event.role }, linked), '后端开发')
})

test('分别展示实例创建、CLI 本轮状态和请求状态', () => {
  const events = ['agent.created', 'codex.requested', 'codex.started', 'turn.completed', 'codex.failed'].map(
    (key) => ({ ...event, event: key }),
  )
  const [created] = buildTraces(events.slice(0, 1))
  assert.equal(cliStatus(created.steps[0]), undefined)
  const [completed] = buildTraces(events.slice(0, -1))
  assert.equal(cliStatus(completed.steps[0]), '本轮完成')
  assert.equal(completed.state, 'unknown')
  const [failed] = buildTraces(events)
  assert.equal(cliStatus(failed.steps[0]), '异常退出')
  assert.equal(title(failed), '开发请求')
  assert.match(stepCaption(failed.steps[0], failed), /未见调用记录/)
})

test('时间不混入时区后缀，缺失指标与有效零值分开显示', () => {
  assert.equal(clockTime(event.timestamp), '11:12:13')
  assert.equal(clockTime('2026-01-01T11:12:13.002000Z'), '11:12:13.002')
  assert.match(logFacts({ ...event, exit_code: 0 }), /退出码 0/)
  const [trace] = buildTraces([event])
  assert.equal(tokens(trace), undefined)
  assert.equal(tokens({ ...trace, inputTokens: 0, outputTokens: 0 }), 0)
})

test('需求和角色直接展示在日志、节点和历史中，不重复接口摘要，区分候选与调用', () => {
  const summary = '展示脱敏后的需求摘要，不留存原文'
  const start: LogEvent = {
    ...event,
    event: 'request.started',
    role: undefined,
    request_summary: summary,
    authorized: false,
    message: '开发请求开始 · ' + summary,
  }
  const frontend = { ...event, role: 'frontend_developer' }
  const rows = [
    start,
    { ...event, event: 'intent.matched', intent: 'execution' },
    { ...frontend, event: 'intent.matched', intent: 'execution' },
    { ...frontend, event: 'agent.reused' },
    { ...event, event: 'agent.started' },
    { ...event, event: 'execution.report', status: 'blocked' },
    { ...event, event: 'request.finished', status: 'unavailable', role: undefined },
  ]
  const [trace] = buildTraces(rows)
  assert.equal(title(trace), summary)
  assert.equal(logFacts(start), '未授权执行')
  assert.deepEqual(rows.map((e) => logMessage(e, trace)), [
    '请求开始 · 脱敏摘要 ' + summary,
    '执行 · 候选角色 后端开发',
    '执行 · 候选角色 前端开发',
    '已复用实例 · 前端开发',
    '实际调用 后端开发 · 开始处理',
    '后端开发 · 执行回执 · 受限',
    '请求结束 · 不可用 · 实际调用 后端开发',
  ])
  assert.equal(stepCaption(trace.steps[0], trace), summary)
  assert.match(stepCaption(trace.steps[1], trace), /候选 后端开发、前端开发/)
  assert.equal(stepCaption(trace.steps.at(-1)!, trace), '不可用 · 实际调用 后端开发')
  assert.ok(matchesRequest(trace, '不留存原文'))
  assert.ok(matchesRequest(trace, '前端开发'))
  assert.ok(matchesRequest(trace, 'backend_developer'))
  assert.ok(matchesLog(rows[1], logMessage(rows[1], trace), '', '候选角色'))
})

test('工具日志按编号补齐具体名称，显示结果与零值，可搜索中文和原字段', () => {
  const command = { ...event, tool: 'command_execution', item_id: 'item_1' }
  const start = { ...command, event: 'tool.started', tool_name: 'Get-Content' }
  const end = { ...command, event: 'tool.completed', exit_code: 0 }
  const [trace] = buildTraces([
    start,
    end,
    { ...command, event: 'tool.completed', exit_code: 2, tool_name: 'rg' },
    { ...event, event: 'tool.unconfirmed', tool: 'file_change', file_count: 0 },
  ])
  const [read, search, edit] = trace.steps
  assert.equal(stepTitle(read), 'Get-Content')
  assert.match(logMessage(start, trace, read), /Get-Content · 开始调用/)
  const message = logMessage(end, trace, read)
  assert.equal(message, '后端开发 · 命令执行 · Get-Content · 已完成')
  assert.equal(stepCaption(read, trace), '已完成 · 退出码 0')
  assert.match(logMessage(search.events[0], trace, search), /rg · 失败/)
  assert.match(logMessage(edit.events[0], trace, edit), /文件变更 · 未确认/)
  assert.equal(stepCaption(edit, trace), '未确认 · 0 个文件')
  assert.equal(toolList(trace.steps), 'Get-Content、rg、文件变更')
  assert.ok(matchesRequest(trace, 'get-content'))
  assert.ok(matchesRequest(trace, '命令执行'))
  for (const term of ['get-content', '后端开发', '命令执行', '退出码 0', 'command_execution', 'exit_code=0']) {
    assert.ok(matchesLog(end, message, logFacts(end), term))
  }
  assert.ok(!matchesLog(end, message, logFacts(end), '失败'))
})

test('旧记录只展示已知类型，不从文案、匹配或实例推测摘要、工具名称和调用结果', () => {
  const [trace] = buildTraces([
    { ...event, event: 'request.started', role: undefined, message: '旧摘要' },
    { ...event, event: 'intent.matched', intent: 'discussion' },
    event,
    { ...event, event: 'tool.started', tool: 'command_execution', message: 'git' },
    { ...event, event: 'request.finished', status: 'error', role: undefined },
  ])
  assert.match(title(trace), /候选 后端开发/)
  assert.equal(logMessage(trace.events[0], trace), '请求开始 · 未记录摘要')
  assert.equal(stepTitle(trace.steps[3]), '命令执行')
  assert.equal(stepCaption(trace.steps[3], trace), '未确认')
  assert.equal(stepCaption(trace.steps[4], trace), '失败 · 实际调用 未见记录')
  assert.ok(!matchesRequest(trace, 'git'))
})

test('按调用编号显示具体操作，失败原因只出现在对应的终态日志和工具详情', () => {
  const command = { ...event, tool: 'command_execution', item_id: 'item_1', tool_name: 'uv' }
  const start = { ...command, event: 'tool.started', tool_action: 'uv run python -m pytest' }
  const failure = { ...command, event: 'tool.failed', exit_code: 1, failure_reason: '权限不足' }
  const [trace] = buildTraces([start, failure])
  const [tool] = trace.steps
  const message = logMessage(failure, trace, tool)
  assert.equal(message, '后端开发 · 命令执行 · uv run python -m pytest · 失败 · 权限不足')
  assert.equal(logMessage(start, trace, tool), '后端开发 · 命令执行 · uv run python -m pytest · 开始调用')
  assert.equal(stepCaption(tool, trace), '失败 · 权限不足 · 退出码 1')
  assert.equal(toolList(trace.steps), start.tool_action)
  for (const term of ['pytest', '权限不足']) {
    assert.ok(matchesRequest(trace, term))
    assert.ok(matchesLog(failure, message, logFacts(failure), term))
  }
  assert.equal(trace.events[1].tool_action, undefined)
  assert.equal(trace.events[0].failure_reason, undefined)
})

test('组合命令在日志中保留操作顺序，概览对操作去重', () => {
  const git = { ...event, tool: 'command_execution', event: 'tool.completed', tool_name: 'git' }
  const [trace] = buildTraces([
    { ...git, tool_action: 'git status、rg' },
    { ...git, tool_action: 'git status、git diff' },
  ])
  assert.equal(toolList(trace.steps), 'git status、rg、git diff')
  assert.match(logMessage(trace.events[1], trace, trace.steps[1]), /git status、git diff · 已完成/)
})

test('只有外壳或退出码的旧日志明确标出缺失信息，区分新事件的未识别原因', () => {
  const old = { ...event, event: 'tool.failed', tool: 'command_execution', tool_name: 'pwsh', exit_code: 1 }
  const recent = { ...old, tool_name: 'git', tool_action: 'git status', failure_reason: '原因未识别' }
  const [trace] = buildTraces([old, recent])
  assert.match(logMessage(old, trace, trace.steps[0]), /pwsh（操作未记录） · 失败 · 原因未记录/)
  assert.equal(stepCaption(trace.steps[0], trace), '失败 · 原因未记录 · 退出码 1')
  assert.match(logMessage(recent, trace, trace.steps[1]), /git status · 失败 · 原因未识别/)
})

test('只使用请求开始事件标注来源，旧记录和缺少开始事件时不推测', () => {
  const started = { ...event, event: 'request.started', role: undefined }
  for (const [entry, expected] of [
    ['chat', 'Codex 对话'],
    ['manual', '直接调用'],
    [undefined, '未标注'],
  ] as const) {
    const start = { ...started, entry }
    const [trace] = buildTraces([start, event])
    assert.equal(trace.entry, entry)
    assert.equal(entryName(trace.entry), expected)
    assert.equal(logSource(start), expected)
  }
  const [partial] = buildTraces([{ ...event, entry: 'chat' }])
  assert.equal(partial.entry, undefined)
  assert.equal(logSource(partial.events[0]), '后端开发')
})
