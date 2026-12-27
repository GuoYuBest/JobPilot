import {
  ArrowDownToLine,
  ChevronRight,
  CircleAlert,
  Clock3,
  Coins,
  Copy,
  Check,
  FileText,
  ListChecks,
  Wrench,
} from 'lucide-react'
import { useState } from 'react'
import { CallDetails } from './CallDetails'
import { toolDuration } from './call-metrics'
import { ratio } from './evaluation'
import { StatusIcon, StepIcon } from './FlowPanel'
import { stepEvidence, type FlowStep } from './execution-flow'
import { showPlan } from './PlanDetails'
import type { TaskView } from './task-api'
import type { Workflow } from './workflow'
import {
  callLabel,
  cliStatus,
  clockTime,
  duration,
  entryName,
  failureReason,
  formatCount,
  instanceLabel,
  modelName,
  modelRequest,
  intentName,
  resultTitle,
  roleList,
  roleName,
  sandboxName,
  stateText,
  statusName,
  stepTitle,
  tokens,
  toolCaller,
  toolList,
  toolParent,
  toolType,
} from './labels'
import type { Step, Trace } from './trace'
import { firstPass, rework, toolQuality } from './quality'

export function CopyId({ id, label = '请求 ID' }: { id: string; label?: string }) {
  const [state, setState] = useState('')
  async function copy() {
    setState('复制中')
    try {
      await navigator.clipboard.writeText(id)
      setState('已复制')
    } catch {
      setState('请手动复制')
    }
    window.setTimeout(() => setState(''), 1500)
  }
  return (
    <button
      className="id-copy"
      title={id}
      aria-label={'复制' + label}
      disabled={state === '复制中'}
      onClick={() => void copy()}
    >
      <span aria-live="polite">{state || '#' + id.slice(0, 8)}</span>
      {state === '已复制' ? <Check size={14} /> : <Copy size={14} />}
    </button>
  )
}

export function StatePill({ trace }: { trace: Trace }) {
  return (
    <span className={'pill ' + (trace.pilot?.state ?? trace.state)}>
      <i />
      {trace.status === 'routed' && !trace.pilot ? statusName(trace.status) : resultTitle(trace)}
    </span>
  )
}

export function RequestOverview({ trace }: { trace: Trace }) {
  return (
    <dl className="request-facts" aria-label="请求概览">
      <div>
        <dt>{trace.originalSummary ? '请求摘要' : '日志摘要'}</dt>
        <dd>{trace.originalSummary ?? trace.requestSummary ?? '未记录'}</dd>
      </div>
      {!trace.pilot && <>
        <div>
          <dt>意图</dt>
          <dd>{trace.intent ? intentName(trace.intent) : '未记录'}</dd>
        </div>
        <div>
          <dt>候选角色</dt>
          <dd>{roleList(trace.candidateRoles)}</dd>
        </div>
        <div>
          <dt>实际调用</dt>
          <dd>{roleList(trace.calledRoles)}</dd>
        </div>
      </>}
      {trace.toolCount > 0 && (
        <div>
          <dt>工具</dt>
          <dd>{toolList(trace.steps)}</dd>
        </div>
      )}
    </dl>
  )
}

