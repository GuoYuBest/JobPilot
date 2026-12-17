import { ArrowDown, ArrowLeftRight, ArrowUp, ChevronDown, CodeXml, ExternalLink, History, RefreshCw } from 'lucide-react'
import { useEffect, useState } from 'react'
import { ratio } from './evaluation'
import { duration } from './labels'
import { type Arm, compareCases, hasResults, type Picks, readPicks, resolvePicks, savePicks } from './swe-comparison'
import { SweCache } from './SweCache'
import { isJudged, type Outcome, pairedCases, readSwe, stageMeans, summarize, type SweCase, type SweReport } from './swe-report'
import { useTaskRead } from './use-task-read'
import './swe-panel.css'

const labels = { direct: 'Codex 直连', platform: 'JobPilot 工作台' }
const names = { direct: '左侧 · Codex 直连', platform: '右侧 · JobPilot 工作台' }
const sides = ['direct', 'platform'] as const
const states = { resolved: '已解决', unresolved: '未解决', error: '执行异常', blocked: '受阻' }
const number = (n: number | null | undefined) => n?.toLocaleString('zh-CN') ?? '—'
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
  const hint = (up ? '高于' : '低于') + '左侧 ' + format(base)
  return <span className={'swe-change ' + (up ? 'swe-up' : 'swe-down')} title={hint}>
    {text}<Arrow size={13} strokeWidth={2.6} aria-label={hint} />
  </span>
}

