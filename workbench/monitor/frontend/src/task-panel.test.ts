import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import { readTask, type TaskView } from './task-api.ts'
import { blockedReview, id, measuredHistory, other, plan, repairHistory, timestamp, waiting } from './task-fixtures.ts'
import type { Workflow } from './workflow.ts'

const detail = '/api/tasks/' + id
const saved: TaskView = {
  ...waiting,
  revision: 3,
  decision_token: 'saved-fixture',
  pending_clarification: '日期',
  timeline: [{ action: 'supplement', expected_revision: 2, authorized: false, timestamp }],
}
const unconfirmed: TaskView = {
  ...plan,
  revision: 11,
  status: 'unconfirmed',
  question: null,
  task_id: 1,
  completed_ids: [2],
  actions: ['cancel'],
  decision_token: 'unconfirmed-fixture',
  requires_execution_authorization: false,
  timeline: [...plan.timeline, { action: 'confirm', expected_revision: 7, authorized: true, timestamp }],
}

function accepted(revision: number) {
  return Response.json({ request_id: id, action: 'confirm', revision, status: 'ready' }, { status: 202 })
}

async function openTask(t: TestContext, view: TaskView, readStatus = 200, headers?: HeadersInit) {
  const api = {
    view,
    readStatus,
    reply: async (): Promise<Response> => {
      throw Error('连接中断')
    },
  }
  const posts: { path: string; token: string | null; body: unknown }[] = []
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (options.method === 'POST') {
      const token = new Headers(options.headers).get('X-JobPilot-Decision')
      posts.push({ path, token, body: JSON.parse(String(options.body)) })
      return api.reply()
    }
    if (path === '/api/tasks/summaries') return Response.json(api.view.summary ? { [id]: api.view.summary } : {})
    reads.push(path)
    if (path === '/api/tasks') return Response.json([other, id])
    return Response.json(api.view, { status: api.readStatus, headers })
  })
  const ui = await mountMonitor(t, id)
  const panel = () => {
    const section = ui.page.all('section').find((item) => item.attributes.get('aria-label') === '原任务进度')
    assert.ok(section)
    return section
  }
  const button = (name: string) => panel().one('button', name)
  const timeline = () =>
    panel()
      .all('ol')
      .find((list) => list.attributes.get('aria-label') === '人工操作时间线')
      ?.all('li')
      .map((item) => item.textContent) ?? []
  async function authorize() {
    const checkbox = panel().one('input')
    assert.equal(checkbox.checked, false)
    assert.ok(button('确认并继续').attributes.has('disabled'))
    checkbox.checked = true
    await ui.fire(checkbox)
    assert.equal(button('确认并继续').attributes.has('disabled'), false)
  }
  function checkHistory() {
    const history = ui.page.one('aside')
    assert.equal(history.one('h2').one('span').textContent, '2')
    const rows = history.all('button').filter((item) => item.attributes.has('aria-current'))
    assert.deepEqual(
      rows.map((row) => row.attributes.get('title')),
      [other, view.summary ? view.summary + ' · ' + id : id],
    )
    assert.equal(rows[1].attributes.get('aria-current'), 'true')
    assert.equal(ui.browser.location.hash, '#request=' + id)
    assert.ok(reads.every((path) => path === '/api/tasks' || path === detail))
    assert.ok(posts.every((post) => post.path === detail + '/decisions'))
  }
  checkHistory()
  return { ...ui, api, posts, reads, panel, button, timeline, authorize, checkHistory }
}

for (const view of [waiting, { ...plan, status: 'ready', question: null } as const, unconfirmed]) {
  test(`历史任务 ${view.status} 只显示核对提示`, async t => {
    const { panel, posts } = await openTask(t, {
      ...view, actions: [], decision_token: null, requires_execution_authorization: false,
    })
    assert.match(panel().textContent, /此任务仅供历史核对/)
    assert.doesNotMatch(panel().textContent, /等待当前步骤|等待进度更新|通过原入口/)
    assert.equal(panel().all('fieldset').length, 0)
    assert.equal(posts.length, 0)
  })
}

test('历史筛选与主状态尊重持久任务，旧结束日志不能把待核实画成完成', async t => {
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/tasks') return Response.json([id])
    if (path === '/api/tasks/summaries') {
      assert.equal(new Headers(options.headers).get('Accept'), 'application/vnd.jobpilot.task-history+json')
      return Response.json({
        summaries: { [id]: '已保存待核实任务' },
        states: { [id]: { revision: unconfirmed.revision, status: 'unconfirmed', delivered: false } },
      })
    }
    assert.equal(path, detail)
    return Response.json({ ...unconfirmed, recent_call: null })
  })
  const { page, pushEvents, fire } = await mountMonitor(t, id)
  const logRows = [id, other].flatMap(request_id => {
    const event = { request_id, timestamp, level: 'INFO', message: '虚构日志' }
    return [
      { ...event, event: 'request.started' },
      { ...event, event: 'request.finished', status: 'routed' },
    ]
  })
  await pushEvents(logRows)
  const list = () => page.one('aside')
  const rows = () => list().all('button').filter(node => node.attributes.has('aria-current'))
  assert.equal(rows().length, 2)
  assert.match(rows().find(node => node.attributes.get('aria-current') === 'true')!.textContent, /当前步骤待核实/)
  const filter = list().one('select')
  filter.value = 'success'
  await fire(filter, 'change')
  assert.equal(rows().length, 1)
  assert.match(rows()[0].attributes.get('title') ?? '', new RegExp(other))
  filter.value = 'unknown'
  await fire(filter, 'change')
  assert.equal(rows().length, 1)
  assert.match(rows()[0].textContent, /当前步骤待核实/)
})

