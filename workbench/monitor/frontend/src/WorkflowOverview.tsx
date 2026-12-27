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
      <figcaption>静态流程示意</figcaption>
      <div className="workflow-diagram">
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
