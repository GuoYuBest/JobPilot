import { ArrowDown, ArrowUp, ChevronDown, CodeXml, ExternalLink, History, RefreshCw } from 'lucide-react'
import { useEffect, useState } from 'react'
import { ratio } from './evaluation'
import { duration } from './labels'
import { SweCache } from './SweCache'
import { isJudged, type Outcome, pairedCases, readSwe, stageMeans, summarize, type SweCase, type SweReport } from './swe-report'
import { useTaskRead } from './use-task-read'
import './swe-panel.css'

const labels = { direct: 'Codex 直连', platform: 'JobPilot 工作台' }
const sides = ['direct', 'platform'] as const
const states = { resolved: '已解决', unresolved: '未解决', error: '执行异常', blocked: '受阻' }
const number = (n: number | null) => n?.toLocaleString('zh-CN') ?? '—'
const dateLabel = (report: SweReport) => new Date(report.created).toLocaleString('zh-CN', { hour12: false })
type Value = number | null | undefined

function Metric({ value, base, time = false, percent = false }: {
  value: Value; base: Value; time?: boolean; percent?: boolean
}) {
  const format = (n: number) => time ? duration(n) : percent ? ratio(n, 1) : number(n)
  if (value == null) return <>—</>
  const text = format(value)
  if (base == null || value === base) return <>{text}</>
  const up = value > base
  const Arrow = up ? ArrowUp : ArrowDown
  const hint = (up ? '高于' : '低于') + 'Codex ' + format(base)
  return <span className={'swe-change ' + (up ? 'swe-up' : 'swe-down')} title={hint}>
    {text}<Arrow size={13} strokeWidth={2.6} aria-label={hint} />
  </span>
}

function Results({ item, outcome, reference }: {
  item: SweCase; outcome: Outcome | null; reference?: Outcome | null
}) {
  if (!outcome) return <div className="swe-wait">待测</div>
  const base = isJudged(outcome) && isJudged(reference) ? reference : null
  return <div>
    <div className="row">
      <b className={'swe-result ' + outcome.status}>{states[outcome.status]}</b>
      <span>修复 <Metric value={outcome.fixed} base={base?.fixed} /> / {item.red}</span>
      <span>回归 <Metric value={outcome.retained} base={base?.retained} /> / {item.green}</span>
    </div>
    <p>{outcome.reason}</p>
    <div className="row swe-cost">
      <span><Metric time value={outcome.elapsed_ms} base={base?.elapsed_ms} /></span>
      <span>Token 输入 <Metric value={outcome.input_tokens} base={base?.input_tokens} />
        {' · '}输出 <Metric value={outcome.output_tokens} base={base?.output_tokens} /></span>
      {outcome.request_id && <a title={outcome.request_id} href={'#request=' + outcome.request_id}>
        查看请求 <ExternalLink size={12} />
      </a>}
    </div>
  </div>
}

const metrics = ['响应次数', '耗时', '输入', '其中缓存', '输出', '总 Token']
const fields = ['responses', 'elapsed', 'input', 'cached', 'output', 'total'] as const
type MeanRow = ReturnType<typeof stageMeans>['overall']

function StageRow({ row }: { row: MeanRow }) {
  return <tr>
    <th scope="row">{row.label}</th>
    {sides.map(side => {
      const average = row[side]
      if (!average) return <td className="swe-empty" key={side} colSpan={metrics.length}>无此类响应</td>
      const base = side === 'platform' ? row.direct : undefined
      return fields.map(field => <td key={side + field}>
        <Metric value={average[field]} base={base?.[field]} time={field === 'elapsed'} />
      </td>)
    })}
  </tr>
}