test('等待澄清时展示问题和选项，补充保存后刷新只恢复原任务', async (t) => {
  const { api, fire, refresh, panel, button, posts, checkHistory } = await openTask(t, waiting)
  assert.equal(panel().one('h2').textContent, '等待用户确认')
  assert.match(panel().textContent, /选择日期还是城市？/)
  assert.match(panel().textContent, /确认答复后仅进行只读规划/)
  assert.ok(button('确认并继续').attributes.has('disabled'))
  assert.ok(button('补充说明').attributes.has('disabled'))
  const input = panel().one('textarea')
  input.value = ' 日期 '
  await fire(input, 'input')
  assert.ok(!button('补充说明').attributes.has('disabled'))
  api.view = saved
  api.reply = async () =>
    Response.json({ request_id: id, action: 'supplement', revision: 3, status: 'waiting_confirmation' })
  await fire(button('补充说明'), 'click', 2)
  assert.deepEqual(posts, [
    {
      path: detail + '/decisions',
      token: waiting.decision_token,
      body: { action: 'supplement', expected_revision: 2, clarification: '日期' },
    },
  ])
  assert.match(panel().textContent, /补充已保存，仍需确认/)
  checkHistory()
  const draft = panel().one('textarea')
  draft.value = '未保存的说明'
  await fire(draft, 'input')
  assert.match(panel().textContent, /请先保存新增说明/)
  assert.ok(button('确认并继续').attributes.has('disabled'))
  await refresh()
  checkHistory()
  assert.equal(posts.length, 1)
  assert.match(panel().textContent, /已保存的补充\s*日期/)
  assert.match(panel().one('ol').textContent, /第 2 版补充说明/)
  assert.equal(panel().one('textarea').value, '')
  assert.equal(button('确认并继续').attributes.has('disabled'), false)
})

test('已创建的关联修复显示来源且首次确认只请求规划', async t => {
  const ready: TaskView = { ...waiting, revision: 1, status: 'ready', question: null,
    summary: '修复工作台前端开工签收能力缺口', repair_source_request_id: other, actions: ['confirm', 'cancel'] }
  const { api, panel, fire, button, posts } = await openTask(t, ready)
  assert.equal(panel().one('a', '查看修复来源任务').attributes.get('href'), '#request=' + other)
  assert.equal(posts.length, 0)
  assert.equal(panel().all('input').length, 0)
  api.reply = async () => accepted(2)
  await fire(button('确认并继续'))
  assert.deepEqual(posts.map(post => post.body), [{ action: 'confirm', expected_revision: 1, authorize_execution: false }])
})

test('任务详情接受旧数据并拒绝自身或非完整编号作为修复来源', async t => {
  let data: unknown = waiting
  t.mock.method(globalThis, 'fetch', async () => Response.json(data))
  const signal = new AbortController().signal
  assert.deepEqual(await readTask(id, signal), waiting)
  for (const repair_source_request_id of [id, '#request=' + other, null]) {
    data = { ...waiting, repair_source_request_id }
    await assert.rejects(readTask(id, signal))
  }
})

test('已保存答复只能确认只读规划，连续点击和 202 后的同版本都不能再次确认', async (t) => {
  const { api, fire, panel, button, posts, timeline, checkHistory } = await openTask(t, saved)
  api.view = {
    ...waiting,
    revision: 4,
    status: 'ready',
    question: null,
    actions: ['confirm', 'cancel'],
    timeline: plan.timeline,
  }
  api.reply = async () => accepted(4)
  assert.equal(panel().all('input').length, 0)
  await fire(button('确认并继续'), 'click', 2)
  assert.equal(posts.length, 1)
  assert.equal(posts[0].token, saved.decision_token)
  assert.deepEqual(posts[0].body, { action: 'confirm', expected_revision: 3, authorize_execution: false })
  assert.match(panel().textContent, /确认已受理/)
  assert.doesNotMatch(panel().textContent, /分派完成|已交付/)
  assert.ok(button('确认并继续').attributes.has('disabled'))
  assert.equal(timeline().length, 2)
  assert.match(timeline()[1], /第 3 版确认并继续仅只读规划/)
  checkHistory()
})

test('核对当前计划后明确授权，刷新清除勾选，提交期间禁止重复操作，回读仅标记已有回执', async (t) => {
  const { api, fire, refresh, authorize, panel, button, posts, timeline, checkHistory } = await openTask(
    t,
    plan,
  )
  assert.match(panel().textContent, /展示日期.*桌面监测台.*显示日期/s)
  assert.match(panel().one('label').textContent, /第 7 版.*授权测试工程师、前端开发/)
  assert.equal(panel().all('details').length, 2)
  assert.ok(
    panel()
      .all('details')
      .every((item) => item.attributes.has('open')),
  )
  await authorize()
  await refresh()
  assert.equal(posts.length, 0)
  await authorize()
  let resolve!: (response: Response) => void
  const receipt = new Promise<Response>((done) => {
    resolve = done
  })
  api.reply = () => receipt
  await fire(button('确认并继续'), 'click', 2)
  assert.ok(panel().one('fieldset').attributes.has('disabled'))
  assert.ok(button('重新读取任务').attributes.has('disabled'))
  assert.match(panel().textContent, /正在提交决定/)
  assert.equal(timeline().length, 2)
  api.view = unconfirmed
  await act(async () => resolve(accepted(8)))
  assert.equal(posts.length, 1)
  assert.equal(posts[0].token, plan.decision_token)
  assert.deepEqual(posts[0].body, { action: 'confirm', expected_revision: 7, authorize_execution: true })
  assert.equal(panel().one('h2').textContent, '当前步骤待核实')
  assert.match(panel().textContent, /勿重复执行/)
  assert.match(timeline()[2], /第 7 版确认并继续授权执行/)
  await refresh()
  checkHistory()
  assert.equal(posts.length, 1)
  assert.match(panel().textContent, /第 11 版 · 执行子任务 T1 · 已完成修复 0 \/ 3 轮/)
  assert.match(panel().textContent, /展示日期.*桌面监测台.*显示日期/s)
  assert.match(panel().textContent, /已完成 1 \/ 2/)
  const tasks = panel()
    .all('ol')
    .find((list) => list.attributes.get('aria-label')?.includes('子任务'))
  assert.ok(tasks)
  assert.match(tasks.all('li')[0].textContent, /T1.*前置 · T2未确认/)
  assert.match(tasks.all('li')[1].textContent, /T2.*已保存完成回执.*已完成/)
  assert.equal(timeline().length, 3)
  assert.deepEqual(
    panel()
      .one('fieldset')
      .all('button')
      .map((node) => node.textContent),
    ['取消任务'],
  )
})

