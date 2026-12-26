import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { isDailyDetail, type DailyDetailData } from './daily-detail.ts'
import { mountMonitor } from './monitor-test-page.ts'
import { isDailyReport, type DailyReport, type DailyTask, type DesktopTask } from './daily-report.ts'

function tableFor(page: Awaited<ReturnType<typeof mountMonitor>>['page'], label: string) {
  const tables = page.all('table').filter(table => table.attributes.get('aria-label') === label)
  assert.equal(tables.length, 1, `应有一个 ${label} 表格`)
  return tables[0]
}

const task: DailyTask = {
  request_id: 'a'.repeat(32), summary: '更新列表提示', status: 'completed', phase: 'delivery',
  revision: 12, evidence: 'confirmed', commit_id: 'b'.repeat(40), repair_rounds: 0,
  usage: {
    started: '2026-01-01T00:00:00Z', elapsed_ms: 125000, input_tokens: 1200,
    cached_input_tokens: 950, output_tokens: 43, tool_failures: 2,
  },
}

test('日常任务默认选择最新记录，可按状态和提交筛选，刷新与 SWE 隔离', async t => {
  const reads: string[] = []
  const firstUrl = '/api/daily/' + task.request_id
  const data: DailyReport = {
    items: [task, {
      ...task, request_id: 'c'.repeat(32), status: 'unconfirmed', phase: 'document',
      evidence: 'plan', summary: null, commit_id: null, usage: null,
    }], skipped: 3, legacy_missing_dispatch: 2, log_incomplete: true,
  }
  let failed = false
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (!url.startsWith('/api/daily') && !url.startsWith('/api/swe')) return Response.json([])
    reads.push(url)
    assert.equal(options.method, 'GET')
    if (url === '/api/swe/history') return Response.json({ reports: [], skipped: 0 })
    if (failed) return Response.json({ detail: '模拟私有错误' }, { status: 503 })
    if (url === firstUrl) return Response.json(detail)
    assert.equal(url, '/api/daily')
    return Response.json(data)
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  const go = (hash: string) => act(async () => {
    browser.location.hash = hash
    browser.dispatchEvent(new Event('hashchange'))
  })
  await go('#swe-daily')
  assert.equal(page.one('a', '代码评测').attributes.get('aria-current'), 'page')
  assert.equal(page.one('a', '日常开发').attributes.get('aria-current'), 'page')
  assert.equal(page.one('a', '自建 SWE').attributes.get('href'), '#swe')
  const picker = () => {
    const field = page.all('select').find(node => node.attributes.get('aria-label') === '选择开发任务')
    assert.ok(field)
    return field
  }
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + task.request_id)
  const toolbar = page.all('section').find(node => node.attributes.get('aria-label') === '日常开发任务')
  assert.ok(toolbar)
  assert.equal(toolbar.all('table').length, 0)
  assert.match(page.textContent, /2 份旧版任务快照未记录调用历史.*1 份任务快照无法核实.*监测日志不完整/s)
  assert.doesNotMatch(page.textContent, /3 份任务快照无法核实/)
  const [first, second] = picker().all('option')
  assert.equal(first.attributes.get('value'), task.request_id)
  assert.match(first.textContent, /已核验交付.*#aaaaaaaa.*更新列表提示/s)
  assert.match(second.textContent, /时间未记录.*当前步骤待核实.*#cccccccc/s)
  assert.doesNotMatch(second.textContent, /已核验交付/)
  const overview = tableFor(page, '任务概览')
  const metrics = overview.one('thead').all('th').map(cell => cell.textContent)
  for (const metric of [/总耗时/, /总 Token/, /^输入/, /^缓存输入/, /^非缓存输入/, /^输出/]) {
    assert.ok(metrics.some(label => metric.test(label)), String(metric))
  }
  for (const value of ['2 分 5 秒', '1,243', '1,200', '950', '250', '43']) {
    assert.ok(overview.one('tbody').all('td').some(cell => cell.textContent === value), value)
  }
  assert.deepEqual(reads, ['/api/daily', firstUrl])
  const select = page.all('select').find(node => node.attributes.get('aria-label') === '筛选任务状态')
  assert.ok(select)
  select.value = 'confirmed'
  await fire(select, 'change')
  assert.deepEqual(picker().all('option').map(option => option.attributes.get('value')), [task.request_id])
  assert.deepEqual(reads, ['/api/daily', firstUrl])
  const search = page.all('input').find(node => node.attributes.get('aria-label') === '搜索日常开发任务')
  assert.ok(search)
  search.value = '不匹配的查询'
  await fire(search, 'input')
  assert.ok(picker().attributes.has('disabled'))
  assert.match(page.textContent, /没有符合筛选条件的任务/)
  assert.equal(page.all('a').some(link => link.textContent === '查看运行监测'), false)
  assert.deepEqual(reads, ['/api/daily', firstUrl])
  search.value = 'bbbbbbb'
  await fire(search, 'input')
  assert.equal(picker().attributes.has('disabled'), false)
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + task.request_id)
  for (const query of [task.request_id, '#aaaaaaaa', task.summary!, 'bbbbbbb']) {
    search.value = query
    await fire(search, 'input')
    assert.deepEqual(picker().all('option').map(option => option.attributes.get('value')), [task.request_id])
  }
  assert.deepEqual(reads, ['/api/daily', firstUrl, firstUrl])
  failed = true
  await fire(page.one('button', '刷新任务'))
  assert.match(page.textContent, /读取失败.*保留上次读取的结果.*更新列表提示.*1,243/s)
  assert.doesNotMatch(page.textContent, /模拟私有错误/)
  assert.deepEqual(reads.slice(0, 3), ['/api/daily', firstUrl, firstUrl])
  assert.deepEqual(reads.slice(3).sort(), ['/api/daily', firstUrl].sort())
  await go('#swe')
  assert.equal(page.one('a', '日常开发').attributes.get('href'), '#swe-daily')
  assert.match(page.textContent, /暂无代码评测报告/)
  assert.doesNotMatch(page.textContent, /更新列表提示|日常开发任务读取失败/)
  failed = false
  data.items = []
  await go('#swe-daily')
  assert.match(page.textContent, /暂无可核实的日常开发任务/)
  assert.ok(picker().attributes.has('disabled'))
  assert.deepEqual(reads.slice(-2), ['/api/swe/history', '/api/daily'])
})

