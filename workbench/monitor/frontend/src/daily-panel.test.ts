import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { isDailyDetail, type DailyDetailData } from './daily-detail.ts'
import { mountMonitor } from './monitor-test-page.ts'
import type { DailyReport, DailyTask } from './daily-report.ts'

const task: DailyTask = {
  request_id: 'a'.repeat(32), summary: '更新列表提示', status: 'completed', phase: 'delivery',
  revision: 12, evidence: 'confirmed', commit_id: 'b'.repeat(40), repair_rounds: 0,
  usage: {
    started: '2026-01-01T00:00:00Z', elapsed_ms: 125000, input_tokens: 1200,
    cached_input_tokens: 950, output_tokens: 43, tool_failures: 2,
  },
}

test('日常任务区分交付和待核实，缓存不重复计入，筛选与刷新不触发 SWE', async t => {
  const reads: string[] = []
  const data: DailyReport = {
    items: [task, {
      ...task, request_id: 'c'.repeat(32), status: 'unconfirmed', phase: 'document',
      evidence: 'plan', summary: null, commit_id: null, usage: null,
    }], skipped: 3, log_incomplete: true,
  }
  let failed = false
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (url !== '/api/daily' && !url.startsWith('/api/swe')) return Response.json([])
    reads.push(url)
    assert.equal(options.method, 'GET')
    if (url === '/api/swe/history') return Response.json({ reports: [], skipped: 0 })
    if (failed) return Response.json({ detail: '模拟私有错误' }, { status: 503 })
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
  assert.equal(page.one('a', '#aaaaaaaa').attributes.get('href'), '#request=' + task.request_id)
  assert.equal(page.one('button', '更新列表提示').attributes.get('aria-pressed'), 'false')
  assert.match(page.textContent, /3 份任务快照无法核实来源.*监测日志不完整/s)
  const [first, second] = page.one('tbody').all('tr')
  assert.match(first.textContent, /已核验交付提交 bbbbbbb/)
  assert.deepEqual(first.all('td').slice(1).map(cell => cell.textContent),
    ['2 分 5 秒', '1,243', '950', '250', '43', '2', '0'])
  assert.match(second.textContent, /时间未记录.*当前步骤待核实.*需求文档/s)
  assert.doesNotMatch(second.textContent, /已核验交付|提交 bbbbbbb/)
  const select = page.all('select').find(node => node.attributes.get('aria-label') === '筛选任务状态')
  assert.ok(select)
  select.value = 'confirmed'
  await fire(select, 'change')
  assert.equal(page.one('tbody').all('tr').length, 1)
  failed = true
  await fire(page.one('button', '刷新任务'))
  assert.match(page.textContent, /读取失败.*保留上次读取的结果.*更新列表提示/s)
  assert.doesNotMatch(page.textContent, /模拟私有错误/)
  assert.deepEqual(reads, ['/api/daily', '/api/daily'])
  await go('#swe')
  assert.equal(page.one('a', '日常开发').attributes.get('href'), '#swe-daily')
  assert.match(page.textContent, /暂无代码评测报告/)
  assert.doesNotMatch(page.textContent, /更新列表提示|日常开发任务读取失败/)
  failed = false
  data.items = []
  await go('#swe-daily')
  assert.match(page.textContent, /暂无可核实的日常开发任务/)
  assert.deepEqual(reads.slice(-2), ['/api/swe/history', '/api/daily'])
})

const blocked: DailyTask = {
  ...task, request_id: 'c'.repeat(32), summary: '核对受阻任务', status: 'blocked',
  phase: 'task', revision: 5, evidence: 'development', commit_id: null, repair_rounds: 0, usage: null,
}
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

test('日常明细拒绝错配角色、用量、检索证据与交付凭据', () => {
  assert.ok(isDailyDetail(detail))
  assert.ok(isDailyDetail(blockedDetail()))
  assert.equal(isDailyDetail(detail, 503), false)
  for (const change of [
    { calls: [{ ...detail.calls[0], role: 'test_engineer' }] },
    { calls: [{ ...detail.calls[0], first_cached_input_tokens: 0 }] },
    { calls: [{ ...detail.calls[0], cached_input_tokens: 1201 }] },
    { tools: [{ ...detail.tools[0], reasons: { 工具路径无效: 3 } }] },
    { assistance: { ...detail.assistance, rag: [{ ...detail.assistance.rag[0], provided: true }] } },
    { acceptance: { ...detail.acceptance, checked_ids: [], confirmed_at: null } },
    { stop_reason: 'not-a-known-reason' },
  ]) assert.equal(isDailyDetail({ ...detail, ...change }), false)
})