test('达上限后按批次合并审查回执，不生成第四轮修复，取消后不提示继续', async t => {
  const task = blockedReview()
  const { panel, api, posts, fire, button } = await openTask(t, task)
  assert.equal(panel().one('h2').textContent, '等待人工介入')
  assert.match(panel().textContent, /退回项 T2 · 前端开发 · 展示.*请人工核对/s)
  const history = () => panel().all('section').find(n => n.attributes.get('aria-label') === '缺陷退回记录')!
  assert.equal(history().all('details').length, 4)
  assert.deepEqual(history().all('details').map(n => n.attributes.has('open')), [true, false, false, false])
  assert.match(history().textContent, /第 4 次退回只读审查涉及 T2、T3需人工介入.*第 3 次退回独立测试 T1涉及 T2已收到修复回执/s)
  assert.equal(history().textContent.split('前后端对空日期').length, 2)
  assert.doesNotMatch(panel().textContent, /第 4 轮/)
  assert.deepEqual(panel().one('fieldset').all('button').map(node => node.textContent), ['取消任务'])
  assert.equal(panel().all('input').length, 0)
  api.view = { ...task, revision: 25, status: 'cancelled', actions: [], decision_token: null, question: null }
  await fire(button('重新读取任务'))
  assert.match(panel().textContent, /不再启动后续步骤/)
  assert.doesNotMatch(panel().textContent, /需人工介入|请人工核对|待修复/)
  assert.equal(posts.length, 0)
})

test('部分修复只标剩余目标，审查说明冲突、缺失或任务读取失败时不猜原因', async t => {
  const base = blockedReview()
  const batch = { ...base.defect_batches[3], pending_ids: [3] }
  const task: TaskView = { ...base, phase: 'task', task_id: 3, completed_ids: [2], status: 'failed',
    question: null, stop_reason: 'agent_error', actions: [], decision_token: null, repair_rounds: 0,
    defect_batches: [batch], receipts: base.receipts.slice(-2).map(row => ({ ...row, round: 0 })) }
  const { panel, api, posts, fire, button } = await openTask(t, task)
  assert.match(panel().textContent, /退回项 T3 · 后端开发 · 返回日期.*角色调用异常.*尚无完成回执　T3/s)
  const [first, second] = task.receipts
  for (const receipts of [[first], [first, { ...second, message: '不同说明' }]]) {
    api.view = { ...task, revision: api.view.revision + 1, receipts }
    await fire(button('重新读取任务'))
    assert.match(panel().textContent, /无法核实具体原因/)
  }
  api.readStatus = 503
  await fire(button('重新读取任务'))
  assert.match(panel().textContent, /当前状态无法核实.*任务读取失败，当前内容可能不完整/s)
  assert.doesNotMatch(panel().textContent, /退回项 T3|请先核对该阶段|无法核实具体原因/)
  assert.equal(posts.length, 0)
})

test('独测退回按测试项和轮次定位纯文本，复验完成后归入历史', async t => {
  const { task } = repairHistory()
  task.receipts.find(row => row.kind === 'test')!.message = '<b>日期错误</b>'
  const { panel, posts } = await openTask(t, task)
  const history = panel().all('section').find(n => n.attributes.get('aria-label') === '缺陷退回记录')!
  assert.match(history.textContent, /第 1 次退回独立测试 T1涉及 T2已收到修复回执.*<b>日期错误<\/b>/)
  assert.equal(history.all('b').length, 0)
  assert.ok(history.all('details').every(n => !n.attributes.has('open')))
  assert.doesNotMatch(history.textContent, /待修复|人工介入/)
  assert.equal(posts.length, 0)
})

test('原任务记录的停止原因优先于通用提示，重读不重试执行', async (t) => {
  const { panel, button, fire, posts } = await openTask(t, { ...unconfirmed, stop_reason: 'monitor_interrupted' })
  assert.match(panel().textContent, /执行监测中断/)
  await fire(button('重新读取任务'))
  assert.match(panel().textContent, /勿重复执行/)
  assert.equal(posts.length, 0)
})

type PageNode = Awaited<ReturnType<typeof mountMonitor>>['page']

function planAfterFlow(page: PageNode) {
  const panels = page.one('main').all('div')
  const detailPanel = panels.find(block => block.attributes.get('data-dock-panel') === 'detail')!
  const details = detailPanel.all('section').find(block => block.attributes.get('class') === 'plan-details dock-plan')!
  assert.deepEqual(details.all('details').map(section => section.attributes.get('id')), ['plan-document', 'plan-tasks'])
  const logPanel = panels.find(block => block.attributes.get('data-dock-panel') === 'logs')!
  assert.equal(logPanel.one('section').attributes.get('id'), 'events')
  return details
}

function checkEmptyPlan(container: PageNode) {
  const sections = container.all('details')
  assert.deepEqual(sections.map(item => item.attributes.get('id')), ['plan-document', 'plan-tasks'])
  assert.deepEqual(sections.map(item => item.one('summary').textContent), ['需求文档', '子任务与回执'])
  assert.match(sections[0].textContent, /暂无需求文档/)
  assert.match(sections[1].textContent, /暂无子任务/)
  for (const item of sections) assert.doesNotMatch(item.textContent, /已完成|0\s*\/\s*0|脱敏摘要|读取失败/)
  return sections
}

async function expandSection(section: PageNode) {
  assert.ok(!section.attributes.has('open'))
  Object.assign(section, { open: true })
  await act(async () => { section.dispatchEvent(new Event('toggle')) })
  assert.ok(section.attributes.has('open'))
}