const blocked: DailyTask = {
  ...task, request_id: 'c'.repeat(32), summary: '核对受阻任务', status: 'blocked',
  phase: 'task', revision: 5, evidence: 'development', commit_id: null, repair_rounds: 0, usage: null,
}

test('监测链接精确筛选工作台任务并保留地址和状态', async t => {
  const list = '/api/daily'
  const target = { ...blocked, request_id: task.request_id.slice(0, -1) + 'b' }
  const hash = '#request=' + target.request_id
  const missing = '#request=' + 'd'.repeat(32)
  const external = 'https://example.test/' + hash
  const malformed = '#request&foo=bar'
  const reads: string[] = []
  const data: DailyReport = {
    items: [{ ...task, summary: [hash, missing, external, malformed.slice(1), '/docs/setup'].join(' ') }, target],
    skipped: 0, log_incomplete: false,
  }
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (!url.startsWith(list)) return Response.json([])
    reads.push(url)
    assert.equal(options.method, 'GET')
    if (url === list) return Response.json(data)
    if (url === list + '/' + task.request_id) return Response.json(detail)
    assert.equal(url, list + '/' + target.request_id)
    return Response.json({ ...blockedDetail(), task: target })
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe-daily'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const address = browser.location.href
  const search = page.all('input').find(node => node.attributes.get('aria-label') === '搜索日常开发任务')
  const picker = page.all('select').find(node => node.attributes.get('aria-label') === '选择开发任务')
  const state = page.all('select').find(node => node.attributes.get('aria-label') === '筛选任务状态')
  assert.ok(search && picker && state)
  const query = async (value: string) => {
    search.value = value
    await fire(search, 'input')
    assert.equal(browser.location.href, address)
    return picker.all('option').map(option => option.attributes.get('value'))
  }
  const entry = browser.location.origin + browser.location.pathname
  assert.equal(browser.location.pathname, '/')
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + task.request_id)
  assert.deepEqual(await query('/' + hash), [target.request_id])
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), hash)
  const expectedReads = [list, list + '/' + task.request_id, list + '/' + target.request_id]
  assert.deepEqual(reads, expectedReads)
  assert.deepEqual(await query(entry + hash), [target.request_id])
  assert.deepEqual(await query(hash), [target.request_id])
  assert.deepEqual(reads, expectedReads)
  for (const value of ['/' + missing, external, '/other' + hash, entry + 'other' + hash, entry, entry + '#swe-daily',
    '/' + hash + '&request=' + task.request_id, '/#request=%zz', '#request=short', malformed]) {
    await query(value)
    assert.ok(picker.attributes.has('disabled'), value)
    assert.match(page.textContent, /没有符合筛选条件的任务/)
    assert.equal(page.all('a').some(link => link.textContent === '查看运行监测'), false, value)
    assert.deepEqual(reads, expectedReads)
  }
  state.value = 'confirmed'
  await fire(state, 'change')
  await query('/' + hash)
  assert.ok(picker.attributes.has('disabled'))
  assert.match(page.textContent, /没有符合筛选条件的任务/)
  assert.equal(page.all('a').some(link => link.textContent === '查看运行监测'), false)
  assert.deepEqual(reads, expectedReads)
  assert.deepEqual(await query('/docs/setup'), [task.request_id])
})

