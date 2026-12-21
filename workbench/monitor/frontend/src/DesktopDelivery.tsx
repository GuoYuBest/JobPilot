import { CheckCircle2 } from 'lucide-react'
import { DailyTable, amount, missing } from './DailyTable'
import type { DesktopDelivery as DesktopRecord } from './daily-report'
import { stamp } from './EvaluationParts'

export function DesktopDelivery({ receipt }: { receipt: DesktopRecord }) {
  return <section id="daily-selection" className="panel swe-canvas swe-stages daily-section" aria-label="桌面交付记录">
    <div className="row">
      <h2><CheckCircle2 size={17} />桌面 Codex</h2>
      <span className="counter">桌面交付已登记</span>
      <span className="swe-caption">登记时间 {stamp(receipt.recorded_at)}</span>
    </div>
    <div className="swe-notes">{receipt.summary}</div>
    <DailyTable label="桌面交付登记" columns={['本地提交', 'Python 独立测试', '前端独立测试', '浏览器核验', '只读审查']}>
      <tr>
        <th scope="row"><code title={receipt.commit_id}>{receipt.commit_id.slice(0, 8)}</code></th>
        <td>{amount(receipt.python_tests)}</td>
        <td>{amount(receipt.frontend_tests)}</td>
        <td>{receipt.browser_verified ? '已登记通过' : missing}</td>
        <td>已登记通过</td>
      </tr>
    </DailyTable>
  </section>
}