test('无日志的待澄清任务保留两个独立可展开的空标签', async (t) => {
  const { panel, posts } = await openTask(t, waiting)
  const [doc, tasks] = checkEmptyPlan(panel())
  await expandSection(doc)
  await expandSection(tasks)
  assert.ok(doc.attributes.has('open'))
  assert.equal(posts.length, 0)
})

test('同一计划区分项目经理建议与实际调用，缺失、零值和推理升级分别展示', async (t) => {
  const { panel, posts } = await openTask(t, {
    ...plan,
    dispatch: {
      difficulty: 'L2', risk: 'medium', strategy: 'single', reason: '只需前端展示',
      assignments: [
        { task_id: 2, effort: 'low', locations: [3, 1] },
        { task_id: 1, effort: 'medium', locations: [] },
        { task_id: 0, effort: 'high', locations: [] },
      ],
    },
    dispatch_runs: [
      { role: 'project_manager', phase: 'breakdown', task_id: null, model: null, effort: null,
        escalated: false, context_chars: null, reused_reads: null, eligible_reads: null },
      { role: 'frontend_developer', phase: 'repair', task_id: 2, model: 'fixture', effort: 'high',
        escalated: true, context_chars: 123, reused_reads: 0, eligible_reads: 2 },
    ],
  })
  const tasks = panel().all('details')[1]
  assert.match(tasks.textContent, /项目经理建议 · 难度 L2 · 中风险 · 单项.*只需前端展示/)
  assert.match(tasks.textContent, /只读审查 · 建议推理 high/)
  assert.match(tasks.textContent, /T1.*建议推理 medium.*前置 · T2.*T2.*建议推理 low · 上下文位置 #3、#1/)
  const rows = tasks.one('table').all('tr').slice(1)
  assert.deepEqual(rows.map(row => row.all('td').map(cell => cell.textContent)), [
    ['任务拆分', '项目经理', '—', '—', '—', '— / —'],
    ['T2 · 修复', '前端开发', 'fixture', 'high · 已升级', '123', '0 / 2'],
  ])
  assert.equal(posts.length, 0)
})

test('角色工具明细区分完整命中、部分复用、零毫秒和未执行步骤', async (t) => {
  const { panel, posts } = await openTask(t, {
    ...plan,
    dispatch_runs: [{
      role: 'frontend_developer', phase: 'task', task_id: 2, model: 'fixture', effort: 'high',
      escalated: false, context_chars: 123, reused_reads: 1, eligible_reads: 4,
      read_stats: {
        full: 1, cold: 0, partial: 2, failed: 0, changed: 1, uncovered: 0, manifest_changes: 0,
        file_reuses: 4, ast_reuses: 1, search_reuses: 1, section_reuses: 2,
      },
      read_quality: { observed: 3, repeated: 2, complete: 1, truncated: 1 },
      read_recovery: {
        file: 1, batch: 2, search: 1, line: 0, original_chars: 23000, returned_chars: 7200,
        body_chars: 12400, repeated_chars: 400, continuations: 1, continued: 1, retruncated: 0,
        continuation_chars: 4700, estimated_tokens: 1175, opened: 3, closed: 1,
      },
      read_followup: { confirmed: 2, resumed: 1, overlap: 1, same_file: 0, search: 0, other: 0, failed: 0, no_read: 1 },
      tool_timings: { read_batches: 2, read_ms: 12, preflight_calls: 1, preflight_ms: 0,
        lint_calls: 0, lint_ms: 0, typecheck_calls: 0, typecheck_ms: 0, tests_calls: 1, tests_ms: 100 },
    }],
  })
  const text = panel().one('table').textContent
  assert.match(text, /完整命中 1 · 部分复用 2 · 无候选 0 · 旧结果失效 1/)
  assert.match(text, /截断率 33.3%（1\/3） · 重复读取率 66.7%（2\/3） · 有效覆盖率 33.3%（1\/3）/)
  assert.match(text, /文件 4 · 片段 2 · 检索 1 · 语法树 1/)
  assert.match(text, /单段过长 1 · 批次限额 2 · 搜索 1 · 超长行 0 · 已返回 7,200 \/ 23,000 字符/)
  assert.match(text, /工具原文（引用压缩前）.*12,400 字符 · 完全重复 400 字符/)
  assert.match(text, /续读成功.*100.0%（1\/1） · 再次截断 0 次 · 未补齐 2 个区间 · 返回 4,700 字符 · 估算 1,175 Token/)
  assert.match(text, /签发后首批搜读（3 个编号）.*按编号续读 1 · 同文件行号相交 1 · 同文件其他读取 0 · 仅搜索 0 · 其他读取 0 · 全部失败 0 · 无后续搜读 1/)
  assert.match(text, /CLI 确认下发.*2\/3 个续读编号/)
  assert.match(text, /只读批次 2 次 \/ 12 ms · 验证预检 1 次 \/ 0 ms · pytest 1 次 \/ 100 ms/)
  assert.doesNotMatch(text, /Ruff|mypy/)
  assert.equal(posts.length, 0)
})

test('仅测试计划可以建议并行，不补审查、调用或执行授权', async (t) => {
  const { panel, posts } = await openTask(t, {
    ...plan,
    tasks: plan.tasks.map(row => ({ ...row, role: 'test_engineer', dependsOn: [] })),
    dispatch: {
      difficulty: 'L1', risk: 'low', strategy: 'parallel', reason: '两个独立检查',
      assignments: [1, 2].map(task_id => ({ task_id, effort: 'low', locations: [] })),
    },
    dispatch_runs: [],
  })
  const tasks = panel().all('details')[1]
  assert.match(tasks.textContent, /低风险 · 并行.*两个独立检查.*并行仅为建议，当前按依赖顺序调用/)
  assert.doesNotMatch(tasks.textContent, /只读审查|实际调用记录|已并行/)
  assert.equal(panel().one('input').checked, false)
  assert.equal(posts.length, 0)
})

test('独立提出的测试请求由测试角色执行，task 阶段显示为测试', async (t) => {
  const { panel } = await openTask(t, {
    ...unconfirmed,
    tasks: plan.tasks.map(row => ({ ...row, role: 'test_engineer' })),
    dispatch: {
      difficulty: 'L1', risk: 'low', strategy: 'serial', reason: '按依赖顺序测试',
      assignments: [1, 2].map(task_id => ({ task_id, effort: 'low', locations: [] })),
    },
    dispatch_runs: [
      { role: 'test_engineer', phase: 'task', task_id: 2, model: 'fixture', effort: 'low',
        escalated: false, context_chars: 40, reused_reads: 1, eligible_reads: 2 },
    ],
  })
  const record = panel().all('details')[1].one('table').all('tr')[1]
  assert.deepEqual(record.all('td').map(cell => cell.textContent), ['T2 · 测试', '测试工程师', 'fixture', 'low', '40', '1 / 2'])
})

function isCallNode(node: { attributes: Map<string, string> }) {
  const className = node.attributes.get('class') ?? ''
  return className.startsWith('stage agent ') || className.startsWith('agent-stage-step ')
}


test('仅快照也有分轮流程图，选中修复后日志增量与轮转不串到别的调用', async (t) => {
  const { task, events } = repairHistory()
  const { page, fire, pushEvents, posts } = await openTask(t, task)
  const repairId = task.dispatch_runs[4].agent_call_id!
  const button = () => page.all('button').find(node =>
    isCallNode(node) && node.textContent.includes('第1轮修复'))!
  assert.match(page.textContent, /流程仅展示已保存的调用/)
  assert.equal(page.all('button').filter(n => isCallNode(n)).length, 10)
  await fire(button())
  assert.match(page.one('h3', '前端开发 · T2 · 第1轮修复').textContent, /第1轮修复/)
  const logs = () => page.all('button').find(node => node.textContent.trim() === '查看相关日志')!
  assert.ok(logs().attributes.has('disabled'))
  await pushEvents(events)
  assert.equal(button().attributes.get('aria-pressed'), 'true')
  await fire(logs())
  const table = page.all('table').find(node => node.attributes.get('class') === 'event-table')!
  assert.equal(table.one('tbody').all('tr').length, 6)
  await fire(page.one('button', 'tool.completed'))
  assert.ok(page.one('pre').textContent.includes(repairId))
  assert.ok(page.all('button').some(n => n.attributes.get('aria-label')?.includes(repairId) &&
    n.attributes.get('aria-expanded') === 'true'))
  await pushEvents(events.filter(e => e.agent_call_id !== repairId))
  assert.match(page.textContent, /没有匹配的日志/)
  assert.equal(posts.length, 0)
})

test('单项计划的需求文档有快照即显示已保存，日志到达后不等待执行回执或补拆分节点', async t => {
  const { task, events } = repairHistory()
  const runs = task.dispatch_runs.filter(run => run.phase !== 'breakdown')
  const { page, fire, pushEvents, posts } = await openTask(t, {
    ...task, dispatch_runs: runs,
  })
  const rows = () => page.all('button').filter(n => isCallNode(n))
  const manager = () => rows().filter(n => n.attributes.get('aria-label')?.startsWith('项目经理 ·'))
  assert.equal(manager().length, 1)
  assert.match(manager()[0].textContent, /需求文档.*文档已保存/)
  await fire(manager()[0])
  const details = () => page.all('section').find(n => n.attributes.get('class') === 'panel details')!
  assert.match(details().textContent, /文档已保存.*仅有任务快照/)
  await pushEvents(events.filter(e => !e.agent_call_id || runs.some(run => run.agent_call_id === e.agent_call_id)))
  assert.equal(manager().length, 1)
  assert.match(manager()[0].textContent, /需求文档.*文档已保存/)
  assert.match(details().textContent, /文档已保存.*总 Token102/)
  assert.equal(posts.length, 0)
})

test('按次查看用量和重叠耗时，工具可往返原调用，切换修复轮次不串用量', async t => {
  const { task, events } = measuredHistory()
  const { page, fire, pushEvents, posts } = await openTask(t, task)
  const details = () => page.all('section').find(n => n.attributes.get('class') === 'panel details')!
  const repair = (n: number) => page.all('button').find(node =>
    isCallNode(node) && node.textContent.includes('第' + n + '轮修复'))!
  await fire(repair(1))
  assert.match(details().textContent, /仅有任务快照.*没有本次调用的 Token/)
  await fire(details().one('button', '耗时'))
  assert.match(details().textContent, /整链耗时—.*只读批次 · 1 次12 ms.*验证预检 · 1 次0 ms.*pytest · 1 次100 ms/)
  assert.doesNotMatch(details().textContent, /Ruff|mypy/)
  await pushEvents(events)
  assert.match(details().textContent, /整链耗时3.60 s模型累计 · 2 次3.40 s工具累计 · 2\/2 次132 ms/)
  await fire(details().one('button', '用量'))
  assert.match(details().textContent, /总 Token15,490输入缓存命中率76.7%.*15,000 \/ 490缓存输入11,500未缓存输入3,500其中推理输出250/)
  await fire(details().one('button', '工具 2'))
  assert.match(details().textContent, /完整命中 1.*read_batch.*12 ms.*pytest.*校验未通过.*item_2.*120 ms/)
  await fire(details().one('ol').all('button')[1])
  assert.match(details().textContent, /失败原因校验未通过.*调用编号item_2.*退出码1.*节点耗时120 ms/)
  await fire(details().one('button', '前端开发 · T2 · 第1轮修复'))
  await fire(details().one('button', '信息'))
  assert.match(details().textContent, /角色调用 ID/)
  await fire(repair(2))
  assert.match(details().textContent, /总 Token116输入缓存命中率—.*缓存输入—未缓存输入—/)
  assert.doesNotMatch(details().textContent, /15,490|76.7%/)
  assert.equal(posts.length, 0)
})

test('已知旧快照暂停重读，事件刷新也不重试，手动读取恢复后才允许操作', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { panel, api, fire, button, reads, pushEvents, posts } = await openTask(t, waiting, 503,
    { 'X-JobPilot-Snapshot': 'missing-dispatch-history' })
  assert.match(panel().textContent, /历史快照缺少调用记录.*暂停自动重读/)
  assert.equal(panel().all('fieldset').length, 0)
  const initial = reads.filter(path => path === detail).length
  await pushEvents([{ request_id: id, timestamp, event: 'request.finished', status: 'routed',
    message: '已分派', level: 'INFO' }])
  await act(async () => t.mock.timers.tick(20000))
  assert.equal(reads.filter(path => path === detail).length, initial)
  api.readStatus = 200
  await fire(button('重新读取任务'))
  assert.equal(panel().one('h2').textContent, '等待用户确认')
  assert.equal(reads.filter(path => path === detail).length, initial + 1)
  assert.equal(posts.length, 0)
})