const timestamp = '2026-01-01T00:00:00Z'
const detail: DailyDetailData = {
  task, log_incomplete: false, stop_reason: null,
  calls: [{
    run: {
      role: 'frontend_developer', phase: 'task', task_id: 1, model: null, effort: null,
      escalated: false, context_chars: null, reused_reads: null, eligible_reads: null, agent_call_id: 'd'.repeat(32),
    },
    role: 'frontend_developer', elapsed_ms: 400, responses: 3, input_tokens: 1200, cached_input_tokens: 950,
    output_tokens: 43, first_input_tokens: 401, first_cached_input_tokens: 300,
  }],
  tools: [{
    name: 'read_batch', role: 'frontend_developer', phase: 'task', agent_call_id: 'd'.repeat(32),
    success: 1, failed: 2, pending: 0, elapsed_ms: 0, reasons: { 工具路径无效: 2 },
  }],
  assistance: {
    gemma: [{
      timestamp, stage: 'material.read', role: 'frontend_developer', status: 'completed',
      tokens: 201, elapsed_ms: 15, before_tokens: 237, after_tokens: 174, lookup: null,
    }, {
      timestamp, stage: 'g', role: 'frontend_developer', status: 'lookup',
      tokens: null, elapsed_ms: null, before_tokens: null, after_tokens: null, lookup: 'miss',
    }, {
      timestamp, stage: 'capture.h.ineligible', role: 'test_engineer', status: 'skipped',
      tokens: null, elapsed_ms: null, before_tokens: null, after_tokens: null, lookup: null,
    }],
    rag: [{
      timestamp, phase: 'task', role: 'frontend_developer', trigger: 'start', result: 'completed',
      latency_ms: 0, provided: false, entries: [], adopted: null,
    }],
    gemma_incomplete: false, rag_incomplete: false,
  },
  acceptance: {
    criteria_count: 3, changed_count: 2,
    checks: [
      { kind: 'test', task_id: 2, status: 'completed', round: 0, verified_tests: 24, frontend_passed: true },
    ], checked_ids: [1, 2], confirmed_at: timestamp,
  },
}

function blockedDetail(): DailyDetailData {
  return {
    ...detail, task: blocked, log_incomplete: true, stop_reason: 'invalid_receipt',
    calls: [], tools: [],
    assistance: { gemma: [], rag: [], gemma_incomplete: true, rag_incomplete: true },
    acceptance: {
      criteria_count: null, changed_count: null, checks: [], checked_ids: [], confirmed_at: null,
    },
  }
}

const caseLinks = [1, 2, 3].map(case_id => ({ case_id, development_ids: [1], test_ids: [2] }))

test('验收案例需对应原文档编号，停止位置只能来自停止的子任务阶段', () => {
  const withLinks = (value: unknown) => ({ ...detail, acceptance: { ...detail.acceptance, case_links: value } })
  assert.ok(isDailyDetail(withLinks(caseLinks)))
  for (const links of [
    [], caseLinks.slice(1), [caseLinks[0], caseLinks[0], caseLinks[2]],
    [...caseLinks.slice(1), { ...caseLinks[0], case_id: 4 }],
    [{ ...caseLinks[0], development_ids: [1, 1] }, ...caseLinks.slice(1)],
    [{ ...caseLinks[0], test_ids: [1] }, ...caseLinks.slice(1)],
    [{ ...caseLinks[0], test_ids: [0] }, ...caseLinks.slice(1)],
    [{ ...caseLinks[0], expected: '禁止传输的案例正文' }, ...caseLinks.slice(1)],
  ]) assert.ok(!isDailyDetail(withLinks(links)))

  assert.ok(isDailyDetail({ ...blockedDetail(), current_task_id: 1 }))
  assert.ok(isDailyDetail({ ...blockedDetail(), task: { ...blocked, status: 'unconfirmed' }, current_task_id: 2 }))
  assert.ok(!isDailyDetail({ ...blockedDetail(), current_task_id: 0 }))
  assert.ok(!isDailyDetail({ ...blockedDetail(), task: { ...blocked, phase: 'document' }, current_task_id: 1 }))
  assert.ok(!isDailyDetail({ ...detail, current_task_id: 1 }))
})

