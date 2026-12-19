import { useState, type ReactNode } from 'react'
import { ChevronRight } from 'lucide-react'
import { callMetrics, toolDuration } from './call-metrics'
import { ToolDetails } from './DispatchDetails'
import { timingSteps, type DispatchRun } from './dispatch'
import { ratio } from './evaluation'
import { duration, failureReason, formatCount, stateText, stepTitle } from './labels'
import type { FlowStep } from './execution-flow'
import type { Step } from './trace'
import './call-details.css'

type Metrics = ReturnType<typeof callMetrics>

function Usage({ data }: { data: Metrics }) {
  const { input, output, cached, uncached, total, reasoning, cacheWrite } = data
  if (!data.turns) return <p className="call-note">当前日志没有本次调用的 Token 用量记录。</p>
  const hit = input && cached !== undefined ? ratio(cached, input) : '—'
  return <>
    <div className="call-totals">
      <div><span>{data.partial ? '可见 Token' : '总 Token'}</span><strong>{formatCount(total)}</strong></div>
      <div><span>输入缓存命中率</span><strong>{hit}</strong></div>
    </div>
    {input !== undefined && input > 0 && cached !== undefined &&
      <progress className="call-hit" aria-label="输入缓存命中率" value={cached} max={input} />}
    <dl>
      <dt>输入 / 输出</dt><dd>{formatCount(input)} / {formatCount(output)}</dd>
      <dt>缓存输入</dt><dd>{formatCount(cached)}</dd>
      <dt>未缓存输入</dt><dd>{formatCount(uncached)}</dd>
      {reasoning !== undefined && <><dt>其中推理输出</dt><dd>{formatCount(reasoning)}</dd></>}
      {cacheWrite !== undefined && <><dt>缓存写入</dt><dd>{formatCount(cacheWrite)}</dd></>}
    </dl>
    <p className="call-note">统计了 {data.turns} 条用量记录。输入含缓存，输出含推理。</p>
  </>
}

function Timing({ data, run, count }: { data: Metrics; run?: DispatchRun; count: number }) {
  const steps = run?.tool_timings ? timingSteps(run.tool_timings).filter(([, n]) => n > 0) : []
  return <>
    <dl>
      <dt>整链耗时</dt><dd>{duration(data.chainMs)}</dd>
      <dt>模型累计{data.models > 0 && ' · ' + data.models + ' 次'}</dt><dd>{duration(data.modelMs)}</dd>
      <dt>工具累计{count > 0 && ' · ' + data.timedTools + '/' + count + ' 次'}</dt><dd>{duration(data.toolMs)}</dd>
    </dl>
    <p className="call-note">链包含模型调用，模型可能等待工具。工具只计有起止记录的调用，耗时可重叠。</p>
    {steps.length > 0 && <section aria-label="宿主步骤耗时">
      <h4>宿主步骤耗时</h4>
      <dl>{steps.map(([name, n, ms]) => (
        <div className="call-timing" key={name}><dt>{name} · {n} 次</dt><dd>{duration(ms)}</dd></div>
      ))}</dl>
    </section>}
  </>
}

function Tools({ tools, run, select }: { tools: Step[]; run?: DispatchRun; select: (step: Step) => void }) {
  const [all, setAll] = useState(false)
  const visible = all ? tools : tools.slice(0, 20)
  return <>
    {run && <ToolDetails run={run} inPanel />}
    {!tools.length && <p className="call-note">当前日志没有本次调用的逐次工具记录。</p>}
    {tools.length > 0 && <ol aria-label="本次工具执行明细">
      {visible.map((tool, i) => {
        const last = tool.events.at(-1)!
        return <li key={tool.id}>
          <button onClick={() => select(tool)}>
            <span className="call-index">{i + 1}</span>
            <span className="call-tool">
              <strong>{stepTitle(tool)}</strong>
              <small>
                <span className={tool.state}>{stateText[tool.state]}</span>
                {tool.state === 'failed' && ' · ' + failureReason(last)}
                {last.item_id && ' · ' + last.item_id}
              </small>
            </span>
            <span>{duration(toolDuration(tool))}</span><ChevronRight size={14} />
          </button>
        </li>
      })}
    </ol>}
    {visible.length < tools.length && <button className="link" onClick={() => setAll(true)}>
      展开其余 {tools.length - visible.length} 次
    </button>}
  </>
}

const sections = ['用量', '耗时', '工具', '信息'] as const

export function CallDetails({ step, tools, select, children }: {
  step: FlowStep; tools: Step[]; select: (step: Step) => void; children: ReactNode
}) {
  const [section, setSection] = useState<typeof sections[number]>('用量')
  const info = <dl>{children}</dl>
  if (step.kind !== 'agent' || !step.agentCallId) return info
  const data = callMetrics(step, tools)
  return <div className="call-details">
    <div className="switch" role="group" aria-label="本次调用详情">
      {sections.map(name => <button key={name} aria-pressed={section === name} onClick={() => setSection(name)}>
        {name}{name === '工具' && tools.length > 0 ? ' ' + tools.length : ''}
      </button>)}
    </div>
    {section !== '信息' && (step.events.length === 0
      ? <p className="call-note">仅有任务快照，未记录的指标显示为 —。</p>
      : data.partial && <p className="call-note">记录不完整，仅统计当前可见数据。</p>)}
    {section === '用量' && <Usage data={data} />}
    {section === '耗时' && <Timing data={data} run={step.run} count={tools.length} />}
    {section === '工具' && <Tools tools={tools} run={step.run} select={select} />}
    {section === '信息' && info}
  </div>
}