test('初次读取原任务失败时两个标签均提示失败，重读成功才显示空计划', async (t) => {
  const { panel, api, fire, button, posts } = await openTask(t, waiting, 503)
  assert.match(panel().textContent, /503.*快照格式/)
  const sections = panel().all('details')
  assert.deepEqual(sections.map(item => item.one('summary').textContent), ['需求文档', '子任务与回执'])
  for (const item of sections) {
    await expandSection(item)
    assert.match(item.textContent, /读取失败/)
    assert.doesNotMatch(item.textContent, /暂无需求文档|暂无子任务|已完成|脱敏摘要/)
  }
  assert.equal(panel().all('fieldset').length, 0)
  api.readStatus = 200
  await fire(button('重新读取任务'))
  checkEmptyPlan(panel())
  assert.equal(posts.length, 0)
})

test('执行流程下只展示一份原计划，流程更新时重读完整内容，返工撤回旧回执', async (t) => {
  const { page, panel, api, reads, posts, pushWorkflow } = await openTask(t, unconfirmed)
  const progress: Workflow = {
    request_id: id, document: { goal: '脱敏主题' }, stages: [{ stage: 'document', status: 'completed' }],
    tasks: unconfirmed.tasks.map(item => ({
      ...item, title: '脱敏标题', acceptance: '脱敏条件', status: item.id === 1 ? 'running' : 'completed',
    })),
  }
  await pushWorkflow(progress, true)
  assert.ok(!page.all('h2').some(heading => heading.textContent === '开发流程'))
  assert.equal(page.all('h2').filter(heading => heading.textContent === '执行流程').length, 1)
  assert.equal(page.all('button').filter(button => button.attributes.get('aria-current') === 'step').length, 1)
  const sections = page.all('summary').filter(row => /需求文档|子任务/.test(row.textContent))
  assert.equal(sections.length, 2)
  assert.equal(panel().all('details').length, 0)
  assert.ok(panel().one('button', '取消任务'))
  const details = planAfterFlow(page)
  assert.deepEqual(details.all('dt').map(item => item.textContent), ['具体目标', '范围与限制', '验收标准'])
  assert.match(details.textContent, /展示日期.*桌面监测台.*显示日期/s)
  assert.doesNotMatch(details.textContent, /脱敏/)
  assert.match(details.textContent, /T1.*运行中.*T2.*已保存完成回执/s)
  const original = details.all('details')
  const readCount = () => reads.filter(path => path === detail).length
  const before = readCount()
  await pushWorkflow({ ...progress, request_id: other })
  assert.equal(readCount(), before)
  api.view = {
    ...unconfirmed, revision: 12, completed_ids: [], task_id: 2, scope: '范围变更',
    dispatch: {
      ...plan.dispatch!,
      assignments: [2, 3, 0].map(task_id => ({ task_id, effort: 'medium', locations: [1] })),
    },
    acceptance: '1. 原有条目\n2. 新条目',
    tasks: [
      { ...unconfirmed.tasks[1], title: '修订页面', priority: 'P1' },
      { ...unconfirmed.tasks[0], id: 3, title: '复测更新', dependsOn: [2] },
    ],
  }
  await pushWorkflow(progress)
  assert.equal(readCount(), before + 1)
  const updated = planAfterFlow(page)
  assert.match(updated.textContent, /范围变更.*1\. 原有条目\n2\. 新条目.*已完成 0 \/ 2.*T2P1修订页面.*T3.*复测更新/s)
  assert.doesNotMatch(updated.textContent, /已保存完成回执|T1|运行中/)
  assert.ok(original.every((node,i) => updated.all('details')[i] === node))
  assert.equal(posts.length, 0)
})