test('日常明细拒绝错配角色、用量、检索证据与交付凭据', () => {
  assert.ok(isDailyDetail(detail))
  assert.ok(isDailyDetail(blockedDetail()))
  assert.ok(isDailyDetail({ ...blockedDetail(), plan_issue: '需求分析 · locations[1] · location_path' }))
  assert.ok(!isDailyDetail({ ...blockedDetail(), plan_issue: '需求分析 · locations[1] · value_error\n原文' }))
  assert.ok(!isDailyDetail({ ...blockedDetail(), plan_issue: '需求分析 · locations[-1] · value_error' }))
  assert.equal(isDailyDetail(detail, 503), false)
  for (const change of [
    { calls: [{ ...detail.calls[0], role: 'test_engineer' }] },
    { calls: [{ ...detail.calls[0], first_cached_input_tokens: 0 }] },
    { calls: [{ ...detail.calls[0], cached_input_tokens: 1201 }] },
    { tools: [{ ...detail.tools[0], reasons: { 工具路径无效: 3 } }] },
    { assistance: { ...detail.assistance, rag: [{ ...detail.assistance.rag[0], provided: true }] } },
    { acceptance: { ...detail.acceptance, checked_ids: [], confirmed_at: null } },
    { stop_reason: 'not-a-known-reason' },
    { plan_issue: '需求分析 · locations[1] · value_error' },
  ]) assert.equal(isDailyDetail({ ...detail, ...change }), false)
})

test('桌面交付按提交显示登记证据，来源过滤不请求工作台详情', async t => {
  const reads: string[] = []
  const first = '/api/daily/' + task.request_id
  const second = '/api/daily/' + blocked.request_id
  const receipt = {
    commit_id: 'e'.repeat(40), summary: '桌面导航细节', recorded_at: '2026-01-02T00:00:00Z',
    python_tests: 2, frontend_tests: null, browser_verified: true, review_passed: true,
  } as const
  const data: DailyReport = {
    items: [task, blocked], skipped: 0, log_incomplete: false,
    desktop: { items: [receipt], skipped: 0, unavailable: false },
  }
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (!url.startsWith('/api/daily')) return Response.json([])
    assert.equal(options.method, 'GET')
    reads.push(url)
    if (url === first) return Response.json(detail)
    if (url === second) return Response.json({ ...blockedDetail(), plan_issue: '需求分析 · locations[1] · location_path' })
    assert.equal(url, '/api/daily')
    return Response.json(data)
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe-daily'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const overview = tableFor(page, '桌面交付登记')
  assert.deepEqual(reads, ['/api/daily'])
  assert.match(page.textContent, /桌面 Codex.*桌面交付已登记.*桌面导航细节/s)
  assert.deepEqual(overview.one('tbody').one('tr').all('td').map(cell => cell.textContent),
    ['2', '未记录', '已登记通过', '已登记通过'])
  assert.equal(overview.one('code').attributes.get('title'), receipt.commit_id)
  assert.doesNotMatch(page.textContent, /查看运行监测/)
  assert.deepEqual(tableFor(page, '桌面任务统计').one('tbody').all('td').map(cell => cell.textContent),
    ['未记录', '未记录', '未记录', '未记录', '未记录'])

  const state = page.all('select').find(node => node.attributes.get('aria-label') === '筛选任务状态')
  assert.ok(state)
  state.value = 'confirmed'
  await fire(state, 'change')
  assert.deepEqual(reads, ['/api/daily', first])
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + task.request_id)
  state.value = 'desktop-delivered'
  await fire(state, 'change')
  assert.deepEqual(reads, ['/api/daily', first])
  const select = page.all('select').find(node => node.attributes.get('aria-label') === '选择开发任务')
  assert.ok(select)
  assert.deepEqual(select.all('option').map(option => option.attributes.get('value')), [`desktop:${receipt.commit_id}`])
  state.value = ''
  await fire(state, 'change')
  select.value = blocked.request_id
  await fire(select, 'change')
  assert.deepEqual(reads, ['/api/daily', first, second])
  assert.match(page.textContent, /回执校验.*需求分析 · locations\[1\] · location_path.*下标从 0 开始/s)
  assert.doesNotMatch(page.textContent, /浏览器核验/)

  select.value = `desktop:${receipt.commit_id}`
  await fire(select, 'change')
  await fire(page.one('button', '刷新任务'))
  assert.deepEqual(reads, ['/api/daily', first, second, '/api/daily'])
  assert.ok(tableFor(page, '桌面交付登记'))
})