type Pairs = ReturnType<typeof pairedCases>
function Stages({ paired }: { paired: Pairs }) {
  const { count, rows, overall } = stageMeans(paired)
  if (!count) return <div className="swe-notes">暂无双方均已判分且阶段用量完整的同题记录。</div>
  return <section className="panel swe-stages" aria-label="阶段对比">
    <div className="row">
      <h2>阶段对比 · 每题平均</h2>
      <span className="counter">双方记录完整 {count} / {paired.length} 道已判题</span>
    </div>
    <div className="swe-scroll">
      <table aria-label="按响应发起的工具类型比较每题平均耗时与用量">
        <colgroup span={1} />
        {sides.map(side => <colgroup key={side} span={metrics.length} />)}
        <thead>
          <tr>
            <th rowSpan={2} scope="col">阶段</th>
            {sides.map(side => <th key={side} colSpan={metrics.length} scope="colgroup" className={side}>{labels[side]}</th>)}
          </tr>
          <tr>{sides.map(side => metrics.map(title => <th key={side + title} scope="col">{title}</th>))}</tr>
        </thead>
        <tbody>{rows.map(row => <StageRow key={row.label} row={row} />)}</tbody>
        <tfoot><StageRow row={overall} /></tfoot>
      </table>
    </div>
    <div className="swe-notes">
      按每次模型响应发起的工具类型归类，多类工具计入「混合」。耗时按用量更新间隔统计，可能包含上次工具的执行时间。全程含未分配耗时。
      「其中缓存」是输入中命中缓存的 Token 数。总 Token 为输入与输出之和。
    </div>
  </section>
}

function Comparison({ report }: { report: SweReport }) {
  const paired = pairedCases(report.cases)
  const direct = summarize(report.cases.map(item => item.direct))
  const pairedDirect = summarize(paired.map(item => item.direct))
  return <>
    <div className="row swe-meta">
      <b>双方均已判分 {paired.length} / {report.cases.length} 题</b>
      {paired.length > 0 && sides.map(side => {
        const totals = side === 'direct' ? pairedDirect : summarize(paired.map(item => item.platform))
        const other = side === 'platform' ? pairedDirect : undefined
        return <span key={side}>{labels[side]}解决 <Metric value={totals.resolved} base={other?.resolved} /> 题 · 平均每题{' '}
          <Metric time value={(totals.elapsed ?? 0) / paired.length}
            base={other?.elapsed != null ? other.elapsed / paired.length : null} />
        </span>
      })}
    </div>
    <div className="swe-summary">
      {sides.map(side => {
        const totals = side === 'direct' ? direct : summarize(report.cases.map(item => item.platform))
        const other = side === 'platform' ? direct : undefined
        const { total, resolved, judged, blocked, errors, pending, elapsed, tokens } = totals
        const allReturned = other && !pending && !other.pending
        return <section key={side} className={'panel swe-side ' + side}>
          <div className="row">
            <h2>{labels[side]}</h2>
            <span>已判 <Metric value={judged} base={other?.judged} /> / {total}</span>
          </div>
          <div className="row swe-score">
            <strong><Metric value={resolved} base={other?.resolved} /> / {total}</strong>
            <span>已解决 / 全部任务</span>
            <span>已判解决率 <b><Metric percent value={judged ? resolved / judged : null}
              base={other?.judged ? other.resolved / other.judged : null} /></b></span>
          </div>
          <div className="swe-bar" aria-hidden="true">
            <i style={{flex: resolved}} /><i style={{flex: judged - resolved}} />
            <i style={{flex: blocked + errors}} /><i style={{flex: pending}} />
          </div>
          <div className="row swe-breakdown">
            <span>未解决 <Metric value={judged - resolved} base={other && other.judged - other.resolved} /></span>
            <span>受阻 <Metric value={blocked} base={other?.blocked} /></span>
            <span>执行异常 <Metric value={errors} base={other?.errors} /></span>
            <span>待测 <Metric value={pending} base={other?.pending} /></span>
          </div>
          <div className="row swe-totals">
            <span>累计耗时 <b><Metric time value={elapsed} base={allReturned ? other.elapsed : null} /></b></span>
            <span>累计 Token <b><Metric value={tokens} base={allReturned ? other.tokens : null} /></b></span>
          </div>
        </section>
      })}
    </div>
    <Stages paired={paired} />
    <SweCache paired={paired} />
    <section className="panel swe-grid" aria-label="逐题验收">
      <div className="swe-columns swe-heading">
        <h2><CodeXml size={16} />开发任务 · {report.cases.length} 题</h2>
        <b>{labels.direct}</b><b>{labels.platform}</b>
      </div>
      {report.cases.map(item => <article key={item.id} className="swe-columns">
        <div>
          <div className="row"><span className="counter">{item.id}</span><b>{item.title}</b></div>
          <details>
            <summary>查看需求与版本 <ChevronDown size={14} /></summary>
            <p>{item.requirement}</p>
            <p>起点 <code>{item.base}</code><br />参考 <code>{item.reference}</code></p>
          </details>
        </div>
        {sides.map(side => <Results key={side} item={item} outcome={item[side]}
          reference={side === 'platform' ? item.direct : null} />)}
      </article>)}
    </section>
    <div className="swe-notes">
      修复用例需从失败转为通过，回归用例需保持通过。两组全部通过才算解决。
      已判解决率仅统计已解决和未解决的任务。受阻、异常及待测单列，覆盖不全时请逐题核对。
      耗时与 Token 统计已返回的记录，缺少数据用「—」表示。
    </div>
  </>
}