function Results({ item, outcome, reference }: {
  item: SweCase; outcome: Outcome | null; reference?: Outcome | null
}) {
  if (!outcome) return <div className="swe-wait">待测</div>
  const base = isJudged(outcome) && isJudged(reference) ? reference : null
  const tokens = (row: Outcome | null) => row?.input_tokens == null || row.output_tokens == null
    ? null : row.input_tokens + row.output_tokens
  return <div>
    <div className="row">
      <b className={'swe-result ' + outcome.status}>{states[outcome.status]}</b>
      <span>修复 <Metric value={outcome.fixed} base={base?.fixed} /> / {item.red}</span>
      <span>回归 <Metric value={outcome.retained} base={base?.retained} /> / {item.green}</span>
    </div>
    <p>{outcome.reason}</p>
    <div className="row swe-cost">
      <span>{duration(outcome.elapsed_ms)}<Delta time before={base?.elapsed_ms} after={outcome.elapsed_ms} /></span>
      <span>总 Token {number(tokens(outcome))}<Delta before={tokens(base)} after={tokens(outcome)} /></span>
    </div>
    <div className="row swe-cost">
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
  return <section className="swe-stages" aria-label="阶段对比">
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
            {sides.map(side => <th key={side} colSpan={metrics.length} scope="colgroup" className={side}>{names[side]}</th>)}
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

type ComparisonProps = {
  reports: SweReport[]
  picks: Picks
  setPicks: (value: Partial<Picks>) => void
  missing: boolean
}

function Picker({ side, selected, reports, onChange }: {
  side: Arm; selected: string; reports: SweReport[]; onChange: (id: string) => void
}) {
  const available = reports.filter(report => hasResults(report, side))
  return <div className="swe-picker">
    <h2>{names[side]}</h2>
    <select aria-label={side === 'direct' ? '左侧评测记录' : '右侧评测记录'}
      value={selected} title={selected} disabled={!available.length}
      onChange={event => onChange(event.target.value)}>
      {!available.length && <option value="">暂无记录</option>}
      {available.map(item => {
        const tested = item.cases.filter(row => row[side]).length
        const coverage = tested === item.cases.length ? '' : ' · 已测 ' + tested + '/' + item.cases.length
        return <option key={item.id} value={item.id}>{item.id}{coverage}</option>
      })}
    </select>
  </div>
}

function Delta({ before, after, time = false }: { before: Value; after: Value; time?: boolean }) {
  if (before == null || after == null) return null
  const diff = after - before
  if (!diff) return <span className="swe-delta">持平</span>
  const sign = diff > 0 ? '+' : '−'
  const amount = sign + (time ? duration(Math.abs(diff)) : number(Math.abs(diff)))
  const rate = before ? Math.abs(diff) / before * 100 : 0
  const change = before && rate >= 0.05 ? sign + rate.toFixed(1) + '%' : amount
  return <span className={'swe-delta ' + (diff > 0 ? 'swe-up' : 'swe-down')}
    title={'右侧相对左侧 ' + amount + (time ? '' : ' Token')}>{change}</span>
}

function Comparison({ reports, picks, setPicks, missing }: ComparisonProps) {
  const [expanded, setExpanded] = useState(false)
  const current = picks.left === picks.right ? picks.left : null
  function view(report: SweReport) {
    setPicks({
      ...(hasResults(report, 'direct') && { left: report.id }),
      ...(hasResults(report, 'platform') && { right: report.id }),
    })
    setExpanded(false)
  }
  const left = reports.find(item => item.id === picks.left)
  const right = reports.find(item => item.id === picks.right)
  const canSwap = !missing && left && right && left !== right
    && hasResults(right, 'direct') && hasResults(left, 'platform')
  const cases = compareCases(left, right)
  const paired = pairedCases(cases)
  const matching = cases.filter(item => !item.absent).length
  const sameSet = matching === cases.length
  const columns = {
    direct: { report: left, key: 'left' },
    platform: { report: right, key: 'right' },
  } as const
  const totals = {
    direct: summarize(left?.cases.map(row => row.direct) ?? []),
    platform: summarize(right?.cases.map(row => row.platform) ?? []),
  }
  const baseline = summarize(paired.map(item => item.direct))
  const target = summarize(paired.map(item => item.platform))
  const mean = (value: Value) => value == null || !paired.length ? undefined : value / paired.length
  const leftTime = mean(baseline.elapsed), rightTime = mean(target.elapsed)
  const leftTokens = mean(baseline.tokens), rightTokens = mean(target.tokens)
  return <section className="panel swe-canvas" aria-label="评测对比">
    <div className="swe-controls">
      <div className="swe-toolbar">
        <Picker side="direct" selected={picks.left} reports={reports} onChange={left => setPicks({ left })} />
        <button className="outline swe-swap" disabled={!canSwap}
          title={canSwap ? '仅交换轮次，左侧仍为 Codex，右侧仍为工作台' : '需选择两个均有直连和工作台结果的不同轮次'}
          onClick={() => setPicks({ left: picks.right, right: picks.left })}>
          <ArrowLeftRight size={15} />交换左右
        </button>
        <Picker side="platform" selected={picks.right} reports={reports} onChange={right => setPicks({ right })} />
        <button className="outline swe-toggle" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
          <History size={15} />历史记录 <span>{reports.length}</span><ChevronDown size={14} />
        </button>
      </div>
      {expanded && <ReportHistory reports={reports} current={current} onView={view} />}
    </div>
    <div className="swe-summary">
      {sides.map(side => {
        const { report } = columns[side]
        if (!report) return <section key={side} className={'swe-side ' + side} aria-label={names[side]}>
          <div className="swe-blank">暂无{labels[side]}评测记录</div>
        </section>
        const { total, resolved, judged, blocked, errors, pending, elapsed, tokens } = totals[side]
        const other = side === 'platform' && sameSet ? totals.direct : undefined
        const allJudged = paired.length === total && sameSet
        const allReturned = other && !pending && !other.pending
        return <section key={side} className={'swe-side ' + side} aria-label={names[side]}>
          <div className="row swe-info">
            <span>{report.model}</span><time dateTime={report.created}>{dateLabel(report)}</time>
          </div>
          <div className="row swe-score">
            <strong><Metric value={resolved} base={allJudged ? other?.resolved : null} /> / {total}</strong>
            <span>已解决 / 全部任务</span>
            <span>已判 {judged} / {total}　已判解决率 <b><Metric percent value={judged ? resolved / judged : null}
              base={allJudged && other?.judged ? other.resolved / other.judged : null} /></b></span>
          </div>
          <div className="swe-bar" aria-hidden="true">
            <i style={{flex: resolved}} /><i style={{flex: judged - resolved}} />
            <i style={{flex: blocked + errors}} /><i style={{flex: pending}} />
          </div>
          <div className="row swe-breakdown">
            <span>未解决 <Metric value={judged - resolved} base={allJudged && other ? other.judged - other.resolved : null} /></span>
            <span>受阻 <Metric value={blocked} base={other?.blocked} /></span>
            <span>执行异常 <Metric value={errors} base={other?.errors} /></span>
            <span>待测 <Metric value={pending} base={other?.pending} /></span>
          </div>
          <div className="row swe-totals">
            <span>累计耗时 <b>{duration(elapsed)}</b>
              <Delta before={allReturned ? other.elapsed : null} after={elapsed} time /></span>
            <span>累计 Token <b>{number(tokens)}</b>
              <Delta before={allReturned ? other.tokens : null} after={tokens} /></span>
          </div>
        </section>
      })}
    </div>
    <div className="row swe-paired" role="status">
      {current && current !== reports[0].id && <button className="swe-latest" onClick={() => view(reports[0])}>返回最新</button>}
      <b>双方均已判分 {paired.length} / {matching} 题</b>
      {paired.length > 0 && <>
        <span>解决数　{baseline.resolved} → {target.resolved}</span>
        <span>平均耗时　{duration(leftTime)} → {duration(rightTime)}
          <Delta before={leftTime} after={rightTime} time /></span>
        <span>平均 Token　{number(leftTokens)} → {number(rightTokens)}
          <Delta before={leftTokens} after={rightTokens} /></span>
      </>}
      {!sameSet && <span>仅对比同题同版本记录，其他题目分列显示。</span>}
    </div>
    <Stages paired={paired} />
    <SweCache paired={paired} />
    <section className="swe-grid" aria-label="逐题验收">
      <div className="swe-columns swe-heading">
        <h2><CodeXml size={16} />开发任务 · {cases.length} 题</h2>
        {sides.map(side => <div key={side} className={side}>
          <b>{names[side]}</b><small>{columns[side].report?.id ?? '暂无记录'}</small>
        </div>)}
      </div>
      {cases.map(item => <article key={item.id + ':' + (item.absent ?? 'both')} className="swe-columns">
        <div>
          <div className="row"><span className="counter">{item.id}</span><b>{item.title}</b></div>
          <details>
            <summary>查看需求与版本 <ChevronDown size={14} /></summary>
            <p>{item.requirement}</p>
            <p>起点 <code>{item.base}</code><br />参考 <code>{item.reference}</code></p>
          </details>
        </div>
        {sides.map(side => item.absent === columns[side].key
          ? <div className="swe-wait" key={side}>此轮无同版本题目</div>
          : <Results key={side} item={item} outcome={item[side]}
            reference={side === 'platform' ? item.direct : null} />)}
      </article>)}
    </section>
    <div className="swe-notes">
      修复用例需从失败转为通过，回归用例需保持通过。两组全部通过才算解决。
      已判解决率仅统计已解决和未解决的任务。受阻、异常及待测单列，覆盖不全时请逐题核对。
      累计耗时与 Token 统计各侧已返回的记录，缺少数据用「—」表示。
    </div>
  </section>
}

function ReportHistory({ reports, current, onView }: {
  reports: SweReport[]; current: string | null
  onView: (report: SweReport) => void
}) {
  return <section className="swe-history" aria-label="历史记录">
    <div className="swe-scroll">
      <table>
        <thead><tr>
          <th>评测轮次</th><th>模型</th>
          {sides.map(side => <th key={side}>{labels[side]} · 解决数 / 总题数</th>)}
          <th>操作</th>
        </tr></thead>
        <tbody>{reports.map((report, index) => {
          const selected = current === report.id
          const direct = hasResults(report, 'direct'), platform = hasResults(report, 'platform')
          return <tr key={report.id} aria-current={selected}>
            <td><b>{report.id}</b>{index === 0 && <span className="counter">最新</span>}
              <time dateTime={report.created}>{dateLabel(report)}</time>
            </td>
            <td>{report.model}</td>
            {sides.map(side => {
              if (!hasResults(report, side)) return <td key={side}>暂无记录</td>
              const totals = summarize(report.cases.map(item => item[side]))
              return <td key={side}><b>{totals.resolved} / {totals.total}</b>
                <div>{duration(totals.elapsed)} · {number(totals.tokens)} Token</div>
              </td>
            })}
            <td><div className="row">
              {selected ? <span>正在查看</span> : (direct || platform) && <button onClick={() => onView(report)}>
                {direct && platform ? '查看报告' : direct ? '设为左侧' : '设为右侧'}
              </button>}
            </div></td>
          </tr>
        })}</tbody>
      </table>
    </div>
  </section>
}

export default function SwePanel() {
  const { data, failed, loading, refresh } = useTaskRead(readSwe, 0, '')
  const [selection, setSelection] = useState(readPicks)
  const [storageFailed, setStorageFailed] = useState(false)
  const reports = data?.reports ?? []
  const picks = resolvePicks(reports, selection)
  const missing = !!(picks && selection && (
    (selection.left && selection.left !== picks.left) || (selection.right && selection.right !== picks.right)
  ))
  function select(next: Partial<Picks>) {
    if (!picks) return
    const value = {
      left: next.left ?? (selection?.left || picks.left),
      right: next.right ?? (selection?.right || picks.right),
    }
    setSelection(value)
    setStorageFailed(!savePicks(value))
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
        <button className="outline" disabled={loading} onClick={refresh}><RefreshCw size={14} />刷新报告</button>
      </div>
    </div>
    <div className="row swe-meta">
      <span>JobPilot 中文开发任务 · 非官方 SWE-bench 成绩</span>
      {picks && <div className="row swe-key">
        <span>右侧相对左侧</span>
        <span className="swe-up"><ArrowUp size={14} />较大</span>
        <span className="swe-down"><ArrowDown size={14} />较小</span>
      </div>}
    </div>
    {data?.latestOnly && <div className="notice" role="alert">历史记录读取失败，当前仅显示最新报告。</div>}
    {!!data?.skipped && <div className="notice" role="status">另有 {data.skipped} 份记录未载入。</div>}
    {missing && <div className="notice" role="status">已选记录暂不可用，缺失的一侧暂时显示可用轮次。</div>}
    {storageFailed && <div className="notice" role="alert">浏览器无法保存选择，刷新网页后可能无法恢复。</div>}
    {failed && <div className="notice" role="alert">报告读取失败，请检查本机评测文件。{picks && '下方保留上次读取的报告。'}</div>}
    {picks ? <Comparison reports={reports} picks={picks} setPicks={select} missing={missing} /> : !failed && <section className="panel swe-blank" role="status">
      {loading ? '正在读取代码评测报告…' : data?.skipped ? '没有可读取的报告，请检查本机评测文件。' : '暂无代码评测报告。此页面只读取本机结果，刷新不会启动评测。'}
    </section>}
  </main>
}
