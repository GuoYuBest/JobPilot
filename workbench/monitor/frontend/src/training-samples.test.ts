import assert from 'node:assert/strict'
import { test, type TestContext } from 'node:test'
import { act } from 'react'
import { mountMonitor } from './monitor-test-page.ts'
import type { CandidateSummary, CandidateDetail, ReviewAction } from './candidate-api.ts'

const version = 'a'.repeat(64)
function sample(key: string, stage: CandidateSummary['stage'] = 'g'): CandidateSummary {
  return {
    id: 'f'.repeat(32) + '.' + key.repeat(32), stage, model: 'gemma4:12b', version,
    kind: stage === 'g' ? 'diff' : null, signals: ['reread'], state: 'pending', proposed: false, validation: null,
  }
}

function detail(item: CandidateSummary, answer: string | null = 'invalid'): CandidateDetail {
  const [run, decision] = item.id.split('.')
  const { stage, model, kind, signals } = item
  return {
    ...item, history: [],
    source: {
      run, decision, request_id: 'mock', metadata: { request_id: 'mock' },
      candidate: { event: 'candidate', stage, model, kind, decision, candidates: ['预览'], originals: ['材料正文'] },
      result: {
        event: 'result', decision, called: true, status: 'failed', reason: answer === null ? 'service' : 'json',
        messages: [{ role: 'system', content: '模拟提示' }, { role: 'user', content: '<img src="private">' },
          ...answer === null ? [] : [{ role: 'assistant' as const, content: answer }]],
      },
      feedback: { corrections: ['返修记录'] }, uses: [], signals,
    },
  }
}

async function open(t: TestContext) {
  const ui = await mountMonitor(t, 'fixture')
  const go = async (hash: string) => act(async () => {
    ui.browser.location.hash = hash
    ui.browser.dispatchEvent(new Event('hashchange'))
  })
  await go('#datasets')
  const panel = () => ui.page.all('main').find(main => main.attributes.get('class') === 'training-samples')!
  const click = (label: string) => ui.fire(panel().all('button').find(b => b.textContent.includes(label))!)
  return { ...ui, go, panel, click }
}

test('训练样本单独加载，空库与故障可区分，切出不继续请求', async t => {
  let calls = 0
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path !== '/api/candidates') return Response.json([])
    calls++
    if (calls === 1) return Response.json({}, { status: 503 })
    return Response.json({ count: 0, items: [], invalid_requests: 0 })
  })
  const { panel, click, go, page, refresh } = await open(t)
  assert.equal(document.title, '训练样本 · JobPilot')
  assert.equal(page.one('a', '训练样本').attributes.get('aria-current'), 'page')
  assert.match(panel().textContent, /读取失败/)
  assert.doesNotMatch(panel().textContent, /还没有/)
  await click('刷新列表')
  assert.match(panel().textContent, /还没有可审核/)
  await refresh()
  assert.equal(calls, 3)
  await go('#knowledge')
  assert.doesNotMatch(page.textContent, /还没有可审核/)
  assert.equal(calls, 3)
})

test('原文按需查看，纠正、核验、撤销按版本重读，历史通过不可继续使用', async t => {
  let row = sample('1')
  const history: CandidateDetail['history'] = []
  const actions: ReviewAction[] = []
  let reads = 0
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path === '/api/candidates') return Response.json({ count: 1, items: [row], invalid_requests: 1 })
    if (path.endsWith('/detail')) {
      reads++
      return Response.json({ ...detail(row), history })
    }
    if (!path.endsWith('/review')) return Response.json([])
    const { id, ...action } = JSON.parse(String(init.body))
    assert.equal(id, row.id)
    assert.equal(action.version, row.version)
    actions.push(action)
    if (actions.length === 1) return Response.json({}, { status: 422 })
    history.push({ current_source: true, review: action })
    row = { ...row, proposed: true, version: String(actions.length).repeat(64) }
    if (action.action === 'verify') row = { ...row, state: 'approved', validation: 'passed' }
    if (action.action === 'reject') row.state = 'rejected'
    return Response.json(row)
  })
  const { panel, click, fire, go } = await open(t)
  assert.equal(reads, 0)
  assert.match(panel().textContent, /已跳过 1 个/)
  await click('已通过')
  await click('清除筛选')
  await click('工具重读')
  assert.match(panel().textContent, /JSON 格式错误.*<img src="private">.*invalid.*预览.*材料正文.*返修记录/s)
  assert.equal(panel().all('img').length, 0)
  const fill = async (tag: string, index: number, value: string) => {
    const field = panel().all(tag)[index]
    field.value = value
    await fire(field, tag === 'select' ? 'change' : 'input')
  }
  await fill('input', 0, '甲')
  await fill('textarea', 0, '[1]')
  await fill('textarea', 1, '修正编号')
  await fire(panel().one('button', '保存纠正'), 'click', 2)
  assert.equal(actions.length, 1)
  assert.match(panel().textContent, /未通过校验/)
  assert.equal(panel().all('textarea')[0].value, '[1]')
  await fill('textarea', 1, '核对编号')
  await click('保存纠正')
  assert.match(panel().textContent, /待核验的纠正答案.*甲.*\[1\].*核对编号/)
  assert.equal(panel().all('input')[0].value, '')
  await fill('input', 0, '乙')
  await fill('input', 1, '对照')
  await fill('textarea', 0, '依据')
  await fill('select', 2, 'passed')
  for (const checkbox of panel().all('input').slice(2)) {
    assert.ok(panel().one('button', '提交核验').attributes.has('disabled'))
    assert.equal(checkbox.checked, false)
    checkbox.checked = true
    await fire(checkbox)
  }
  await click('提交核验')
  assert.equal(actions.length, 3)
  assert.match(panel().textContent, /已通过的纠正答案/)
  assert.doesNotMatch(panel().textContent, /保存纠正/)
  await fill('input', 0, '丙')
  await fill('textarea', 0, '证据变化')
  await click('确认撤销')
  assert.match(panel().textContent, /历史核验结论不再生效.*保存纠正/)
  assert.doesNotMatch(panel().textContent, /已通过的纠正答案|提交核验/)
  assert.equal(reads, 4)
  await go('#knowledge')
  assert.doesNotMatch(panel()?.textContent ?? '', /材料正文/)
})