const desktopFailed: DesktopTask = {
  task_id: 'f'.repeat(32), summary: '桌面校验未通过', status: 'failed',
  started_at: '2026-01-03T00:00:00Z', finished_at: '2026-01-03T00:02:05Z',
  elapsed_ms: 125000, delivery: null,
}
const desktopStarted: DesktopTask = {
  ...desktopFailed, task_id: 'd'.repeat(32), summary: '桌面后续开发', status: 'started',
  started_at: '2026-01-04T00:00:00Z', finished_at: null, elapsed_ms: null,
}
const desktopCompleted: DesktopTask = {
  ...desktopFailed, task_id: 'c'.repeat(32), summary: '桌面修复完成', status: 'completed',
  delivery: {
    commit_id: '1'.repeat(40), summary: '桌面修复完成', recorded_at: desktopFailed.finished_at!,
    python_tests: null, frontend_tests: 42, browser_verified: null, review_passed: true,
  },
}

test('桌面任务按编号与状态查询，未结束、失败与已交付都有统计', async t => {
  const reads: string[] = []
  const data: DailyReport = {
    items: [task], skipped: 0, log_incomplete: false,
    desktop: { tasks: [desktopCompleted, desktopFailed, desktopStarted], items: [], skipped: 0, unavailable: false },
  }
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (!url.startsWith('/api/daily')) return Response.json([])
    reads.push(url)
    assert.equal(options.method, 'GET')
    assert.equal(url, '/api/daily')
    return Response.json(data)
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe-daily'
    browser.dispatchEvent(new Event('hashchange'))
  })
  const picker = page.all('select').find(node => node.attributes.get('aria-label') === '选择开发任务')
  const state = page.all('select').find(node => node.attributes.get('aria-label') === '筛选任务状态')
  const search = page.all('input').find(node => node.attributes.get('aria-label') === '搜索日常开发任务')
  assert.ok(picker && search && state)
  const stats = () => tableFor(page, '桌面任务统计').one('tbody').all('td').map(cell => cell.textContent)
  assert.match(page.textContent, /已建档，未记录结束/)
  assert.deepEqual(stats().filter((_, index) => index !== 1),
    [desktopStarted.task_id, '未记录', '未记录', '未记录'])
  assert.equal(page.all('a').some(link => link.textContent === '查看运行监测'), false)

  state.value = 'failed'
  await fire(state, 'change')
  search.value = desktopFailed.task_id
  await fire(search, 'input')
  assert.deepEqual(picker.all('option').map(option => option.attributes.get('value')), [`desktop-task:${desktopFailed.task_id}`])
  assert.deepEqual(stats().slice(-2), ['2 分 5 秒', '未记录'])
  assert.equal(page.all('table').some(table => table.attributes.get('aria-label') === '桌面交付登记'), false)

  state.value = 'desktop-delivered'
  await fire(state, 'change')
  search.value = desktopCompleted.delivery!.commit_id
  await fire(search, 'input')
  assert.deepEqual(picker.all('option').map(option => option.attributes.get('value')), [`desktop-task:${desktopCompleted.task_id}`])
  assert.equal(tableFor(page, '桌面交付登记').one('code').attributes.get('title'), desktopCompleted.delivery!.commit_id)

  await fire(page.one('button', '刷新任务'))
  assert.deepEqual(reads, ['/api/daily', '/api/daily'])
  assert.equal(stats()[0], desktopCompleted.task_id)
})

test('桌面任务契约拒绝重复编号、未结束时间冲突和无证据交付', () => {
  const report = (tasks: unknown[]) => ({
    items: [], skipped: 0, log_incomplete: false, desktop: { items: [], skipped: 0, unavailable: false, tasks },
  })
  assert.equal(isDailyReport(report([desktopStarted, desktopCompleted, desktopFailed, {
    ...desktopFailed, task_id: 'a'.repeat(32), status: 'cancelled',
  }])), true)
  for (const tasks of [
    [desktopStarted, desktopStarted],
    [{ ...desktopStarted, elapsed_ms: 0 }],
    [{ ...desktopStarted, finished_at: desktopFailed.finished_at }],
    [{ ...desktopFailed, started_at: '2026-01-03T00:00:00' }],
    [{ ...desktopFailed, status: 'completed' }],
    [{ ...desktopCompleted, status: 'cancelled' }],
  ]) assert.equal(isDailyReport(report(tasks)), false)
})

