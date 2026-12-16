import { roleName, statusName } from './labels.ts'
import { isRequestId, selectTrace } from './request-link.ts'
import type { State, Trace } from './trace.ts'
import {
  requirementGaps,
  requirementIssue,
  roleReports,
  type Draft,
  type Task,
  type previewOrder,
} from './work-plan.ts'

const roleSteps: Record<string, string> = {
  frontend_developer: 'Agent 开发',
  backend_developer: 'Agent 开发',
  test_engineer: '测试验证',
  code_reviewer: '代码审查',
  project_manager: '项目经理',
}

type Evidence = {
  state: State | 'pending'
  hint: string
}

// 只汇总当前窗口内与本项相符的记录。执行标记来自请求，不能代表任务已获授权或验收。
function inspectRequest(task: Task, trace: Trace, readOnly: boolean, authorized?: boolean): Evidence {
  const unknown = (hint: string): Evidence => ({ state: 'unknown', hint })
  if (trace.events.some((event) => event.event === 'request.tracking.failed')) {
    return unknown('请求监测中断，请核对原始回执和工作区。')
  }
  if (trace.events.some((event) => event.event === 'intent.blocked')) {
    return { state: 'blocked', hint: '分派受限，请核对角色、操作和执行权限。' }
  }
  const reports = roleReports(trace, task.role)
  if (reports.length > 1) return unknown('存在多份角色回执，请核对监测记录。')
  if (trace.events.some((e) => e.role === task.role && e.event === 'execution.invalid')) {
    return unknown('角色执行回执无效，请核对原始结果。')
  }
  const status = reports[0]?.status
  if (status === 'blocked' || status === 'failed') {
    return { state: status, hint: roleName(task.role) + '回执显示' + statusName(status) + '，请查看监测。' }
  }
  if (trace.state === 'failed' || trace.state === 'blocked') {
    return { state: trace.state, hint: '请求' + statusName(trace.status) + '，请查看监测并核对结果。' }
  }
  const called = trace.calledRoles.includes(task.role)
  if (trace.calledRoles.length > 1) return unknown('关联请求调用了多个角色，请核对单项交接记录。')
  if (!called && trace.calledRoles.length) return unknown('实际调用角色不符，请核对关联编号。')
  if (trace.state === 'running') {
    return {
      state: 'running',
      hint: called ? roleName(task.role) + '已调用，等待请求结束。' : '等待角色调用。',
    }
  }
  const ends = trace.events.filter((e) => e.event === 'request.finished')
  if (trace.status !== 'routed' || ends.length !== 1 || !ends[0].intent) {
    return unknown('未见唯一、明确的分派结果，请核对请求。')
  }
  if (!called) return unknown('未见' + roleName(task.role) + '的调用，请核对关联编号。')
  if (readOnly) {
    if (trace.intent !== 'discussion' && trace.intent !== 'draft') return unknown('请核对只读请求的意图。')
  } else {
    if (trace.intent !== 'execution') return unknown('未取得执行结果，讨论或草案不能代替开发和测试。')
    if (!authorized) return unknown('缺少请求执行授权记录，请在项目对话中核对。')
    if (status !== 'completed') return unknown('未见对应角色的完成回执，请核对监测记录。')
  }
  return { state: 'success', hint: '请按验收标准核对原始答复和交付物。' }
}

export function trackTasks(tasks: Task[], links: Record<number, string>, traces: Trace[]) {
  const seen = new Set<string>()
  const repeated = new Set<string>()
  for (const task of tasks) {
    const id = links[task.id]?.trim()
    if (!id) continue
    if (seen.has(id)) repeated.add(id)
    seen.add(id)
  }
  return tasks.map((task) => {
    const readOnly = task.role === 'project_manager' || task.role === 'code_reviewer'
    const request = links[task.id] ?? ''
    const id = request.trim()
    const valid = isRequestId(id)
    const trace = valid ? selectTrace(traces, id) : undefined
    const starts = trace?.events.filter((event) => event.event === 'request.started')
    const authorized = starts?.length === 1 && !repeated.has(id) ? starts[0].authorized : undefined
    let evidence: Evidence
    if (!id) {
      evidence = {
        state: 'pending',
        hint: readOnly
          ? '请手动交接只读材料，再关联请求。'
          : '请先核对前置任务，在项目对话单独授权后关联请求。',
      }
    } else if (!valid) evidence = { state: 'unknown', hint: '编号无效，请粘贴完整请求编号。' }
    else if (repeated.has(id)) evidence = { state: 'unknown', hint: '多项任务关联了同一请求，请逐项核对。' }
    else if (!trace) evidence = { state: 'unknown', hint: '当前窗口未找到，结果未确认。' }
    else if (starts?.length !== 1)
      evidence = { state: 'unknown', hint: '请求开始记录缺失或重复，请核对编号。' }
    else evidence = inspectRequest(task, trace, readOnly, authorized)
    return { task, step: roleSteps[task.role], readOnly, request, trace, authorized, ...evidence }
  })
}