export function Quality({ trace, traces }: { trace: Trace; traces: Trace[] }) {
  const { total, groups } = toolQuality(trace)
  const repair = rework(trace)
  if (!groups.length && !repair.returned) return null
  const first = firstPass(traces)
  return (
    <details className="quality panel">
      <summary>
        工具与返工分析
        <span>已确认 {total.finished} 次 · 已识别异常 {total.errors} 次 · 校验未通过 {total.checks} 次</span>
        {repair.returned > 0 && <b>缺陷退回 {repair.returned} 次</b>}
      </summary>
      {groups.length > 0 && (
        <table aria-label="当前请求工具结果">
          <thead>
            <tr>
              {['调用角色', '工具', '已确认', '已识别异常', '异常占比', '校验未通过', '检索无匹配', '原因未知', '待确认'].map(
                label => <th key={label}>{label}</th>
              )}
            </tr>
          </thead>
          <tbody>
            {groups.map(row => (
              <tr key={[row.role, row.name].join('/')}>
                <td>{roleName(row.role)}</td><td>{row.name}</td><td>{row.finished}</td>
                <td>{row.errors}</td><td>{ratio(row.errors, row.finished)}</td><td>{row.checks}</td>
                <td>{row.empty}</td><td>{row.unknown}</td><td>{row.pending}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p>异常占比按已确认调用计算，单列校验失败、无匹配和原因未知。进行中或未确认的调用不计入分母。原始日志保持不变。</p>
      {(repair.returned > 0 || repair.rounds > 0) && (
        <p>
          本请求可见记录 · 修复完成 {repair.rounds || '—'} 轮 · 同项问题描述重复 {repair.repeated || '—'} 批
          {repair.returned > 0 && <> · 首次退回后模型累计 {duration(repair.elapsedMs)} · {formatCount(repair.tokens)} Token（含复测及审查）</>}
        </p>
      )}
      {first.total > 0 && (
        <p>当前日志窗口 · 开发首轮通过 {first.passed}/{first.total}（{ratio(first.passed, first.total)}）。仅统计有开始记录且已退回或审查通过的开发请求。</p>
      )}
    </details>
  )
}

export function Metrics({ trace, onErrors }: { trace: Trace; onErrors: () => void }) {
  const errors = trace.events.filter((e) => ['ERROR', 'CRITICAL'].includes(e.level)).length
  return (
    <div className="metrics">
      <section>
        <span className="metric-icon violet">
          <Clock3 />
        </span>
        <div>
          <span>{trace.events.some((e) => e.event === 'request.resumed') ? '本次调用耗时' : '总耗时'}</span>
          <strong>
            {duration(trace.elapsedMs).split(' ')[0]} <small>{duration(trace.elapsedMs).split(' ')[1]}</small>
          </strong>
        </div>
      </section>
      <section title={`输入 ${formatCount(trace.inputTokens)}，输出 ${formatCount(trace.outputTokens)}`}>
        <span className="metric-icon blue">
          <Coins />
        </span>
        <div>
          <span>Token 用量</span>
          <strong>{formatCount(tokens(trace))}</strong>
        </div>
      </section>
      <section title={'其中 ' + trace.failedTools + ' 次工具调用失败'}>
        <span className="metric-icon teal">
          <Wrench />
        </span>
        <div>
          <span>工具调用</span>
          <strong>
            {trace.toolCount} <small>次</small>
          </strong>
        </div>
      </section>
      <button type="button" onClick={onErrors} title="点击查看错误日志">
        <span className="metric-icon red">
          <CircleAlert />
        </span>
        <div>
          <span>错误日志</span>
          <strong className={errors ? 'danger-text' : ''}>
            {errors} <small>条</small>
          </strong>
        </div>
        <ChevronRight size={16} />
      </button>
    </div>
  )
}

export function Details({ trace, step, select, seeLogs, workflow, task, openPlan = showPlan }: {
  select: (step: Step) => void
  trace: Trace; step: FlowStep; seeLogs: () => void; workflow?: Workflow | null; task?: TaskView
  openPlan?: typeof showPlan
}) {
  const evidence = stepEvidence(step, trace, workflow, task)
  const single = step.kind === 'agent' && !!step.agentCallId
  const parent = step.kind === 'tool' ? toolParent(step, trace) : undefined
  const events = step.events
  const last = events[events.length - 1]
  const first = events[0]
  const request = events.find((e) => e.event === 'request.started')
  const cli = cliStatus(step)
  const requestModel = modelRequest(events)
  const model = modelName(requestModel)
  const chains = events.filter((e) => e.event === 'chain.completed' || e.event === 'chain.failed')
  const models = events.flatMap((e) => e.event.startsWith('model.') && e.elapsed_ms != null ? [e.elapsed_ms] : [])
  const modelMs = models.reduce((total, value) => total + value, 0)
  const sandbox = events.find((e) => e.sandbox)?.sandbox
  const tools = trace.steps.filter((s) => s.parentId === step.id)
  const failed = tools.filter((s) => s.state === 'failed').length
  const status = step.activity === 'stale' ? '待核实'
    : step.activity === 'live' ? stateText.running
    : step.call?.result ?? (events.length ? stateText[step.state] : '计划参与')
  const subtitle =
    step.kind === 'agent'
      ? step.role
      : step.kind === 'tool'
        ? toolType(step.toolType)
        : step.kind === 'request'
          ? first.event
          : step.kind === 'intent'
            ? 'intent'
            : 'request.finished'
  return (
    <section className="panel details">
      <div className="panel-bar">
        <h2>
          <ListChecks />
          节点详情
        </h2>
      </div>
      <div className="detail-body" key={step.id}>
        <div className={'node-identity' + (step.call ? ' call-identity' : '')}>
          <StepIcon step={step} />
          <div>
            <h3>{stepTitle(step)}</h3>
            <small>{subtitle}</small>
          </div>
          <span className={'state ' + step.state}>
            <StatusIcon state={step.state} label={step.call ? status : undefined} />
            {status}
          </span>
        </div>
        <CallDetails step={step} tools={tools} select={select}>
          {step.agentCallId && (
            <>
              <dt>角色调用 ID</dt>
              <dd><CopyId id={step.agentCallId} label="角色调用 ID" /></dd>
            </>
          )}
          {step.kind === 'agent' && (
            <>
              <dt>实际调用</dt>
              <dd>
                {callLabel(step)}
                {step.calledAt && ' · ' + clockTime(step.calledAt)}
              </dd>
              <dt>实例状态</dt>
              <dd>{instanceLabel(step) ?? '未记录'}</dd>
            </>
          )}
          {step.kind === 'request' && (
            <>
              <dt>{trace.originalSummary ? '请求摘要' : '日志摘要'}</dt>
              <dd>{trace.originalSummary ?? trace.requestSummary ?? '未记录'}</dd>
              <dt>请求 ID</dt>
              <dd>
                <CopyId id={trace.id} />
              </dd>
              <dt>请求来源</dt>
              <dd>{entryName(trace.entry)}</dd>
              <dt>初始执行授权</dt>
              <dd>{request?.authorized == null ? '未记录' : request.authorized ? '是' : '否'}</dd>
            </>
          )}
          {step.kind === 'tool' && (
            <>
              {step.state === 'failed' && (
                <>
                  <dt>失败原因</dt>
                  <dd className="danger-text">{failureReason(last)}</dd>
                </>
              )}
              {!step.toolName && !step.toolAction && (
                <>
                  <dt>具体名称</dt>
                  <dd>未记录</dd>
                </>
              )}
              <dt>调用编号</dt>
              <dd>{first.item_id ?? '—'}</dd>
              <dt>调用方</dt>
              <dd>{parent ? <button className="link" onClick={() => select(parent)}>{stepTitle(parent)}</button>
                : toolCaller(step)}</dd>
              {last.exit_code != null && (
                <>
                  <dt>退出码</dt>
                  <dd className={last.exit_code !== 0 ? 'danger-text' : ''}>{last.exit_code}</dd>
                </>
              )}
              {last.file_count != null && (
                <>
                  <dt>文件数</dt>
                  <dd>{last.file_count}</dd>
                </>
              )}
            </>
          )}
          {step.kind === 'result' && (
            <>
              <dt>路由状态</dt>
              <dd>{statusName(trace.status)}</dd>
            </>
          )}
          {(step.kind === 'intent' || step.kind === 'result') && (
            <>
              <dt>识别意图</dt>
              <dd>{trace.intent ? intentName(trace.intent) : '—'}</dd>
              <dt>候选角色</dt>
              <dd>{roleList(trace.candidateRoles)}</dd>
              <dt>实际调用</dt>
              <dd>{roleList(trace.calledRoles)}</dd>
            </>
          )}
          {evidence.map(row => (
            <div className="node-evidence" key={row.key}>
              <dt>{row.name}</dt>
              <dd title={task && row.key === 'document' ? undefined : row.detail}>{row.label}</dd>
            </div>
          ))}
          {step.startedAt && <>
            <dt>{step.kind === 'agent' ? '首次记录' : '发生时间'}</dt>
            <dd>{clockTime(step.startedAt)}</dd>
          </>}
          {model && (
            <>
              <dt>{requestModel?.model_source === 'configured' ? '配置模型' : '请求模型'}</dt>
              <dd title={model}>{model}</dd>
            </>
          )}
          {step.run && <>
            <dt>调度模型</dt><dd>{step.run.model ?? '—'}</dd>
            <dt>推理档位</dt><dd>{step.run.effort ?? '—'}{step.run.escalated && ' · 已升级'}</dd>
            <dt>上下文字符数</dt><dd>{formatCount(step.run.context_chars ?? undefined)}</dd>
          </>}
          {cli && (
            <>
              <dt>{requestModel?.event === 'gemma.requested' ? '本机 Gemma'
                : requestModel?.event.startsWith('codex.') ? 'Codex CLI' : '模型调用'}</dt>
              <dd>{cli}</dd>
            </>
          )}
          {sandbox && (
            <>
              <dt>请求权限</dt>
              <dd>{sandboxName(sandbox)}</dd>
            </>
          )}
          {!single && step.kind !== 'request' && (
            <>
              <dt>{step.kind === 'result' ? '本次调用耗时' : chains.length > 1 ? '已记录累计耗时' : '节点耗时'}</dt>
              <dd>{duration(step.kind === 'tool' && step.agentCallId ? toolDuration(step) : step.elapsedMs)}</dd>
            </>
          )}
          {!single && chains.length > 1 && (
            <>
              <dt>末次链耗时</dt>
              <dd>{duration(chains.at(-1)?.elapsed_ms)} · 共 {chains.length} 次结束记录</dd>
            </>
          )}
          {!single && models.length > 0 && duration(modelMs) !== duration(step.elapsedMs) && (
            <>
              <dt>模型累计耗时</dt>
              <dd>{duration(modelMs)}</dd>
            </>
          )}
          {!single && tokens(step) != null && (
            <>
              <dt>输入 / 输出</dt>
              <dd title="Token">
                {formatCount(step.inputTokens)} / {formatCount(step.outputTokens)}
              </dd>
            </>
          )}
          {!single && tools.length > 0 && (
            <>
              <dt>工具调用</dt>
              <dd>
                {tools.length} 次{failed > 0 && <span className="danger-text"> · {failed} 次失败</span>}
              </dd>
              <dt>所用工具</dt>
              <dd>{toolList(tools)}</dd>
            </>
          )}
          {step.kind === 'tool' && step.state === 'failed' && (
            <>
              <dt>请求结果</dt>
              <dd>{resultTitle(trace)}</dd>
            </>
          )}
          {step.kind === 'request' && (
            <>
              <dt>事件总数</dt>
              <dd>{trace.events.length}</dd>
            </>
          )}
        </CallDetails>
      </div>
      {step.kind === 'agent' && (
        <div className="plan-links">
          <button className="link" onClick={() => openPlan('plan-document')}>需求文档</button>
          <button className="link" onClick={() => openPlan('plan-tasks')}>子任务与回执</button>
        </div>
      )}
      <button className="related" onClick={seeLogs} disabled={!events.length && !tools.length}>
        <FileText size={15} /> 查看相关日志 <ArrowDownToLine size={14} />
      </button>
    </section>
  )
}