test('已分派评测按原编号展示各轮回执正文，换版后不残留，不执行正文中的标签', async (t) => {
  const completed: TaskView = {
    ...unconfirmed, phase: 'delivery', revision: 13, status: 'completed',
    summary: '仅在独立副本实现对比规模读取',
    completed_ids: [2, 1], task_id: null, repair_rounds: 1, actions: [], decision_token: null,
    defect_batches: [{ test_id: null, target_ids: [2], pending_ids: [] }],
    receipts: [
      { task_id: 2, kind: 'development', round: 0, message: '原始开发信息\n<b>换行</b>' },
      { task_id: 1, kind: 'test', round: 0, message: '首次独立测试' },
      { task_id: 2, kind: 'review', round: 0, message: '不应误收卦符' },
      { task_id: 2, kind: 'repair', round: 1, message: '排除卦符' },
      { task_id: 1, kind: 'test', round: 1, message: '复测通过' },
    ],
  }
  const { page, api, pushWorkflow, posts } = await openTask(t, completed)
  await pushWorkflow({ request_id: id, stages: [] }, true)
  const rows = planAfterFlow(page).all('li')
  assert.equal(rows.length, 2)
  assert.match(rows[0].textContent, /测试回执.*首次独立测试.*测试回执 · 第 1 轮.*复测通过/s)
  assert.doesNotMatch(rows[0].textContent, /开发信息|卦符/)
  assert.ok(rows[1].textContent.includes('原始开发信息\n<b>换行</b>'))
  assert.equal(rows[1].all('b').length, 0)
  assert.match(rows[1].textContent, /审查回执.*不应误收卦符.*修复回执 · 第 1 轮.*排除卦符/s)
  assert.doesNotMatch(rows[1].textContent, /复测通过|已保存完成回执/)
  api.view = { ...completed, revision: 14, receipts: [] }
  await pushWorkflow({ request_id: id, stages: [] })
  assert.doesNotMatch(planAfterFlow(page).textContent, /开发信息|卦符|复测通过/)
  assert.equal(posts.length, 0)
})

