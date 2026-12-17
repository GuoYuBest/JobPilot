import { ChevronDown, CodeXml, ExternalLink, RefreshCw } from 'lucide-react'
import { useEffect } from 'react'
import { ratio } from './evaluation'
import { duration } from './labels'
import { type Outcome, pairedCases, readSwe, stageMeans, summarize, type SweCase, type SweReport } from './swe-report'
import { useTaskRead } from './use-task-read'
import './swe-panel.css'

const labels = { direct: 'Codex 直连', platform: 'JobPilot 工作台' }
const sides = ['direct', 'platform'] as const
const states = { resolved: '已解决', unresolved: '未解决', error: '执行异常', blocked: '受阻' }
const number = (n: number | null) => n?.toLocaleString('zh-CN') ?? '—'

function Results({ item, outcome }: { item: SweCase; outcome: Outcome | null }) {
  if (!outcome) return <div className="swe-wait">待测</div>
  return <div>
    <div className="row">
      <b className={'swe-result ' + outcome.status}>{states[outcome.status]}</b>
      <span>修复 {number(outcome.fixed)} / {item.red}</span>
      <span>回归 {number(outcome.retained)} / {item.green}</span>
    </div>
    <p>{outcome.reason}</p>
    <div className="row swe-cost">
      <span>{duration(outcome.elapsed_ms)}</span>
      <span>Token 输入 {number(outcome.input_tokens)} · 输出 {number(outcome.output_tokens)}</span>
      {outcome.request_id && <a title={outcome.request_id} href={'#request=' + outcome.request_id}>
        查看请求 <ExternalLink size={12} />
      </a>}
    </div>
  </div>
}

const metrics = ['响应次数', '耗时', '输入', '其中缓存', '输出', '总 Token']

function StageRow({ row }: { row: ReturnType<typeof stageMeans>['overall'] }) {
  return <tr>
    <th scope="row">{row.label}</th>
    {sides.map(side => {
      const average = row[side]
      if (!average) return <td className="swe-empty" key={side} colSpan={metrics.length}>无此类响应</td>
      const { responses, elapsed, input, cached, output, total } = average
      return [number(responses), duration(elapsed), number(input), number(cached), number(output), number(total)]
        .map((value, index) => <td key={side + index}>{value}</td>)
    })}
  </tr>
}

function Stages({ paired }: { paired: ReturnType<typeof pairedCases> }) {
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
      输入已含缓存，总 Token 为输入与输出之和。
    </div>
  </section>
}

function Comparison({ report }: { report: SweReport }) {
  const paired = pairedCases(report.cases)
  return <>
    <div className="row swe-meta">
      <b>双方均已判分 {paired.length} / {report.cases.length} 题</b>
      {paired.length > 0 && sides.map(side => {
        const totals = summarize(paired.map(item => item[side]))
        return <span key={side}>{labels[side]}解决 {totals.resolved} 题 · 平均每题 {duration((totals.elapsed ?? 0) / paired.length)}</span>
      })}
    </div>
    <div className="swe-summary">
      {sides.map(side => {
        const totals = summarize(report.cases.map(item => item[side]))
        const { total, resolved, judged, blocked, errors, pending, elapsed, tokens } = totals
        return <section key={side} className={'panel swe-side ' + side}>
          <div className="row">
            <h2>{labels[side]}</h2>
            <span>已判 {judged} / {total}</span>
          </div>
          <div className="row swe-score">
            <strong>{resolved} / {total}</strong>
            <span>已解决 / 全部任务</span>
            <span>已判解决率 <b>{ratio(resolved, judged)}</b></span>
          </div>
          <div className="swe-bar" aria-hidden="true">
            <i style={{flex: resolved}} /><i style={{flex: judged - resolved}} />
            <i style={{flex: blocked + errors}} /><i style={{flex: pending}} />
          </div>
          <div className="row swe-breakdown">
            <span>未解决 {judged - resolved}</span>
            <span>受阻 {blocked}</span>
            <span>执行异常 {errors}</span>
            <span>待测 {pending}</span>
          </div>
          <div className="row swe-totals">
            <span>累计耗时 <b>{duration(elapsed)}</b></span>
            <span>累计 Token <b>{number(tokens)}</b></span>
          </div>
        </section>
      })}
    </div>
    <Stages paired={paired} />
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
        {sides.map(side => <Results key={side} item={item} outcome={item[side]} />)}
      </article>)}
    </section>
    <div className="swe-notes">
      修复用例需从失败转为通过，回归用例需保持通过。两组全部通过才算解决。
      已判解决率仅统计已解决和未解决的任务。受阻、异常及待测单列，覆盖不全时请逐题核对。
      耗时与 Token 统计已返回的记录，缺少数据用「—」表示。
    </div>
  </>
}

export default function SwePanel() {
  const { data, failed, loading, refresh } = useTaskRead(readSwe, 0, '')
  const report = data?.report
  useEffect(() => {
    const previous = document.title
    document.title = '代码评测 · JobPilot'
    return () => { document.title = previous }
  }, [])
  return <main className="swe" aria-label="代码评测">
    <div className="summary">
      <div className="row"><h1>代码评测</h1><span className="counter">自建 SWE</span></div>
      <div className="row">
        {report && <time dateTime={report.created}>{new Date(report.created).toLocaleString('zh-CN', {hour12: false})}</time>}
        <button className="outline" disabled={loading} onClick={refresh}><RefreshCw size={14} />刷新报告</button>
      </div>
    </div>
    <div className="row swe-meta">
      {report && <><b>{report.id}</b><span>{report.model}</span></>}
      <span>JobPilot 中文开发任务 · 非官方 SWE-bench 成绩</span>
    </div>
    {failed && <div className="notice" role="alert">报告读取失败，请检查本机评测文件。{report && '下方保留上次读取的报告。'}</div>}
    {report ? <Comparison report={report} /> : !failed && <section className="panel swe-blank" role="status">
      {loading ? '正在读取代码评测报告…' : '暂无代码评测报告。此页面只读取本机结果，刷新不会启动评测。'}
    </section>}
  </main>
}
