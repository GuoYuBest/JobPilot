import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'

function navigation({ page, browser }: Awaited<ReturnType<typeof mountMonitor>>) {
  const primary = () => page.one('header').one('nav')
  const secondary = (group: string) => {
    const nav = page.all('nav').find(item => item.attributes.get('aria-label') === group + '导航')
    assert.ok(nav, group + '应显示二级导航')
    return nav
  }
  async function navigate(hash: string) {
    await act(async () => {
      browser.location.hash = hash
      browser.dispatchEvent(new Event('hashchange'))
    })
  }
  return { primary, secondary, navigate }
}

test('规划入口只展示说明，跨组切换保留请求，刷新可直达且不接管错误片段', async (t) => {
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    reads.push(path)
    return Response.json([])
  })
  const ui = await mountMonitor(t, 'fixture')
  const { primary, secondary, navigate } = navigation(ui)
  const checkPlan = (label: string) => {
    const panel = ui.page.all('main').find(main => main.attributes.get('class')?.split(' ').includes('planned'))
    assert.ok(panel)
    assert.ok(panel.one('h1', label))
    assert.equal(document.title, label + ' · JobPilot')
    assert.match(panel.textContent, /规划中/)
    assert.equal(panel.all('button').length, 0)
    return panel
  }
  assert.deepEqual(primary().all('a').map(a => a.textContent),
    ['工作台', '运行监测', '质量评测', 'Agent 管理', '知识与训练'])
  assert.equal(primary().one('a', 'Agent 管理').attributes.get('href'), '#agents')
  assert.equal(primary().one('a', '知识与训练').attributes.get('href'), '#knowledge')
  const settings = ui.page.one('header').all('a').find(a => a.attributes.get('aria-label') === '设置')
  assert.equal(settings?.attributes.get('href'), '#settings')
  reads.length = 0
  for (const [group, label, hash] of [
    ['运行监测', '运行日志', '#logs'],
    ['运行监测', '资源消耗', '#usage'],
    ['运行监测', '系统健康', '#health'],
    ['工作台', '开发任务', '#tasks'],
    ['工作台', '人工确认', '#approvals'],
    ['工作台', '交付记录', '#deliveries'],
    ['质量评测', '评分规则', '#scoring'],
    ['Agent 管理', '角色管理', '#agents'],
    ['Agent 管理', '模型配置', '#models'],
    ['Agent 管理', '提示词', '#prompts'],
    ['Agent 管理', '工作流', '#workflows'],
    ['Agent 管理', 'MCP 工具', '#mcp'],
    ['Agent 管理', 'Skills 技能库', '#skills'],
  ]) {
    await navigate(hash)
    const panel = checkPlan(label)
    if (hash === '#logs') assert.equal(panel.one('a').attributes.get('href'), '#request=fixture')
    assert.equal(primary().one('a', group).attributes.get('aria-current'), 'true')
    const link = secondary(group).one('a', label)
    assert.equal(link.attributes.get('href'), hash)
    assert.equal(link.attributes.get('aria-current'), 'page')
    assert.match(link.attributes.get('title') ?? '', /规划中/)
    if (hash === '#logs') assert.match(secondary(group).textContent, /3 项规划中/)
    if (hash === '#agents') assert.match(secondary(group).textContent, /全部规划中/)
  }
  await navigate('#training')
  checkPlan('模型训练')
  assert.equal(reads.length, 0)
  await navigate('#settings')
  assert.equal(settings?.attributes.get('aria-current'), 'page')
  assert.equal(settings?.attributes.get('title'), '系统设置')
  assert.ok(ui.page.one('h1', '系统设置'))
  assert.equal(primary().one('a', '运行监测').attributes.get('href'), '#request=fixture')
  assert.deepEqual(reads, ['/api/model-settings'])
  await navigate('#request=fixture')
  assert.equal(secondary('运行监测').one('a', 'Agent 监测台').attributes.get('href'), '#request=fixture')
  assert.ok(reads.includes('/api/tasks'))
  ui.browser.location.hash = '#agents'
  reads.length = 0
  await ui.refresh()
  checkPlan('角色管理')
  assert.equal(reads.length, 0)
  await navigate('#agents&request=fixture')
  assert.ok(ui.page.one('h2', '请求链接无效'))
  assert.equal(ui.page.all('main').length, 1)
})