test('宿主开工核验随原任务更新，独测通过仍在测试回执中', async (t) => {
  const view: TaskView = {
    ...unconfirmed, status: 'blocked', stop_reason: 'preflight_unverified',
    actions: [], decision_token: null, completed_ids: [2, 1], task_id: null,
    receipts: [{ task_id: 1, kind: 'test', round: 0, message: '业务独测通过' }],
    preflight_checks: [{ task_id: 2, verified: false }],
  }
  const { panel, api, refresh, posts } = await openTask(t, view)
  const rows = () => panel().all('details').find(item => item.attributes.get('id') === 'plan-tasks')!.all('li')
  assert.match(rows()[0].textContent, /测试回执.*业务独测通过/s)
  assert.doesNotMatch(rows()[0].textContent, /宿主开工核验/)
  assert.match(rows()[1].textContent, /宿主开工核验\s*待核实/)
  assert.doesNotMatch(rows()[1].textContent, /业务独测通过/)

  api.view = { ...view, revision: 12, preflight_checks: [{ task_id: 2, verified: true }] }
  await refresh()
  assert.match(rows()[1].textContent, /宿主开工核验\s*已核验/)
  assert.doesNotMatch(rows()[1].textContent, /宿主开工核验\s*待核实/)
  api.view = { ...view, revision: 13, preflight_checks: [] }
  await refresh()
  assert.doesNotMatch(panel().textContent, /宿主开工核验/)
  assert.match(rows()[0].textContent, /业务独测通过/)
  assert.equal(posts.length, 0)
})

test('开工签收能力不足时提示停止，未显示独测回执', async (t) => {
  const view: TaskView = {
    ...unconfirmed, status: 'blocked', stop_reason: 'preflight_unsupported',
    actions: [], decision_token: null, completed_ids: [], receipts: [],
  }
  const { panel, posts } = await openTask(t, view)
  assert.match(panel().textContent, /当前角色或工具通道无法签收开工测试/)
  assert.doesNotMatch(panel().textContent, /独测回执已保留/)
  assert.equal(posts.length, 0)
})

test('同一任务退出和重返日志窗口时保留各自的展开状态', async (t) => {
  const { page, panel, pushWorkflow } = await openTask(t, unconfirmed)
  await pushWorkflow({ request_id: id, stages: [] }, true)
  const doc = planAfterFlow(page).all('details')[0]
  await expandSection(doc)
  await pushWorkflow({ request_id: other, stages: [] }, true)
  assert.deepEqual(panel().all('details').map(item => item.attributes.has('open')), [true, false])
  await pushWorkflow({ request_id: id, stages: [] }, true)
  assert.deepEqual(planAfterFlow(page).all('details').map(item => item.attributes.has('open')), [true, false])
})

test('待授权时图下明细自动展开，授权仍在原任务面板，计划清空后仅保留空标签', async (t) => {
  const { page, panel, api, posts, pushWorkflow } = await openTask(t, plan)
  await pushWorkflow({ request_id: id, stages: [] }, true)
  assert.ok(planAfterFlow(page).all('details').every(section => section.attributes.has('open')))
  assert.deepEqual(planAfterFlow(page).all('summary').map(row => row.textContent),
    ['需求文档', '子任务与回执 · 已完成 0 / 2'])
  assert.equal(panel().one('input').checked, false)
  api.view = { ...waiting, revision: plan.revision + 1 }
  await pushWorkflow({ request_id: id, stages: [] })
  checkEmptyPlan(planAfterFlow(page))
  assert.doesNotMatch(page.textContent, /展示日期|检查格式/)
  assert.equal(panel().all('details').length, 0)
  assert.equal(posts.length, 0)
})

test('未收到新事件时按期刷新子任务，旧版本不得覆盖新计划', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { panel, api, posts } = await openTask(t, unconfirmed)
  api.view = { ...unconfirmed, revision: 12, completed_ids: [1,2], task_id: null, phase: 'review' }
  await act(async () => t.mock.timers.tick(3000))
  assert.match(panel().textContent, /第 12 版.*已完成 2 \/ 2/s)
  api.view = unconfirmed
  await act(async () => t.mock.timers.tick(3000))
  assert.match(panel().textContent, /第 12 版.*当前状态无法核实.*已完成 2 \/ 2/s)
  assert.equal(panel().all('fieldset').length, 0)
  assert.equal(posts.length, 0)
})

