import { CheckCircle2 } from 'lucide-react'
import { DailyTable, amount, duration, missing } from './DailyTable'
import { desktopTaskStatuses, type DesktopDelivery as DesktopRecord, type DesktopTask } from './daily-report'
import { stamp } from './EvaluationParts'

export function DesktopDelivery({ record }: { record: DesktopRecord | DesktopTask }) {
  const task = 'task_id' in record ? record : null
  const receipt = 'task_id' in record ? record.delivery : record
  return <section id="daily-selection" className="panel swe-canvas swe-stages daily-section" aria-label="桌面开发任务">
    <div className="row">
      <h2>{receipt && <CheckCircle2 size={17} />}桌面 Codex</h2>
      <span className="counter">{task ? desktopTaskStatuses[task.status] : desktopTaskStatuses.completed}</span>
      {receipt && <span className="swe-caption">登记时间 {stamp(receipt.recorded_at)}</span>}
    </div>
    <div className="swe-notes">{record.summary}</div>
    <DailyTable label="桌面任务统计" columns={['任务编号', '开始时间', '结束时间', '总耗时', '总 Token']}>
      <tr>
        <td>{task ? <code>{task.task_id}</code> : missing}</td>
        <td>{task ? stamp(task.started_at) : missing}</td>
        <td>{task?.finished_at ? stamp(task.finished_at) : missing}</td>
        <td>{duration(task?.elapsed_ms)}</td>
        <td>{missing}</td>
      </tr>
    </DailyTable>
    {receipt && <DailyTable label="桌面交付登记" columns={['本地提交', 'Python 独立测试', '前端独立测试', '浏览器核验', '只读审查']}>
      <tr>
        <th scope="row"><code title={receipt.commit_id}>{receipt.commit_id.slice(0, 8)}</code></th>
        <td>{amount(receipt.python_tests)}</td>
        <td>{amount(receipt.frontend_tests)}</td>
        <td>{receipt.browser_verified ? '已登记通过' : missing}</td>
        <td>已登记通过</td>
      </tr>
    </DailyTable>}
  </section>
}
