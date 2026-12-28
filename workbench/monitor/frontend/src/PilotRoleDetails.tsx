import { Activity, Bot, ClipboardCheck, ListFilter, Terminal } from 'lucide-react'
import { clockTime, roleName } from './labels'
import { pilotRoundEvents } from './pilot-progress'
import type { PilotProgress } from './pilot-progress'
import './pilot-role-details.css'

type StageKey = PilotProgress['current']['key']

const controller = { name: roleName('pilot'), topic: '调度与复核', icon: Activity, kind: 'supervisor' }
const roleDetails = {
  plan: controller,
  review: controller,
  manager: { name: '项目经理 Agent', topic: '需求与任务拆分', icon: Bot, kind: 'agent' },
  codex: { name: 'Codex 直连', topic: '实施与交付', icon: Terminal, kind: 'tool' },
  developer: { name: '开发 Agent', topic: '代码实施与自检', icon: Terminal, kind: 'agent' },
  tester: { name: '测试 Agent', topic: '候选版本独立验证', icon: ClipboardCheck, kind: 'agent' },
} satisfies Record<StageKey, typeof controller>

type DetailRow = {
  title: string
  value: string
  timestamp?: string
}

function roleEvidence(progress: PilotProgress, stage: StageKey): DetailRow[] {
  const status = (key: StageKey, title: string): DetailRow => {
    const entry = progress.stages.find(stage => stage.key === key)
    return { title, value: entry?.label ?? '未记录', timestamp: entry?.event?.timestamp }
  }
  const roundEvents = pilotRoundEvents(progress)
  const codexHandoff = roundEvents.find(event => event.event === 'pilot.codex.started')
  const developerHandoff = roundEvents.find(event => event.event === 'pilot.developer.started')
  if (stage === 'manager') return [
    status('manager', '规划回执'),
    { title: '需求文档', value: '阶段日志未记录' },
    { title: '任务拆分', value: '阶段日志未记录' },
  ]
  if (stage === 'codex') return [
    { title: '原聊天接手', value: codexHandoff ? 'Codex 已接手' : '未记录', timestamp: codexHandoff?.timestamp },
    status('codex', '交付状态'),
    { title: '独立测试明细', value: '阶段日志未记录' },
    { title: '提交版本', value: '阶段日志未记录' },
  ]
  if (stage === 'developer') {
    const receipt = roundEvents.find(event => event.event === 'pilot.developer.ready')
    return [
      { title: '开发接手', value: developerHandoff ? '开发 Agent 已接手' : '未确认', timestamp: developerHandoff?.timestamp },
      { title: '开发自检', value: receipt ? '自检已回传' : '未记录', timestamp: receipt?.timestamp },
      status('developer', '当前进度'),
    ]
  }
  if (stage === 'tester') {
    const handoff = roundEvents.find(event => event.event === 'pilot.tester.started')
    return [
      { title: '原任务接手', value: handoff ? '测试 Agent 已接手' : '未确认', timestamp: handoff?.timestamp },
      status('tester', '独测结果'),
      { title: '逐项检查', value: '由原聊天宿主核对' },
    ]
  }
  const plan = progress.stages.find(item => item.key === 'plan')
  return [
    status('plan', '调度决策'),
    { title: '委派对象', value: plan?.event?.event === 'pilot.plan.dispatched' ? roleDetails.manager.name : '未记录' },
    status('review', '规划复核'),
    { title: '交接对象', value: developerHandoff ? roleDetails.developer.name : codexHandoff ? roleDetails.codex.name : '未记录',
      timestamp: developerHandoff?.timestamp ?? codexHandoff?.timestamp },
  ]
}

export function PilotRoleDetails({ progress, stage, seeLogs }: {
  progress: PilotProgress
  stage: StageKey
  seeLogs: () => void
}) {
  const { name, topic, icon: Icon, kind } = roleDetails[stage]
  const current = progress.stages.find(item => item.key === stage)
  return (
    <div className="pilot-role-details">
      <div className="row node-identity">
        <span className={`step-icon ${kind}`}><Icon size={19} aria-hidden="true" /></span>
        <div><h3>{name}</h3><small>{topic}</small></div>
        <span className={`pill ${current?.state ?? 'unknown'}`}>{current?.label ?? '未记录'}</span>
      </div>
      <dl>
        {roleEvidence(progress, stage).map(({ title, value, timestamp }) => (
          <div key={title}>
            <dt>{title}</dt>
            <dd>
              {value}
              {timestamp && <time dateTime={timestamp} title={timestamp}>{clockTime(timestamp)}</time>}
            </dd>
          </div>
        ))}
      </dl>
      <button type="button" className="outline row" onClick={seeLogs}>
        <ListFilter size={15} aria-hidden="true" />查看此节点日志
      </button>
    </div>
  )
}
