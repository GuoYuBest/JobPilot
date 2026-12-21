import { useEffect, useState } from 'react'
import { ArrowUpRight, ChartColumn, CheckCheck, ChevronDown, Clock3, FlaskConical, Info, Layers, MessageSquare, RefreshCw, Search, Target } from 'lucide-react'
import { MetricCards, Panel, stamp, time } from './EvaluationParts'
import { ratio } from './evaluation'
import { formatCount } from './labels'
import { loadEffects, type Metric, type Period } from './rag-effects'
import { useTaskRead } from './use-task-read'
import './rag-effects.css'

const percent = (rate: number | null) => rate === null ? '—' : ratio(rate, 1)
const average = (n: number) => n.toLocaleString('en-US', { maximumFractionDigits: 2 })

function QueryResults({ period }: { period: Period }) {
  const { total, desktop, workbench } = period
  const responses = [
    ['采纳 · 有用', desktop.helpful], ['采纳 · 无用', desktop.unhelpful],
    ['明确未用', desktop.feedback - desktop.adopted], ['未反馈', desktop.provided - desktop.feedback],
  ] as const
  return <>
    <MetricCards cards={[
      [<Search />, '开发查询', formatCount(total.queries), '已提供资料 ' + formatCount(total.provided) + ' 次'],
      [<Target />, '检索命中率', percent(total.hit_rate), formatCount(total.matched) + ' / ' + formatCount(total.queries) + ' 次查询'],
      [<CheckCheck />, '知识采纳率 · 桌面', percent(desktop.adoption_rate),
        formatCount(desktop.adopted) + ' / ' + formatCount(desktop.feedback) + ' 次明确反馈'],
      [<Clock3 />, 'RAG 平均额外耗时', time(total.latency_ms),
        formatCount(total.timed) + ' / ' + formatCount(total.queries) + ' 次有计时'],
    ]} />
    <div className="eval-pair">
      <Panel title="查询分布" icon={<ChartColumn />} action={<span>按查询来源</span>}>
        <div className="eval-scroll">
          <table aria-label="查询分布">
            <thead><tr><th>来源</th><th>查询次数</th><th>命中</th><th>命中率</th><th>提供资料</th><th>平均耗时</th><th>有计时</th></tr></thead>
            <tbody>{([['桌面 Codex', desktop], ['工作台', workbench]] as const).map(([label, row]) =>
              <tr key={label}>
                <td>{label}</td><td>{formatCount(row.queries)}</td><td>{formatCount(row.matched)}</td>
                <td>{percent(row.hit_rate)}</td><td>{formatCount(row.provided)}</td>
                <td>{time(row.latency_ms)}</td><td>{formatCount(row.timed)}</td>
              </tr>)}</tbody>
          </table>
        </div>
        <p className="eval-caption">{total.queries
          ? '一次查询命中多条资料只计一次。耗时仅统计实际计时的检索。'
          : '本期暂无开发查询记录。网页试搜不计入统计。'}</p>
      </Panel>
      <Panel title="桌面反馈" icon={<MessageSquare />} action={<span>反馈覆盖率 {ratio(desktop.feedback, desktop.provided)}</span>}>
        <div className="rag-feedback">
          <div className="rag-bar" aria-hidden="true">{responses.map(([title, size]) =>
            <span key={title} style={{ flex: size }} />)}</div>
          <div className="rag-legend">{responses.map(([title, size]) =>
            <span key={title}>{title} <b>{formatCount(size)}</b></span>)}</div>
        </div>
        <p className="eval-caption">{formatCount(desktop.provided)} 次提供资料中有 {formatCount(desktop.feedback)} 次明确反馈。未反馈不参与采纳率计算。</p>
      </Panel>
    </div>
  </>
}

const taskRows = [
  ['first_pass', '首次开发通过率', '独立测试与审查通过，未退回返修', percent],
  ['recurrence', '同类错误复发率', '完成返修并复验后，同一开发项再次出现相同问题描述', percent],
  ['repairs', '平均返修次数', '每个任务已完成的返修轮次', average],
  ['elapsed_ms', '平均开发耗时', '请求开始至结束，含恢复等待', time],
  ['tokens', '平均 Token 消耗', '主模型用量，仅统计各轮完整上报的任务', average],
] as const