test('知识与训练仅列三项，旧链接刷新后保留分组且不选中二级项', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  const ui = await mountMonitor(t, 'fixture')
  const { primary, secondary, navigate } = navigation(ui)
  const visible = [['知识库', '#knowledge'], ['错误案例库', '#cases'], ['训练样本', '#datasets']]
  function check(current?: string) {
    assert.equal(primary().one('a', '知识与训练').attributes.get('aria-current'), 'true')
    const nav = secondary('知识与训练')
    assert.doesNotMatch(nav.textContent, /规划中/)
    const links = nav.all('a')
    assert.deepEqual(links.map(a => [a.textContent, a.attributes.get('href')]), visible)
    for (const link of links) {
      assert.equal(link.attributes.get('aria-current'), link.attributes.get('href') === current ? 'page' : undefined)
    }
  }
  for (const [, hash] of visible) {
    await navigate(hash)
    check(hash)
  }
  for (const [label, hash] of [['RAG 检索', '#rag'], ['模型训练', '#training']]) {
    await navigate(hash)
    check()
    await ui.refresh()
    assert.equal(document.title, label + ' · JobPilot')
    check()
  }
})

test('质量评测分组切页复用记录，保留实验选择、暂停状态和请求定位', async (t) => {
  const runs = [3, 2, 1].map(day => ({
    started: '2026-01-0' + day + 'T00:00:00Z', suite: 'workflow-v1',
    sdk_version: '0.16.12', elapsed_ms: 10, build_id: null,
    cases: [{
      name: '模拟场景', group: '测试', expected: [['routed']], observed: [['routed']],
      matched: true, assertions: day > 1,
    }],
  }))
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string, options: RequestInit) => {
    reads.push(path)
    assert.equal(options.method ?? 'GET', 'GET')
    if (path === '/api/tasks') return Response.json([])
    return Response.json({
      refreshed: runs[0].started, retained: 0, skipped: 0, fragments: 0,
      requests: [], benchmarks: [], langsmith_runs: runs,
    })
  })
  const ui = await mountMonitor(t, 'fixture')
  const { page, browser, fire, refresh } = ui
  const { primary, secondary, navigate } = navigation(ui)
  const monitorTitle = document.title
  const checkPage = (label: string) => {
    assert.ok(page.one('h1', label))
    assert.equal(document.title, label + ' · JobPilot')
    assert.equal(primary().one('a', '质量评测').attributes.get('aria-current'), 'true')
    const active = secondary('质量评测').all('a').filter(a => a.attributes.has('aria-current'))
    assert.deepEqual(active.map(a => a.textContent), [label])
  }
  assert.equal(primary().one('a', '质量评测').attributes.get('href'), '#evaluation')
  await fire(page.one('header').all('button').find(b => b.attributes.get('aria-label') === '暂停接收')!)
  reads.length = 0
  await navigate('#evaluation')
  checkPage('质量概览')
  assert.deepEqual(secondary('质量评测').all('a').map(a => [a.textContent, a.attributes.get('href')]), [
    ['质量概览', '#evaluation'], ['评测题库', '#questions'], ['答题评测', '#quiz'], ['代码评测', '#swe'],
    ['Gemma 评测', '#gemma'], ['RAG 效果', '#rag-effects'], ['评分规则', '#scoring'],
    ['评测实验', '#experiments'], ['实验对比', '#compare'],
  ])
  assert.ok(page.all('div').some(div => div.attributes.get('aria-label') === '评测样本'))
  const panel = () => page.all('main').find(main => main.attributes.get('class') === 'evaluation')!
  const scrolled = Object.assign(panel(), { scrollTop: 500 })
  await navigate('#experiments')
  checkPage('评测实验')
  assert.equal(scrolled.scrollTop, 0)
  assert.ok(!page.all('div').some(div => div.attributes.get('aria-label') === '评测样本'))
  const picker = panel().one('select')
  picker.value = runs[1].started
  await fire(picker, 'change')
  assert.equal(panel().all('a').find(a => a.textContent.includes('与历史实验对比'))?.attributes.get('href'), '#compare')
  await fire(panel().all('button').find(b => b.textContent.includes('离线基准'))!)
  assert.match(panel().textContent, /还没有本地基准记录/)
  await navigate('#compare')
  checkPage('实验对比')
  assert.equal(panel().all('select').length, 2)
  assert.equal(panel().all('select')[1].all('option').length, 1)
  assert.match(panel().textContent, /较对照改善 1 项 · 退步 0 项/)
  const selection = panel().all('select')[0]
  selection.value = runs[2].started
  await fire(selection, 'change')
  assert.match(panel().textContent, /暂无相同评测集的更早记录/)
  assert.doesNotMatch(panel().textContent, /较对照改善/)
  assert.deepEqual(reads, ['/api/evaluation'])
  assert.equal(primary().one('a', '运行监测').attributes.get('href'), '#request=fixture')
  await navigate('#todos')
  assert.equal(document.title, '项目待办 · JobPilot')
  await navigate('#experiments')
  checkPage('评测实验')
  await navigate('#request=fixture')
  assert.equal(document.title, monitorTitle)
  assert.doesNotMatch(page.textContent, /任务列表读取失败/)
  assert.ok(page.one('header').all('button').some(b => b.attributes.get('aria-label') === '继续接收'))
  browser.location.hash = '#compare'
  await refresh()
  checkPage('实验对比')
  assert.equal(panel().all('select')[1].all('option').length, 2)
})