test('点击任务展示四页签，快速换任务隔离旧明细，读取失败可刷新', async t => {
  const reads: string[] = []
  const report: DailyReport = { items: [task, blocked], skipped: 0, log_incomplete: false }
  const first = '/api/daily/' + task.request_id
  const second = '/api/daily/' + blocked.request_id
  let resolveFirst: ((value: Response) => void) | undefined
  let aborted: AbortSignal | null = null
  let requestsToFirst = 0
  let fail = false
  let useFuture = false
  t.mock.method(globalThis, 'fetch', async (url: string, options: RequestInit) => {
    if (!url.startsWith('/api/daily')) return Response.json([])
    assert.equal(options.method, 'GET')
    reads.push(url)
    if (url === '/api/daily') return Response.json(report)
    if (url === second) return Response.json(blockedDetail())
    assert.equal(url, first)
    requestsToFirst++
    if (requestsToFirst === 1) {
      aborted = options.signal ?? null
      return new Promise<Response>(resolve => { resolveFirst = resolve })
    }
    if (fail) return Response.json({ detail: '私有模拟错误' }, { status: 503 })
    return Response.json(useFuture ? { ...detail, task: { ...task, revision: task.revision + 1 } } : detail)
  })
  const { page, browser, fire } = await mountMonitor(t, 'fixture')
  // 浏览器可以为滚动返回 Promise。卸载任务明细时不能把它当作 effect 清理函数。
  const scroll = t.mock.method(Object.getPrototypeOf(page), 'scrollIntoView', () => Promise.resolve())
  await act(async () => {
    browser.location.hash = '#swe-daily'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.deepEqual(reads, ['/api/daily'])
  await fire(page.one('button', '更新列表提示'))
  assert.match(page.textContent, /正在读取任务明细/)
  await fire(page.one('button', '核对受阻任务'))
  assert.ok(scroll.mock.callCount() >= 2)
  assert.equal(page.one('button', '核对受阻任务').attributes.get('aria-pressed'), 'true')
  assert.match(page.textContent, /未收到合规的执行回执/)
  assert.ok(resolveFirst)
  assert.ok((aborted as AbortSignal | null)?.aborted)
  await act(async () => resolveFirst?.(Response.json(detail)))
  assert.match(page.textContent, /未收到合规的执行回执/)
  assert.doesNotMatch(page.textContent, /79.2%/)
  await fire(page.one('button', '交付验收'))
  assert.match(page.textContent, /未记录可核实的验收回执/)

  fail = true
  await fire(page.one('button', '更新列表提示'))
  assert.match(page.textContent, /任务明细读取失败/)
  assert.doesNotMatch(page.textContent, /私有模拟错误|未记录可核实的验收回执/)
  fail = false
  await fire(page.one('button', '刷新任务'))
  assert.match(page.textContent, /79.2%.*工具路径无效/s)
  await fire(page.one('button', '用量明细'))
  assert.match(page.textContent, /首响非缓存.*101.*149.*read_batch.*工具路径无效 × 2/s)
  await fire(page.one('button', '辅助记录'))
  assert.match(page.textContent, /已记录模型调用 1 次 · 失败 0 次 · Token 201/)
  assert.match(page.textContent, /237 → 174.*未命中.*已记录检索 1 次 · 命中 0 次 · 提供 0 次/s)
  assert.match(page.textContent, /采集批次开始.*角色交接压缩 · 条件不符/s)
  await fire(page.one('button', '交付验收'))
  assert.match(page.textContent, /验收条件数3.*最近一轮核实的改动文件数2.*已核对子任务 1、2.*测试回执.*24通过/s)
  assert.equal(page.one('a', '查看运行监测').attributes.get('href'), '#request=' + task.request_id)
  useFuture = true
  await fire(page.one('button', '刷新任务'))
  assert.match(page.textContent, /任务版本已更新，请刷新任务/)
  assert.doesNotMatch(page.textContent, /验收条件数|已核对子任务/)
  assert.deepEqual(reads.slice(0, 4), ['/api/daily', first, second, first])
  assert.deepEqual(reads.slice(4).sort(), ['/api/daily', first, '/api/daily', first].sort())
})
