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
import { StatusIcon, StepIcon } from './FlowPanel'
import {
  callLabel,
  cliStatus,
  clockTime,
  duration,
  entryName,
  failureReason,
  formatCount,
  instanceLabel,
  intentName,
  resultTitle,
  roleList,
  sandboxName,
  stateText,
  statusName,
  stepTitle,
  tokens,
  toolCaller,
  toolList,
  toolType,
} from './labels'
import type { Step, Trace } from './trace'

export function CopyButton({ text, label, requestId = false }: { text: string; label: string; requestId?: boolean }) {
  const [state, setState] = useState('')
  async function copy() {
    setState('复制中')
    try {
      await navigator.clipboard.writeText(text)
      setState('已复制')
    } catch {
      setState('请手动复制')
    }
    window.setTimeout(() => setState(''), 1500)
  }
  return (
    <button
      className={requestId ? 'id-copy' : 'outline'}
      title={requestId ? text : label}
      aria-label={label}
      disabled={state === '复制中'}
      onClick={() => void copy()}
    >
      <span aria-live="polite">{state || (requestId ? '#' + text.slice(0, 8) : label)}</span>
      {state === '已复制' ? <Check size={14} /> : <Copy size={14} />}
    </button>
  )
}

export function CopyId({ id }: { id: string }) {
  return <CopyButton text={id} label="复制请求 ID" requestId />
}

export function StatePill({ trace }: { trace: Trace }) {
  return (
    <span className={'pill ' + trace.state}>
      <i />
      {resultTitle(trace)}
    </span>
  )
}

export function RequestOverview({ trace }: { trace: Trace }) {
  return (
    <dl className="request-facts" aria-label="请求概览">
      <div>
        <dt>脱敏摘要</dt>
        <dd>{trace.requestSummary ?? '未记录'}</dd>
      </div>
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
      {trace.toolCount > 0 && (
        <div>
          <dt>工具</dt>
          <dd>{toolList(trace.steps)}</dd>
        </div>
      )}
    </dl>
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
          <span>总耗时</span>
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

export function Details({ trace, step, seeLogs }: { trace: Trace; step: Step; seeLogs: () => void }) {
  const events = step.events
  const last = events[events.length - 1]
  const first = events[0]
  const request = events.find((e) => e.event === 'request.started')
  const cli = cliStatus(step)
  const model = events.find((e) => e.event.startsWith('model.') && e.elapsed_ms != null)
  const sandbox = events.find((e) => e.sandbox)?.sandbox
  const tools = trace.steps.filter((s) => s.parentId === step.id)
  const failed = tools.filter((s) => s.state === 'failed').length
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
        <div className="node-identity">
          <StepIcon step={step} />
          <div>
            <h3>{stepTitle(step)}</h3>
            <small>{subtitle}</small>
          </div>
          <span className={'state ' + step.state}>
            <StatusIcon state={step.state} />
            {stateText[step.state]}
          </span>
        </div>
        <dl>
          {step.kind === 'agent' && (
            <>
              <dt>实际调用</dt>
              <dd>{callLabel(step)}{step.calledAt && ' · ' + clockTime(step.calledAt)}</dd>
              <dt>实例状态</dt>
              <dd>{instanceLabel(step) ?? '未记录'}</dd>
            </>
          )}
          {step.kind === 'request' && (
            <>
              <dt>脱敏摘要</dt>
              <dd>{trace.requestSummary ?? '未记录'}</dd>
              <dt>请求 ID</dt>
              <dd>
                <CopyId id={trace.id} />
              </dd>
              <dt>请求来源</dt>
              <dd>{entryName(trace.entry)}</dd>
              <dt>授权执行</dt>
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
              <dd>{toolCaller(step)}</dd>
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
          <dt>{step.kind === 'agent' ? '首次记录' : '发生时间'}</dt>
          <dd>{clockTime(step.startedAt)}</dd>
          {cli && (
            <>
              <dt>Codex CLI</dt>
              <dd>{cli}</dd>
            </>
          )}
          {sandbox && (
            <>
              <dt>请求权限</dt>
              <dd>{sandboxName(sandbox)}</dd>
            </>
          )}
          {step.kind !== 'request' && (
            <>
              <dt>{step.kind === 'result' ? '请求总耗时' : '节点耗时'}</dt>
              <dd>{duration(step.elapsedMs)}</dd>
            </>
          )}
          {model && duration(model.elapsed_ms) !== duration(step.elapsedMs) && (
            <>
              <dt>模型耗时</dt>
              <dd>{duration(model.elapsed_ms)}</dd>
            </>
          )}
          {tokens(step) != null && (
            <>
              <dt>输入 / 输出</dt>
              <dd title="Token">
                {formatCount(step.inputTokens)} / {formatCount(step.outputTokens)}
              </dd>
            </>
          )}
          {tools.length > 0 && (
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
        </dl>
      </div>
      <button className="related" onClick={seeLogs}>
        <FileText size={15} /> 查看相关日志 <ArrowDownToLine size={14} />
      </button>
    </section>
  )
}
