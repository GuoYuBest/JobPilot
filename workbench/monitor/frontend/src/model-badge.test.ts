import assert from 'node:assert/strict'
import { test } from 'node:test'
import { act } from 'react'
import { assistTasks } from './assist-api.ts'
import { cliStatus, logSource, modelName, modelRequest } from './labels.ts'
import { mountMonitor } from './monitor-test-page.ts'
import { buildTraces, type LogEvent } from './trace.ts'

function row(event: string, fields: Partial<LogEvent> = {}): LogEvent {
  return {
    request_id: 'fixture', timestamp: '2026-01-01T00:00:01Z',
    level: 'INFO', event, message: '模拟', ...fields,
  }
}

test('顶栏按请求和调用顺序显示模型，切换历史不沿用另一请求，明确标注配置来源', async t => {
  const reads: string[] = []
  t.mock.method(globalThis, 'fetch', async (path: string) => {
    reads.push(path)
    return Response.json([])
  })
  const { page, browser, pushEvents } = await mountMonitor(t, 'fixture')
  const header = () => page.one('header').textContent
  assert.match(header(), /暂无模型记录/)
  await pushEvents([
    row('gemma.requested', { model: 'gemma4:12b', model_source: 'requested' }),
    row('codex.requested', { request_id: 'other', model: 'gpt-5-mini', model_source: 'configured' }),
  ])
  assert.match(header(), /请求模型gemma4:12b/)
  assert.doesNotMatch(header(), /gpt-5/)
  await act(async () => {
    browser.location.hash = '#request=other'
    browser.dispatchEvent(new Event('hashchange'))
  })
  assert.match(header(), /Codex 配置gpt-5-mini/)
  await pushEvents([row('codex.requested', {
    request_id: 'other', role: 'backend_developer', model: 'gpt-6.3-astra', model_source: 'requested',
  })], true)
  assert.match(header(), /请求模型gpt-6.3-astra/)
  await pushEvents([row('codex.requested', { request_id: 'other' })], true)
  assert.match(header(), /Codex · 型号未记录/)
  await pushEvents([
    row('turn.completed', { request_id: 'other' }),
    row('request.resumed', { request_id: 'other' }),
  ], true)
  assert.match(header(), /模型未记录/)
  assert.ok(!reads.includes('/api/assist'))
})

test('旧调用缺少型号时只展示有明确来源的配置，绝不把辅助模型作为 Agent 实际调用', async t => {
  const models = Object.fromEntries(assistTasks.map(key => [key, 'gemma3:4b']))
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/assist' ? { models, agent_model: 'gemma4:12b' } : []))
  const { page, pushEvents } = await mountMonitor(t, 'fixture')
  await pushEvents([row('gemma.requested'), row('turn.completed')])
  assert.match(page.one('header').textContent, /本机配置gemma4:12b/)
  assert.doesNotMatch(page.one('header').textContent, /gemma3|请求模型/)
  await pushEvents([row('gemma.requested', { model: 'gemma3:1b', model_source: 'requested' })], true)
  assert.match(page.one('header').textContent, /请求模型gemma3:1b/)
})

test('模型来源不从共享轮次、外部文本或上一轮推断', () => {
  const gemma = row('gemma.requested', { role: 'test_engineer', model: 'gemma4:12b', model_source: 'requested' })
  const step = buildTraces([gemma])[0].steps[0]
  assert.equal(cliStatus(step), '已请求')
  assert.equal(logSource(gemma), '本机 Gemma')
  assert.equal(logSource(row('turn.completed')), '模型调用')
  assert.equal(modelName({ ...gemma, model: 'private/path' }), undefined)
  assert.equal(modelName({ ...gemma, model_source: 'configured' }), undefined)
  assert.equal(modelName({ ...gemma, event: 'turn.started' }), undefined)
  assert.equal(modelRequest([gemma, row('turn.completed'), row('request.resumed')]), undefined)
  assert.equal(modelRequest([row('codex.started'), row('turn.completed')])?.event, 'codex.started')
})

test('旧服务仅有通用轮次时将统一的辅助配置标明来源，切换到有来源的记录后清除', async t => {
  const models = Object.fromEntries(assistTasks.map(key => [key, 'gemma4:12b']))
  t.mock.method(globalThis, 'fetch', async (path: string) =>
    Response.json(path === '/api/assist' ? { models } : []))
  const { page, pushEvents } = await mountMonitor(t, 'fixture')
  await pushEvents([row('turn.completed')])
  assert.match(page.one('header').textContent, /辅助配置gemma4:12b/)
  await pushEvents([row('codex.started'), row('turn.completed')])
  assert.doesNotMatch(page.one('header').textContent, /gemma4/)
})