function TaskResults({ period, unavailable }: { period: Period; unavailable: boolean }) {
  const groups = [['全部任务', period.all], ['首次提供资料', period.provided], ['首次未提供', period.not_provided]] as const
  return <Panel title="工作台开发结果" icon={<Layers />} action={<span>按首次开发调用分组 · 每项单列有效任务数</span>}>
    <div className="eval-scroll">
      <table aria-label="工作台开发结果">
        <thead><tr><th>指标</th>{groups.map(([label, group]) =>
          <th key={label}>{label} · {unavailable ? '—' : formatCount(group.tasks) + ' 个'}</th>)}<th>统计口径</th></tr></thead>
        <tbody>{taskRows.map(([key, label, note, format]) => <tr key={key}>
          <td>{label}</td>
          {groups.map(([name, group]) => {
            const { n, value }: Metric = group[key]
            return <td key={name}><strong>{value === null || unavailable ? '—' : format(value)}</strong>
              {!unavailable && <small>{formatCount(n)} 个</small>}</td>
          })}
          <td>{note}</td>
        </tr>)}</tbody>
      </table>
    </div>
    <p className="eval-caption">
      {!unavailable && !period.all.tasks && '本期没有可核实且已结束的关联开发任务。'}
      {formatCount(period.unlinked)} 次工作台查询未计入任务统计。— 表示缺少有效样本。
    </p>
  </Panel>
}

export default function RagEffects() {
  const { data, loading, failed, refresh } = useTaskRead(loadEffects, 0, 'rag-effects')
  const [days, setDays] = useState<number>()
  const period = data?.windows.find(row => row.days === days) ?? data?.windows[0]
  useEffect(() => {
    const original = document.title
    document.title = 'RAG 效果 · JobPilot'
    return () => { document.title = original }
  }, [])
  return <main className="evaluation rag-effects" aria-label="RAG 效果">
    <div className="summary">
      <div className="row"><h1>RAG 效果</h1><span className="counter">日常开发观察</span></div>
      <div className="row">
        {data && !loading && !failed && <>
          <time dateTime={data.generated_at}>更新于 {stamp(data.generated_at)}</time>
          <div className="eval-switch" role="group" aria-label="统计周期">
            {data.windows.map(row => <button key={row.days} aria-pressed={row === period}
              onClick={() => setDays(row.days)}>近 {row.days} 天</button>)}
          </div>
        </>}
        <button disabled={loading} className="outline" onClick={refresh}><RefreshCw size={15} />刷新统计</button>
      </div>
    </div>
    {loading ? <p role="status">正在汇总开发记录…</p> : failed || !data || !period
      ? <div role="alert" className="notice">RAG 效果统计读取失败，请检查本机服务后重试。</div> : <>
        <div className="eval-notes">
          <span><Info size={16} />自动汇总桌面 Codex 和工作台的日常开发查询，排除网页试搜与独立评测。</span>
          <a href="#knowledge">查看知识库<ArrowUpRight size={14} /></a>
        </div>
        {data.invalid > 0 && <div className="notice" role="status">跳过 {formatCount(data.invalid)} 条损坏记录，统计可能不完整。</div>}
        <QueryResults period={period} />
        {data.history_unavailable && <div className="notice" role="status">任务历史不可用，暂时无法统计工作台开发结果。查询记录仍可查看。</div>}
        <TaskResults period={period} unavailable={data.history_unavailable} />
        <div className="panel rag-comparison">
          <strong><FlaskConical size={17} />RAG 开关对照 · 暂无配对数据</strong>
          <span>未提供资料不代表关闭 RAG。A/B 对照需使用相同模型、代码版本、任务与验收标准。当前分组仅供观察，不能判断因果。</span>
        </div>
        <details className="panel eval-details">
          <summary><Info size={17} />统计口径与数据覆盖<span>近 {period.days} 天</span><ChevronDown size={16} /></summary>
          <p>查询按发生时间统计。检索耗时仅取成功返回且有计时的查询，包含索引同步，不含进程启动和回执写入。历史缺测不补零。</p>
          <p>桌面反馈覆盖率按明确反馈次数除以提供资料次数计算。采纳率按明确采纳次数除以明确反馈次数计算，反馈包括明确未用。工作台角色回执不推断采纳。</p>
          <p>任务统计还要求请求在观察期内开始，首个开发调用可关联且任务已结束。后续返修不改变分组。复发率仅考察至少完成一次返修且经过复验的任务，不跨任务统计。</p>
        </details>
      </>}
  </main>
}
