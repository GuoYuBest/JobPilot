import { Activity, Bot, FileCheck2, Terminal } from 'lucide-react'

const roles = [
  { name: '总控 Agent', icon: Activity, kind: 'supervisor' },
  { name: '项目经理 Agent', icon: Bot, kind: 'agent' },
  { name: '开发 Agent', icon: Terminal, kind: 'request' },
  { name: '测试 Agent', icon: FileCheck2, kind: 'result' },
]

export default function WorkflowOverview() {
  return (
    <figure className="workflow-overview" aria-label="整体流程画布">
      <figcaption>
        <span>静态流程示意 · 多次中断示例</span>
        <span className="workflow-example-status">第 3 次中断后 · 暂停，等待核查</span>
      </figcaption>
      <div className="workflow-diagram">
        <div className="workflow-interruptions">
          <div className="workflow-interruption workflow-report" role="img"
            aria-label="开发 Agent → 总控 Agent，中断上报 ×3">
            <span>中断上报 ×3</span>
          </div>
          <div className="workflow-interruption workflow-recovery" role="img"
            aria-label="总控 Agent → 开发 Agent，下发恢复指令 ×2">
            <span>下发恢复指令 ×2</span>
          </div>
        </div>
        <ol className="workflow-roles">
          {roles.map(({ name, icon: Icon, kind }, index) => {
            const next = roles[index + 1]
            return <li key={name} className="workflow-role">
              <div className="stage workflow-node">
                <span className={`step-icon ${kind}`}><Icon size={19} aria-hidden="true" /></span>
                <strong>{name}</strong>
              </div>
              {next && <span className="workflow-forward" role="img" aria-label={`${name} → ${next.name}`} />}
            </li>
          })}
        </ol>
        <div className="workflow-return" role="img" aria-label="测试 Agent → 总控 Agent，测试结果回传">
          <span>测试结果回传</span>
        </div>
      </div>
    </figure>
  )
}