export type TaskRecord = ReturnType<typeof trackTasks>[number]
type Milestone = { title: string; label: string; state?: State }
type Focus = { title: string; hint: string; stage: number; target: string }

function firstIssue(records: TaskRecord[]) {
  return (
    records.find((r) => r.state === 'failed' || r.state === 'blocked') ??
    records.find((r) => r.state === 'unknown')
  )
}

function roleMilestone(title: string, group: TaskRecord[], ready: boolean): Milestone {
  if (!ready) return { title, label: '待安排' }
  if (!group.length) return { title, label: '未安排' }
  const problem = firstIssue(group)
  if (problem?.state === 'blocked') return { title, label: '受阻', state: 'blocked' }
  if (problem?.state === 'failed') return { title, label: '失败', state: 'failed' }
  if (problem) return { title, label: '待核对', state: 'unknown' }
  if (group.some((r) => r.state === 'running')) return { title, label: '请求中', state: 'running' }
  const count = group.filter((r) => r.state === 'success').length
  return {
    title,
    label: (group[0].readOnly ? '答复 ' : '回执 ') + count + '/' + group.length,
    state: count === group.length ? 'success' : undefined,
  }
}

export function planProgress(
  original: string,
  draft: Draft,
  confirmed: boolean,
  preview: ReturnType<typeof previewOrder>,
  records: TaskRecord[],
) {
  const { structure, validation } = requirementGaps(original, draft)
  const issue = requirementIssue(original, draft)
  const ready = confirmed && records.length > 0
  const execution = records.filter((r) => !r.readOnly)
  const marked = execution.filter(
    ({ authorized, trace, task }) =>
      authorized &&
      trace?.intent === 'execution' &&
      trace.calledRoles.length === 1 &&
      trace.calledRoles.includes(task.role),
  ).length
  const returned = records.filter((r) => r.state === 'success').length
  const steps: Milestone[] = [
    {
      title: '需求整理',
      label: structure === 'questions' ? '待澄清' : structure ? '待填写' : '已填写',
      state: structure === 'questions' ? 'blocked' : structure ? undefined : 'success',
    },
    {
      title: '合理性验证',
      label: validation ? '待记录' : '已记录',
      state: validation ? undefined : 'success',
    },
    { title: '需求确认', label: confirmed ? '已确认' : '待确认', state: confirmed ? 'success' : undefined },
    {
      title: '任务拆分',
      label: ready ? records.length + ' 项' : preview.issue ? '需调整' : '待拆分',
      state: ready ? 'success' : preview.issue ? 'blocked' : undefined,
    },
    {
      title: '开发授权',
      label: !ready ? '另行授权' : !execution.length ? '仅只读' : marked + '/' + execution.length + ' 有记录',
      state: marked && marked === execution.length ? 'success' : undefined,
    },
  ]
  for (const title of new Set(Object.values(roleSteps))) {
    const group = records.filter((r) => r.step === title)
    if (!group.length && title === '项目经理') continue
    steps.push(roleMilestone(title, group, ready))
  }
  steps.push({ title: '验收交付', label: ready && returned === records.length ? '待人工验收' : '待回执' })

  let focus: Focus
  if (issue) {
    focus = {
      title: structure ? '需求整理' : '合理性验证',
      hint: issue,
      stage: 0,
      target: 'plan-' + (structure ?? validation),
    }
  } else if (!confirmed) {
    focus = {
      title: '需求确认',
      hint: '请核对原话和验证依据。确认需求不授予开发权限。',
      stage: 0,
      target: 'plan-confirm',
    }
  } else if (!ready) {
    focus = {
      title: '任务拆分',
      hint: preview.issue ?? '请添加任务，指定角色、优先级和验收标准。',
      stage: 1,
      target: 'plan-editor',
    }
  } else {
    const current =
      firstIssue(records) ??
      records.find((r) => r.state === 'running') ??
      records.find((r) => r.state === 'pending')
    focus = current
      ? {
          title: current.state === 'pending' && !current.readOnly ? '开发授权' : current.step,
          hint: 'T' + current.task.id + ' · ' + current.hint,
          stage: 2,
          target: 'plan-link-' + current.task.id,
        }
      : {
          title: '验收交付',
          hint: '关联请求已完成。请逐项核对交付物、测试和审查结果，本页未同步验收结论。',
          stage: 2,
          target: 'plan-schedule',
        }
  }
  return { steps, focus, issue }
}
