import assert from 'node:assert/strict'
import { test } from 'node:test'
import { applyPilotStatus, isPilotStatusList } from './pilot-status.ts'
import type { PilotStatus } from './pilot-contracts.ts'
import { buildTraces, emptyTrace } from './trace.ts'

const id = 'a'.repeat(32)
const original = buildTraces(['pilot.plan.dispatched', 'pilot.manager.ready', 'pilot.review.completed',
  'pilot.codex.started', 'pilot.codex.completed'].map((event, ms) => ({
  request_id: id, role: 'pilot', timestamp: new Date(ms).toISOString(), message: '', event, level: 'INFO',
})), 10)
const record: PilotStatus = {
  request_id: id, stage: 'codex', state: 'blocked', label: '等待人工批准',
  recovery: '请原宿主核对', automatic_repairs: 3, manual_repairs: 2, unclassified_repairs: 8,
}

test('只有同号任务状态可覆盖旧完成日志，保留历史事件与手动次数', () => {
  assert.equal(original[0].pilot?.state, 'success')
  const [trace, other] = applyPilotStatus([...original, emptyTrace('b')], [record], false)
  assert.equal(trace.state, 'blocked')
  assert.equal(trace.pilot?.current.label, record.label)
  assert.equal(trace.pilot?.current.event, undefined)
  assert.equal(trace.pilot?.stages.find(stage => stage.key === 'codex')?.event, undefined)
  assert.deepEqual(trace.pilot?.events, [])
  assert.equal(trace.pilot?.recovery, record.recovery)
  assert.equal(trace.pilot?.repairRound, 13)
  assert.equal(trace.pilot?.manualRepairs, 2)
  assert.equal(trace.pilot?.unclassifiedRepairs, 8)
  assert.equal(trace.events, original[0].events)
  assert.equal(original[0].pilot?.state, 'success')
  assert.equal(other.pilot, undefined)
})

test('失败或首读未确认时不能沿用成功和过期操作提示，已查无记录才用历史', () => {
  for (const [data, failed] of [[undefined, false], [undefined, true], [[record], true]] as const) {
    const [trace] = applyPilotStatus(original, data && [...data], failed)
    assert.equal(trace.pilot?.state, 'unknown')
    assert.equal(trace.pilot?.current.state, 'unknown')
    assert.equal(trace.pilot?.current.event, undefined)
    assert.equal(trace.pilot?.recovery, undefined)
  }
  assert.equal(applyPilotStatus(original, [], false)[0], original[0])
})

test('窗口外的研发记录使用保存的阶段，不能伪造日志和时间', () => {
  const [trace] = applyPilotStatus([], [record], false)
  assert.equal(trace.pilot?.current.key, 'codex')
  assert.equal(trace.pilot?.label, record.label)
  assert.equal(trace.startedAt, '')
  assert.deepEqual(trace.events, [])
  assert.equal(applyPilotStatus([], [record], true)[0].state, 'unknown')
})

test('拒绝重复编号、无效阶段、额外字段和越界轮数', () => {
  assert.ok(isPilotStatusList([]))
  assert.ok(isPilotStatusList([record]))
  assert.ok(!isPilotStatusList([record, record]))
  for (const invalid of [{ stage: 'bad' }, { request_id: '-' }, { manual_repairs: -1 }, { recovery: '' },
    { automatic_repairs: Number.MAX_SAFE_INTEGER }, { state: 'done' }, { token: 'example' }])
    assert.ok(!isPilotStatusList([{ ...record, ...invalid }]))
})

test('开工拒绝只有日志时保留原因，不能覆盖原阶段或延续到已交付状态', () => {
  const history = buildTraces(['pilot.plan.dispatched', 'pilot.manager.ready', 'pilot.review.completed',
    'pilot.launch.permission.blocked'].map((event, ms) => ({
    request_id: id, role: 'pilot', timestamp: new Date(ms).toISOString(), message: '', event, level: 'INFO',
  })), 10)
  const approved: PilotStatus = { ...record, stage: 'review', state: 'unknown', label: '规划已复核',
    automatic_repairs: 0, manual_repairs: 0, unclassified_repairs: 0, recovery: null }
  const pending = applyPilotStatus(history, [approved], false)[0].pilot
  assert.equal(pending?.label, '规划已复核')
  assert.match(pending?.recovery ?? '', /写入权限不足/)
  const done = { ...approved, stage: 'codex' as const, state: 'success' as const, label: '已交付' }
  assert.equal(applyPilotStatus(history, [done], false)[0].pilot?.recovery, undefined)
})