test('按响应原因提示，模型身份存疑时即使有答复和提案也只能查看或拒绝', async t => {
  const row = { ...sample('1'), signals: ['failed'] }
  let current = detail(row, '[1]')
  current.source.result.reason = 'model'
  current.history.push({ current_source: true, review: {
    action: 'propose', version, author: '甲', answer: '[]', reason: '模拟纠正',
  } })
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    if (path === '/api/candidates') return Response.json({ count: 1, items: [row], invalid_requests: 0 })
    return Response.json(path.endsWith('/detail') ? current : [])
  })
  const { panel, click } = await open(t)
  await click('11111111')
  assert.match(panel().textContent, /无法核实响应模型.*仅可查看或拒绝.*\[1\].*确认拒绝/s)
  assert.doesNotMatch(panel().textContent, /Gemma 原始答复|待核验的纠正答案|保存纠正|提交核验/)
  for (const [reason, answer, label] of [
    ['truncated', '[', '答复达到长度上限'],
    ['empty', ' ', '空白答复'],
    ['unexpected', '[]', '响应包含非预期工具调用或推理内容'],
    ['response', '[]', '响应异常'],
  ]) {
    current = detail(row, answer)
    current.source.result.reason = reason
    await click('刷新列表')
    await click('11111111')
    assert.ok(panel().textContent.includes('调用失败 · ' + label))
    assert.match(panel().textContent, /保存纠正/)
  }
})

test('切换样本时晚到的原文和失败响应均不可写，过期版本不得套用草稿', async t => {
  const a = sample('1')
  const b = sample('2', 'd')
  let finish!: (response: Response) => void
  let current: Response | undefined
  let writes = 0
  t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    if (path === '/api/candidates') return Response.json({ count: 2, invalid_requests: 0, items: [a, b] })
    if (path.endsWith('/review')) {
      writes++
      return Response.json({}, { status: 409 })
    }
    if (!path.endsWith('/detail')) return Response.json([])
    if (JSON.parse(String(init.body)).id === a.id) return new Promise<Response>(resolve => { finish = resolve })
    return current ?? Response.json({}, { status: 404 })
  })
  const { panel, click, fire } = await open(t)
  await click('11111111')
  await click('22222222')
  await act(async () => finish(Response.json(detail(a, '旧答案'))))
  assert.match(panel().textContent, /无法读取/)
  assert.doesNotMatch(panel().textContent, /旧答案|保存纠正/)
  async function load(value: CandidateDetail) {
    current = Response.json(value)
    await click('刷新列表')
    await click('22222222')
  }
  await load({ ...detail(b), version: 'c'.repeat(64) })
  assert.equal(panel().all('textarea').length, 0)
  await load(detail(b, null))
  assert.match(panel().textContent, /未收到答复.*确认拒绝/s)
  assert.doesNotMatch(panel().textContent, /保存纠正/)
  await load(detail(b, '   '))
  assert.match(panel().textContent, /空白答复.*编号数组/s)
  const roles = detail(b)
  roles.source.candidate.provided = [1]
  await load(roles)
  assert.match(panel().textContent, /planning、development/)
  for (const field of [...panel().all('input'), ...panel().all('textarea')]) {
    field.value = '模拟内容'
    await fire(field, 'input')
  }
  await click('保存纠正')
  assert.match(panel().textContent, /审核记录已变化/)
  assert.ok(panel().one('button', '保存纠正').attributes.has('disabled'))
  assert.equal(writes, 1)
})