test('只有日志的请求从空计划更新为唯一一份脱敏摘要，再清空时移除旧内容', async (t) => {
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/tasks/summaries') return Response.json({})
    assert.equal(path, '/api/tasks')
    return Response.json([])
  })
  const { page, pushWorkflow } = await mountMonitor(t, id)
  const empty: Workflow = { request_id: id, stages: [] }
  await pushWorkflow(empty, true)
  const [doc, tasks] = checkEmptyPlan(planAfterFlow(page))
  await expandSection(tasks)
  const summary: Workflow = {
    ...empty, document: { goal: '模拟主题' },
    tasks: [{ ...plan.tasks[1], title: '任务摘要', status: 'pending' }],
  }
  await pushWorkflow({ ...summary, tasks: [] })
  assert.equal(doc.one('summary').textContent, '需求文档 · 脱敏摘要')
  assert.match(doc.textContent, /模拟主题/)
  assert.equal(tasks.one('summary').textContent, '子任务与回执')
  assert.match(tasks.textContent, /暂无子任务/)
  await pushWorkflow({ ...summary, document: { goal: '   ' } })
  assert.equal(doc.one('summary').textContent, '需求文档')
  assert.match(doc.textContent, /暂无需求文档/)
  assert.doesNotMatch(doc.textContent, /模拟主题/)
  assert.equal(tasks.one('summary').textContent, '子任务与回执 · 1 · 脱敏摘要')
  assert.match(tasks.textContent, /任务摘要/)
  await pushWorkflow(summary)
  assert.deepEqual(page.all('summary').filter(row => /脱敏摘要/.test(row.textContent)).map(row => row.textContent),
    ['需求文档 · 脱敏摘要', '子任务与回执 · 1 · 脱敏摘要'])
  assert.match(planAfterFlow(page).textContent, /模拟主题.*任务摘要/s)
  assert.doesNotMatch(planAfterFlow(page).textContent, /暂无需求文档|暂无子任务/)
  await pushWorkflow(empty)
  assert.deepEqual(checkEmptyPlan(planAfterFlow(page)).map(item => item.attributes.has('open')), [false, true])
  assert.doesNotMatch(page.textContent, /模拟主题|任务摘要/)
})

test('待核实时拒绝取消不发送，同意取消保留已完成项和未知结果，不显示任务成功', async (t) => {
  const { api, browser, fire, panel, button, posts, timeline, checkHistory } = await openTask(t, unconfirmed)
  browser.confirm = () => false
  await fire(button('取消任务'))
  assert.equal(posts.length, 0)
  browser.confirm = () => true
  api.view = {
    ...unconfirmed,
    revision: 12,
    status: 'cancel_requested',
    decision_token: null,
    actions: [],
    timeline: [
      ...unconfirmed.timeline,
      { action: 'cancel', expected_revision: 11, authorized: false, timestamp },
    ],
  }
  api.reply = async () =>
    Response.json({ request_id: id, action: 'cancel', revision: 12, status: 'cancel_requested' })
  await fire(button('取消任务'))
  checkHistory()
  assert.equal(posts.length, 1)
  assert.deepEqual(posts[0].body, { action: 'cancel', expected_revision: 11 })
  assert.equal(posts[0].token, unconfirmed.decision_token)
  assert.equal(panel().one('h2').textContent, '已取消后续步骤，当前结果待核实')
  assert.match(panel().textContent, /已取得的结果保留，已执行的操作不会回滚/)
  assert.doesNotMatch(panel().textContent, /分派完成|已交付/)
  assert.match(panel().textContent, /已完成 1 \/ 2/)
  assert.equal(panel().all('fieldset').length, 0)
  assert.equal(timeline().length, 4)
  assert.match(timeline()[3], /第 11 版取消任务/)
})

for (const [status, reason] of [
  [409, /版本、答复或任务状态已冲突/],
  [403, /来源、版本令牌或权限不允许/],
] as const) {
  test(`过期确认返回 ${status} 时回读原任务，清除授权，不回显正文或追加时间线`, async (t) => {
    const { api, fire, authorize, panel, button, posts, reads, timeline, checkHistory } = await openTask(
      t,
      plan,
    )
    await authorize()
    const previous = timeline()
    const before = reads.length
    api.reply = async () => Response.json({ detail: '错误正文' }, { status })
    api.view = {
      ...plan,
      decision_token: 'rotated-fixture',
      ...(status === 409 && { revision: 8, scope: '更新后的范围' }),
    }
    await fire(button('确认并继续'))
    checkHistory()
    assert.equal(posts.length, 1)
    assert.equal(posts[0].token, plan.decision_token)
    assert.deepEqual(reads.slice(before), [detail])
    assert.deepEqual(timeline(), previous)
    const alert = panel()
      .all('div')
      .find((node) => node.attributes.get('role') === 'alert')
    assert.ok(alert)
    assert.match(alert.textContent, reason)
    assert.doesNotMatch(panel().textContent, /错误正文|fixture|确认已受理/)
    if (status === 409) assert.match(panel().textContent, /第 8 版.*更新后的范围/s)
    assert.equal(panel().one('input').checked, false)
    assert.ok(button('确认并继续').attributes.has('disabled'))
  })
}

test('取消时连接中断且回读 503，隐藏操作，手动重读仅根据新快照显示取消', async (t) => {
  const { api, fire, panel, button, posts, reads, timeline, checkHistory } = await openTask(t, waiting)
  api.readStatus = 503
  const before = reads.length
  await fire(button('取消任务'))
  assert.match(panel().textContent, /操作结果待核实/)
  assert.match(panel().textContent, /任务读取失败，当前状态无法核实/)
  assert.doesNotMatch(panel().textContent, /任务已取消|已取消后续步骤/)
  assert.equal(panel().all('fieldset').length, 0)
  assert.equal(timeline().length, 0)
  api.readStatus = 200
  api.view = {
    ...waiting,
    revision: 3,
    status: 'cancelled',
    question: null,
    actions: [],
    decision_token: null,
    timeline: [{ action: 'cancel', expected_revision: 2, authorized: false, timestamp }],
  }
  await fire(button('重新读取任务'))
  checkHistory()
  assert.equal(posts.length, 1)
  assert.deepEqual(posts[0].body, { action: 'cancel', expected_revision: 2 })
  assert.deepEqual(reads.slice(before), [detail, detail])
  assert.equal(panel().one('h2').textContent, '任务已取消')
  assert.equal(panel().all('fieldset').length, 0)
  assert.equal(timeline().length, 1)
  assert.match(timeline()[0], /第 2 版取消任务/)
  assert.doesNotMatch(panel().textContent, /当前状态无法核实|操作结果待核实|已交付/)
})
