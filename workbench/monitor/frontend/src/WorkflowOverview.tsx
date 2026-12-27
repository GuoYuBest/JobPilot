import { Activity, Bot, FileCheck2, Terminal } from 'lucide-react'
import { useRef, useState, type MouseEvent } from 'react'

import WorkflowEdgeDetails, { type WorkflowEdgeDetail } from './WorkflowEdgeDetails'
import WorkflowViewport from './WorkflowViewport'

const roles = [
  { name: '总控 Agent', icon: Activity, kind: 'supervisor' },
  { name: '项目经理 Agent', icon: Bot, kind: 'agent' },
  { name: '开发 Agent', icon: Terminal, kind: 'request' },
  { name: '测试 Agent', icon: FileCheck2, kind: 'result' },
]

const [supervisor, manager, developer, tester] = roles.map(({ name }) => name)
const handoffs: readonly WorkflowEdgeDetail[] = [
  {
    label: '分派需求', from: supervisor, to: manager,
    entries: [{ title: '交接用户需求', detail: '总控 Agent 将用户目标、任务范围和验收要求交给项目经理 Agent。' }],
  },
  {
    label: '传递规划', from: manager, to: developer,
    entries: [{ title: '交接开发计划', detail: '项目经理 Agent 提交需求说明、任务拆分和验收标准。' }],
  },
  {
    label: '交付测试', from: developer, to: tester,
    entries: [{ title: '交接开发结果', detail: '开发 Agent 提交变更内容、自检结果和需要验证的场景。' }],
  },
]
const report: WorkflowEdgeDetail = {
  label: '中断上报 ×3', from: developer, to: supervisor,
  entries: [
    { title: '第 1 次上报 · 构建失败', detail: '开发 Agent 说明失败位置和已完成的步骤。' },
    { title: '第 2 次上报 · 回归验证失败', detail: '开发 Agent 回传失败的检查项及其影响。' },
    { title: '第 3 次上报 · 验证再次中断', detail: '总控 Agent 暂停该任务，等待核查。' },
  ],
}
const recovery: WorkflowEdgeDetail = {
  label: '下发恢复指令 ×2', from: supervisor, to: developer,
  entries: [
    { title: '第 1 次指令 · 修复构建', detail: '根据构建报告修复问题，在失败步骤重新验证。' },
    { title: '第 2 次指令 · 修复回归问题', detail: '检查失败场景，修正后重跑受影响的检查。' },
  ],
}
const result: WorkflowEdgeDetail = {
  label: '测试结果回传', from: tester, to: supervisor,
  entries: [{ title: '测试结束后回传', detail: '测试 Agent 将通过项、失败项和相关证据交给总控 Agent，由总控决定交付或返修。' }],
}

export default function WorkflowOverview({ requestId }: { requestId: string }) {
  const [selected, setSelected] = useState<WorkflowEdgeDetail | null>(null)
  const selectedButton = useRef<HTMLButtonElement>(null)

  const edge = (detail: WorkflowEdgeDetail, kind: string, hasTurns = false) => (
    <button type="button" className={`workflow-edge ${kind}`}
      aria-label={`${detail.from} → ${detail.to}，${detail.label}`} aria-expanded={selected === detail}
      onClick={(event: MouseEvent<HTMLButtonElement>) => {
        selectedButton.current = event.currentTarget
        setSelected(detail)
      }}>
      <span className="workflow-edge-hit workflow-edge-horizontal" aria-hidden="true" />
      {hasTurns && <>
        <span className="workflow-edge-hit workflow-edge-left" aria-hidden="true" />
        <span className="workflow-edge-hit workflow-edge-right" aria-hidden="true" />
      </>}
      <span className="workflow-edge-label">{detail.label}</span>
    </button>
  )

  return (
    <figure className="workflow-overview" aria-label="整体流程画布">
      <figcaption>
        <span>静态流程示意 · 多次中断示例</span>
        <span className="workflow-example-status">第 3 次中断后 · 暂停，等待核查</span>
      </figcaption>
      <WorkflowViewport diagramClassName="workflow-diagram" requestId={requestId} viewKind="overview">
        <div className="workflow-interruptions">
          {edge(report, 'workflow-interruption workflow-report', true)}
          {edge(recovery, 'workflow-interruption workflow-recovery', true)}
        </div>
        <ol className="workflow-roles">
          {roles.map(({ name, icon: Icon, kind }, index) => {
            const handoff = handoffs[index]
            return <li key={name} className="workflow-role">
              <div className="stage workflow-node">
                <span className={`step-icon ${kind}`}><Icon size={19} aria-hidden="true" /></span>
                <strong>{name}</strong>
              </div>
              {handoff && edge(handoff, 'workflow-forward')}
            </li>
          })}
        </ol>
        {edge(result, 'workflow-return', true)}
      </WorkflowViewport>
      {selected && <WorkflowEdgeDetails detail={{ ...selected, example: true }} onClose={() => {
        setSelected(null)
        selectedButton.current?.focus()
      }} />}
    </figure>
  )
}