function ReportHistory({ reports, current, onView }: {
  reports: SweReport[]; current: SweReport
  onView: (id: string) => void
}) {
  return <section className="panel swe-history" aria-label="历史记录">
    <div className="swe-scroll">
      <table>
        <thead><tr>
          <th>评测轮次</th><th>模型</th>
          {sides.map(side => <th key={side}>{labels[side]} · 解决数 / 总题数</th>)}
          <th>操作</th>
        </tr></thead>
        <tbody>{reports.map((report, index) => {
          const selected = current.id === report.id
          return <tr key={report.id} aria-current={selected}>
            <td><b>{report.id}</b>{index === 0 && <span className="counter">最新</span>}
              <time dateTime={report.created}>{dateLabel(report)}</time>
            </td>
            <td>{report.model}</td>
            {sides.map(side => {
              const totals = summarize(report.cases.map(item => item[side]))
              return <td key={side}><b>{totals.resolved} / {totals.total}</b>
                <div>{duration(totals.elapsed)} · {number(totals.tokens)} Token</div>
              </td>
            })}
            <td><div className="row">
              {selected ? <span>正在查看</span> : <button onClick={() => onView(report.id)}>查看报告</button>}
            </div></td>
          </tr>
        })}</tbody>
      </table>
    </div>
  </section>
}

export default function SwePanel() {
  const { data, failed, loading, refresh } = useTaskRead(readSwe, 0, '')
  const [expanded, setExpanded] = useState(false)
  const [selection, setSelection] = useState('')
  const reports = data?.reports ?? []
  const report = reports.find(item => item.id === selection) ?? reports[0]
  function view(id: string) {
    setSelection(id === reports[0].id ? '' : id)
    setExpanded(false)
  }
  useEffect(() => {
    const previous = document.title
    document.title = '代码评测 · JobPilot'
    return () => { document.title = previous }
  }, [])
  return <main className="swe" aria-label="代码评测">
    <div className="summary">
      <div className="row"><h1>代码评测</h1><span className="counter">自建 SWE</span></div>
      <div className="row">
        {report && <time dateTime={report.created}>{dateLabel(report)}</time>}
        {report && report !== reports[0] && <button className="outline" onClick={() => view(reports[0].id)}>返回最新</button>}
        <button className="outline swe-toggle" disabled={!report} aria-expanded={expanded && !!report}
          onClick={() => setExpanded(!expanded)}>
          <History size={15} />历史记录 <span>{reports.length}</span><ChevronDown size={14} />
        </button>
        <button className="outline" disabled={loading} onClick={refresh}><RefreshCw size={14} />刷新报告</button>
      </div>
    </div>
    <div className="row swe-meta">
      {report && <><b>{report.id}</b><span>{report.model}</span></>}
      <span>JobPilot 中文开发任务 · 非官方 SWE-bench 成绩</span>
      {report && <div className="row swe-key">
        <span>工作台与本轮 Codex 对比</span>
        <span className="swe-up"><ArrowUp size={14} />较大</span>
        <span className="swe-down"><ArrowDown size={14} />较小</span>
      </div>}
    </div>
    {data?.latestOnly && <div className="notice" role="alert">历史记录读取失败，当前仅显示最新报告。</div>}
    {!!data?.skipped && <div className="notice" role="status">另有 {data.skipped} 份记录未载入。</div>}
    {expanded && report && <ReportHistory reports={reports} current={report} onView={view} />}
    {failed && <div className="notice" role="alert">报告读取失败，请检查本机评测文件。{report && '下方保留上次读取的报告。'}</div>}
    {report ? <Comparison key={report.id} report={report} /> : !failed && <section className="panel swe-blank" role="status">
      {loading ? '正在读取代码评测报告…' : data?.skipped ? '没有可读取的报告，请检查本机评测文件。' : '暂无代码评测报告。此页面只读取本机结果，刷新不会启动评测。'}
    </section>}
  </main>
}