test('刷新后新增排在前面的任务时仍保留默认选中的详情', async t => {
  const list = '/api/daily'
  const first = list + '/' + task.request_id
  const second = list + '/' + blocked.request_id
  const reads: string[] = []
  const data: DailyReport = { items: [task], skipped: 0, log_incomplete: false }
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (!url.startsWith(list)) return Response.json([])
    assert.equal(options.method, 'GET')
    reads.push(url)
    if (url === list) return Response.json(data)
    if (url === second) return Response.json(blockedDetail())
    assert.equal(url, first)
    return Response.json(detail)
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  await act(async () => {
    browser.location.hash = '#swe-daily'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.deepEqual(reads, [list, first])
  const currentLink = () => page.one('a', '查看运行监测').attributes.get('href')
  assert.equal(currentLink(), '#request=' + task.request_id)

  data.items = [blocked, task]
  await fire(page.one('button', '刷新任务'))
  const picker = page.all('select').find(node => node.attributes.get('aria-label') === '选择开发任务')
  assert.ok(picker)
  assert.deepEqual(picker.all('option').map(option => option.attributes.get('value')),
    [blocked.request_id, task.request_id])
  assert.equal(currentLink(), '#request=' + task.request_id)
  assert.match(tableFor(page, '任务概览').one('tbody').textContent, /1,243/)
  assert.deepEqual(reads.slice(2).sort(), [list, first].sort())
})

test('单任务表格连续展示，定位时保留其他表与任务隔离', async t => {
  const reads: string[] = []
  const report: DailyReport = { items: [task, blocked], skipped: 0, log_incomplete: false }
  const first = '/api/daily/' + task.request_id
  const second = '/api/daily/' + blocked.request_id
  const firstCall = detail.calls[0]
  const callId = 'e'.repeat(32)
  const complete: DailyDetailData = {
    ...detail,
    acceptance: {
      ...detail.acceptance,
      case_links: caseLinks.map(link => ({ ...link, development_ids: [1, 3] })),
      checks: [
        { ...detail.acceptance.checks[0], task_id: 1, kind: 'development', verified_tests: null, frontend_passed: null },
        { ...detail.acceptance.checks[0], task_id: 1, kind: 'repair', round: 1, status: 'failed', verified_tests: null, frontend_passed: null },
        ...detail.acceptance.checks,
        { ...detail.acceptance.checks[0], round: 1 },
      ],
    },
    calls: [{
      ...firstCall,
      run: firstCall.run && {
        ...firstCall.run,
        tool_timings: {
          read_batches: 1, read_ms: 12, preflight_calls: 0, preflight_ms: 0, lint_calls: 1, lint_ms: 15,
          typecheck_calls: 0, typecheck_ms: 0, tests_calls: 0, tests_ms: 0,
        },
      },
      output_tokens: 33,
    }, {
      ...firstCall,
      run: firstCall.run && { ...firstCall.run, task_id: 3, agent_call_id: callId },
      elapsed_ms: 2000, responses: null, input_tokens: null, cached_input_tokens: null,
      output_tokens: null, first_input_tokens: null, first_cached_input_tokens: null,
    }],
    tools: [
      ...detail.tools,
      { ...detail.tools[0], name: 'inspect_code', agent_call_id: callId, success: 5, failed: 0, reasons: {} },
      { ...detail.tools[0], name: 'git_diff', role: 'test_engineer', success: 7, failed: 0, reasons: {} },
    ],
  }
  const blockedWithoutReceipts = { ...blockedDetail(), current_task_id: 1 }
  const blockedWithReceipts: DailyDetailData = {
    ...blockedWithoutReceipts,
    acceptance: {
      ...blockedWithoutReceipts.acceptance,
      criteria_count: 1,
      case_links: caseLinks.slice(0, 1),
      checks: [{ ...detail.acceptance.checks[0], verified_tests: 7 }, complete.acceptance.checks[0]],
    },
  }
  let resolveFirst: ((value: Response) => void) | undefined
  let aborted: AbortSignal | null = null
  let requestsToFirst = 0
  let showBlockedReceipts = true
  let fail = false
  let useFuture = false
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (!url.startsWith('/api/daily')) return Response.json([])
    assert.equal(options.method, 'GET')
    reads.push(url)
    if (url === '/api/daily') return Response.json(report)
    if (url === second) return Response.json(showBlockedReceipts ? blockedWithReceipts : blockedWithoutReceipts)
    assert.equal(url, first)
    requestsToFirst++
    if (requestsToFirst === 1) {
      aborted = options.signal ?? null
      return new Promise<Response>(resolve => { resolveFirst = resolve })
    }
    if (fail) return Response.json({ detail: '私有模拟错误' }, { status: 503 })
    return Response.json(useFuture ? { ...complete, task: { ...task, revision: task.revision + 1 } } : complete)
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  // 下拉与详情相邻，切换任务时应保留焦点且无需自动滚动。
  const prototype = Object.getPrototypeOf(page) as Pick<typeof page, 'scrollIntoView'>
  const scroll = t.mock.method(prototype, 'scrollIntoView', () => Promise.resolve())
  t.mock.method(document, 'getElementById', (id: string) => {
    const target = [...page.all('section'), ...page.all('tr')].find(node => node.attributes.get('id') === id)
    return target ? target as unknown as HTMLElement : null
  })
  async function pick(id: string) {
    const field = page.all('select').find(node => node.attributes.get('aria-label') === '选择开发任务')
    assert.ok(field)
    field.value = id
    await fire(field, 'change')
  }
  await act(async () => {
    browser.location.hash = '#swe-daily'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.deepEqual(reads, ['/api/daily', first])
  assert.match(page.textContent, /正在读取任务明细/)
  await pick(blocked.request_id)
  assert.equal(scroll.mock.callCount(), 0)
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + blocked.request_id)
  assert.match(page.textContent, /未收到合规的执行回执/)
  assert.match(page.textContent, /当前子任务\s*1/)
  assert.match(page.textContent, /回执校验\s*未记录/)
  assert.ok(resolveFirst)
  assert.ok((aborted as AbortSignal | null)?.aborted)
  async function checkBlockedReceiptLinks() {
    assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + blocked.request_id)
    const [development, independentTest] = tableFor(page, '验收案例关联').one('tbody').one('tr').all('td')
    const [testReceipt, developmentReceipt] = tableFor(page, '逐步验收结果').one('tbody').all('tr')
    assert.equal(testReceipt.all('td')[3].textContent, '7')
    const readsBeforeClick = [...reads]
    const scrollsBeforeClick = scroll.mock.callCount()
    await fire(development.one('button'))
    await fire(independentTest.one('button'))
    assert.equal(scroll.mock.callCount(), scrollsBeforeClick + 2)
    assert.equal(scroll.mock.calls.at(-2)?.this, developmentReceipt)
    assert.equal(scroll.mock.calls.at(-1)?.this, testReceipt)
    assert.deepEqual(reads, readsBeforeClick)
  }
  await checkBlockedReceiptLinks()
  await act(async () => resolveFirst?.(Response.json(complete)))
  await checkBlockedReceiptLinks()
  assert.match(page.textContent, /未收到合规的执行回执/)
  assert.doesNotMatch(page.textContent, /79.2%/)
  await fire(page.one('button', '交付验收'))
  assert.match(tableFor(page, '阶段与角色用量').one('tbody').textContent, /未记录可核实的阶段用量/)
  showBlockedReceipts = false
  await fire(page.one('button', '刷新任务'))
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + blocked.request_id)
  assert.match(page.textContent, /未记录可核实的验收回执/)
  assert.match(page.textContent, /未记录验收案例与子任务的关联/)
  assert.deepEqual(reads.slice(3).sort(), ['/api/daily', second].sort())

  fail = true
  await pick(task.request_id)
  assert.match(page.textContent, /任务明细读取失败/)
  assert.doesNotMatch(page.textContent, /私有模拟错误|未记录可核实的验收回执/)
  fail = false
  await fire(page.one('button', '刷新任务'))
  const overview = tableFor(page, '任务概览')
  const usage = tableFor(page, '阶段与角色用量')
  const gemma = tableFor(page, 'Gemma 调用小计')
  const rag = tableFor(page, '开发知识检索统计')
  const delivery = tableFor(page, '交付结果')
  assert.deepEqual(page.all('section').map(node => node.attributes.get('id')).filter(id => id?.startsWith('daily-') && id !== 'daily-selection'),
    ['daily-overview', 'daily-usage', 'daily-assist', 'daily-rag', 'daily-delivery'])
  assert.match(overview.one('tbody').textContent, /79.2%/)
  const heading = usage.one('thead').all('th').map(cell => cell.textContent)
  const toolColumn = heading.indexOf('已记录工具') - 1
  assert.ok(toolColumn >= 0)
  const stages = usage.one('tbody').all('tr')
  assert.equal(stages.length, complete.calls.length)
  assert.ok(stages.every(row => row.all('td').length === heading.length - 1))
  assert.deepEqual(stages.map(row => row.all('td')[toolColumn].textContent), ['3', '5'])
  assert.match(stages[0].textContent, /79.2%.*101.*149.*1,233/s)
  assert.match(usage.one('tfoot').textContent, /全程合计.*2 分 5 秒.*1,243/s)
  const diagnostics = page.all('details').find(node => node.all('summary').some(s => s.textContent === '搜读与验证计时'))
  assert.ok(diagnostics)
  assert.equal(diagnostics.attributes.has('open'), false)
  assert.equal(diagnostics.one('table'), tableFor(page, '搜读与验证计时'))
  assert.match(diagnostics.one('tbody').one('tr').textContent, /子任务 1.*只读批次 1 次 \/ 12 ms.*Ruff 1 次 \/ 15 ms/s)
  assert.doesNotMatch(usage.textContent, /Ruff|验证与读取计时/)
  assert.match(gemma.one('tbody').textContent, /1 \/ 0.*100.0%.*201 \/ 0/s)
  assert.deepEqual(rag.one('tbody').all('td').slice(0, 5).map(cell => cell.textContent),
    ['1', '0', '0', '未记录', '1'])
  assert.match(tableFor(page, '工具调用明细').textContent, /read_batch.*工具路径无效 × 2/s)
  assert.match(tableFor(page, 'Gemma 辅助记录').textContent, /237 → 174.*未命中/s)
  assert.match(tableFor(page, 'Gemma 辅助记录').textContent, /采集批次开始.*角色交接压缩 · 条件不符/s)
  assert.match(tableFor(page, '开发知识检索记录').textContent, /未命中/)
  assert.match(delivery.one('thead').textContent, /验收条件数.*最近一轮核实的改动文件数.*已核对子任务/s)
  assert.equal(delivery.one('tbody').all('td').at(-1)?.textContent, '1、2')
  assert.equal(delivery.one('code').attributes.get('title'), task.commit_id)
  const deliveryEvidence = delivery.one('tbody').textContent
  const links = tableFor(page, '验收案例关联')
  const caseRows = links.one('tbody').all('tr')
  assert.deepEqual(caseRows.map(row => row.one('th').textContent), ['1', '2', '3'])
  const receiptRows = tableFor(page, '逐步验收结果').one('tbody').all('tr')
  const readsBeforeReceipts = [...reads]
  const routeBeforeReceipts = page.one('a', '查看运行监测').attributes.get('href')
  for (const row of caseRows) {
    const [developmentCell, testCell] = row.all('td')
    assert.match(developmentCell.textContent, /、3$/)
    assert.equal(developmentCell.all('button').length, 2)
    assert.equal(testCell.all('button').length, 2)
    const buttons = [...developmentCell.all('button'), ...testCell.all('button')]
    for (const [index, button] of buttons.entries()) {
      const receipt = receiptRows[index]
      const [taskId, round] = receipt.all('td').map(cell => cell.textContent)
      assert.equal(button.textContent, `${taskId} · ${receipt.one('th').textContent} · 第 ${round} 轮`)
      await fire(button)
      assert.equal(scroll.mock.calls.at(-1)?.this, receipt)
      const currentDelivery = tableFor(page, '交付结果')
      assert.equal(currentDelivery.one('tbody').textContent, deliveryEvidence)
      assert.equal(currentDelivery.one('code').attributes.get('title'), task.commit_id)
    }
  }
  assert.deepEqual(reads, readsBeforeReceipts)
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), routeBeforeReceipts)
  assert.match(receiptRows[1].textContent, /失败/)
  assert.doesNotMatch(links.textContent, /通过/)
  assert.doesNotMatch(page.textContent, /当前子任务/)
  assert.match(tableFor(page, '逐步验收结果').textContent, /测试回执.*24通过/s)
  const readsBeforeNav = reads.length
  await fire(page.one('button', '用量明细'))
  await fire(page.one('button', '辅助记录'))
  await fire(page.one('button', '交付验收'))
  const sectionScrolls = scroll.mock.calls.map(call => (call.this as typeof page).attributes.get('id'))
    .filter(id => !id?.startsWith('daily-receipt-'))
  assert.deepEqual(sectionScrolls,
    ['daily-delivery', 'daily-usage', 'daily-assist', 'daily-delivery'])
  assert.equal(reads.length, readsBeforeNav)
  assert.equal(tableFor(page, '任务概览'), overview)
  assert.equal(tableFor(page, '阶段与角色用量'), usage)
  assert.equal(tableFor(page, 'Gemma 调用小计'), gemma)
  assert.equal(tableFor(page, '开发知识检索统计'), rag)
  assert.equal(tableFor(page, '交付结果'), delivery)
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + task.request_id)
  useFuture = true
  await fire(page.one('button', '刷新任务'))
  assert.match(page.textContent, /任务版本已更新，请刷新任务/)
  assert.doesNotMatch(page.textContent, /验收条件数|已核对子任务/)
  assert.deepEqual(reads.slice(0, 3), ['/api/daily', first, second])
  assert.equal(reads[5], first)
  assert.deepEqual(reads.slice(6).sort(), ['/api/daily', first, '/api/daily', first].sort())
  assert.doesNotMatch(page.textContent, /验收案例关联|逐步验收结果/)
  useFuture = false
  await fire(page.one('button', '刷新任务'))
  fail = true
  await fire(page.one('button', '刷新任务'))
  assert.match(page.textContent, /保留上次读取的同版本结果/)
  const retainedReceipt = tableFor(page, '逐步验收结果').one('tbody').all('tr')[0]
  const retainedButton = tableFor(page, '验收案例关联').all('button')[0]
  await fire(retainedButton)
  assert.equal(scroll.mock.calls.at(-1)?.this, retainedReceipt)
})
