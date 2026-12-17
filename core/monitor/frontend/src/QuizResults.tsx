import { useEffect, useRef, useState } from 'react'
import {
  BookOpen, ChartNoAxesColumn, CheckCircle2, ChevronDown, CircleX, Clock3,
  Gauge, Info, ListChecks, Play, RefreshCw, TrendingUp,
} from 'lucide-react'
import { ratio } from './evaluation'
import { duration } from './labels'
import {
  readLibrary, readRuns, selectBank, selectedBank, startRun,
  type Dataset, type QuizRuns, type Result, type Run,
} from './quiz-api'
import { quizStats, quizTrend, sameRubric } from './quiz-results'
import { useTaskRead } from './use-task-read'
import './quiz-results.css'

const stamp = (iso: string) => new Date(iso).toLocaleString('zh-CN', { hour12: false })
const pollDelay = (data: QuizRuns) => data.active ? 1500 : 0
type Stats = ReturnType<typeof quizStats>

function Metrics({ stats, elapsed }: { stats: Stats; elapsed: number }) {
  return <div className="metrics" aria-label="答题统计">
    <div>
      <span className="quiz-ring" aria-hidden="true"
        style={{ background: 'conic-gradient(var(--green) ' + ratio(stats.passed, stats.total) + ', var(--line) 0)' }} />
      <div>规则通过率<strong>{ratio(stats.passed, stats.total)}</strong></div>
    </div>
    <div>
      <span className="metric-icon"><CheckCircle2 /></span>
      <div>通过 / 未通过<strong>{stats.passed} <small>/</small> <span className={stats.failed ? 'danger-text' : ''}>{stats.failed}</span> <small>题</small></strong></div>
    </div>
    <div>
      <span className="metric-icon"><Gauge /></span>
      <div>平均得分<strong>{stats.average?.toFixed(1) ?? '—'} <small>/ 100</small></strong></div>
    </div>
    <div>
      <span className="metric-icon"><Clock3 /></span>
      <div>总耗时<strong>{duration(elapsed)}</strong></div>
    </div>
  </div>
}

function HistoryChart({ run, runs, stats, choose }: {
  run: Run; runs: Run[]; stats: Stats; choose: (id: string) => void
}) {
  const trend = quizTrend(runs, run)
  if (trend.length < 2) {
    const bands = [
      { label: '通过', count: stats.passed, color: 'var(--green)' },
      { label: '部分命中', count: stats.partial, color: 'var(--amber)' },
      { label: '零分', count: stats.zero, color: 'var(--red)' },
    ]
    return <section className="panel" aria-label="得分分布">
      <div className="panel-bar"><h2><ChartNoAxesColumn />得分分布</h2><span>共 {stats.total} 题</span></div>
      <div className="quiz-distribution">
        <div aria-hidden="true">{bands.map(band =>
          <span key={band.label} style={{ flex: band.count, background: band.color }} />)}</div>
        <div>{bands.map(band =>
          <span key={band.label}><i style={{ color: band.color }} />{band.label} <b>{band.count} 题</b></span>)}</div>
        <span>暂无可比记录。同一模型按相同题目和标准再次作答后显示通过率趋势。</span>
      </div>
    </section>
  }
  return <section className="panel" aria-label="通过率趋势">
    <div className="panel-bar">
      <h2><TrendingUp />通过率趋势</h2><span>同模型、同题、同标准 · 从早到晚</span>
    </div>
    <div className="quiz-trend">
      {trend.map((item, index) => <button key={item.id} aria-pressed={item.id === run.id}
        title={stamp(item.started) + ' · 通过 ' + item.passed + ' / ' + item.total}
        onClick={() => choose(item.id)}>
        <b>{ratio(item.passed, item.total)}</b>
        <span><span style={{ height: ratio(item.passed, item.total) }} /></span>
        <time dateTime={item.started}>{index === trend.length - 1 ? '最近' : '#' + (index + 1)}</time>
      </button>)}
    </div>
  </section>
}

function Answer({ row, number, bank }: { row: Result; number: number; bank?: Dataset }) {
  return <details className="quiz-answer">
    <summary>
      <span>#{number}</span>
      <strong title={row.question}>{row.question}</strong>
      <span title={row.category}>{row.category}</span>
      <span className={row.passed ? 'quiz-pass' : 'quiz-fail'}>
        {row.passed ? <CheckCircle2 size={15} /> : <CircleX size={15} />}{row.passed ? '通过' : '未通过'}
      </span>
      <span>{Number((row.score * 100).toFixed(1))} 分</span>
      <span>{duration(row.elapsed_ms)}</span><ChevronDown size={16} />
    </summary>
    <div>
      <h3>{row.question}</h3>
      {bank?.questions.some(item => item.id === row.id) && (
        <a className="link" href="#questions" onClick={() => selectBank(bank.id, row.id)}>到题库查看当前题目</a>
      )}
      {row.source && <p>来源 · {row.source}</p>}
      <div className="quiz-pair">
        <div><b>模型回答</b><p>{row.actual}</p></div>
        <div><b>标准答案</b><p>{row.answer}</p></div>
      </div>
      {row.keywords.length ? <>
        <div className="row">
          <b>评分要点</b>
          <span>{row.missing.length ? '未命中 ' + row.missing.length + ' 项' : '全部命中'}</span>
        </div>
        <div className="quiz-keywords">
          {row.keywords.map(item => row.missing.includes(item)
            ? <span key={item} className="quiz-fail"><CircleX size={14} />{item.replaceAll('|', ' / ')}</span>
            : <span key={item} className="quiz-pass"><CheckCircle2 size={14} />{item.replaceAll('|', ' / ')}</span>)}
        </div>
      </> : <p>{row.passed ? '归一化后的全文一致。' : '归一化后的全文与标准答案不一致。'}</p>}
    </div>
  </details>
}

function Report({ run, runs, bank, choose }: {
  run: Run; runs: Run[]; bank?: Dataset; choose: (id: string) => void
}) {
  const [category, setCategory] = useState('')
  const [onlyFailed, setOnlyFailed] = useState(false)
  const stats = quizStats(run.results)
  const rows = run.results.map((row, index) => ({ row, number: index + 1 }))
    .filter(({ row }) => (!category || category === row.category) && (!onlyFailed || !row.passed))
  return <>
    <Metrics stats={stats} elapsed={run.elapsed_ms} />
    <div className="quiz-charts">
      <section className="panel" aria-label="分类通过率">
        <div className="panel-bar"><h2><ChartNoAxesColumn />分类通过率</h2><span>点击分类筛选明细</span></div>
        <div className="quiz-groups">
          {stats.groups.map(group =>
            <button key={group.category} aria-pressed={category === group.category}
              onClick={() => setCategory(category === group.category ? '' : group.category)}>
              <span title={group.category}>{group.category}</span>
              <progress value={group.passed} max={group.total} aria-label={group.category + '通过率'} />
              <span>{group.passed} / {group.total}</span><b>{ratio(group.passed, group.total)}</b>
            </button>)}
        </div>
      </section>
      <HistoryChart run={run} runs={runs} stats={stats} choose={choose} />
    </div>
    <section className="panel quiz-detail" aria-label="逐题明细">
      <div className="panel-bar">
        <h2><ListChecks />逐题明细 <span className="counter">{rows.length} / {stats.total}</span></h2>
        <div className="row">
          {category && <button className="outline" onClick={() => setCategory('')}>清除分类筛选</button>}
          <button className="outline" aria-pressed={onlyFailed} onClick={() => setOnlyFailed(!onlyFailed)}>只看未通过</button>
        </div>
      </div>
      {rows.length ? rows.map(({ row, number }) => <Answer key={row.id} row={row} number={number} bank={bank} />)
        : <p className="quiz-blank">当前范围内没有未通过的题目。</p>}
    </section>
  </>
}

export default function QuizResults() {
  const [chosen, setChosen] = useState('')
  const [runId, setRunId] = useState('')
  const [posting, setPosting] = useState(false)
  const [error, setError] = useState('')
  const submitting = useRef(false)
  const library = useTaskRead(readLibrary, 0, '')
  const history = useTaskRead(readRuns, pollDelay, '', posting)
  const { active, runs = [] } = history.data ?? {}
  const banks = library.data?.banks ?? []
  const options = new Map(banks.map(bank => [bank.id, bank.name + ' · ' + bank.questions.length + ' 题']))
  for (const run of runs) {
    if (!options.has(run.bank_id)) options.set(run.bank_id, run.bank_name + '（仅历史）')
  }
  const bankId = options.has(chosen) ? chosen : (library.data && selectedBank(library.data)?.id) ?? runs[0]?.bank_id
  const bank = banks.find(item => item.id === bankId)
  const records = runs.filter(item => item.bank_id === bankId)
  const run = records.find(item => item.id === runId) ?? records[0]
  const loading = library.loading || history.loading
  const failed = library.failed || history.failed
  useEffect(() => {
    const original = document.title
    document.title = '答题评测 · JobPilot'
    return () => { document.title = original }
  }, [])
  async function start() {
    if (submitting.current || !library.data || !bank?.questions.length || active || loading || failed) return
    submitting.current = true
    setPosting(true)
    setError('')
    try {
      await startRun(library.data.revision, bank.id)
      setRunId('')
    } catch (err) {
      setError(err instanceof Error ? err.message : '提交结果未知，请刷新核实。')
      library.refresh()
    } finally {
      // 不自动重发。恢复 GET 后读取服务端当前状态，即使本次提交回执丢失。
      history.refresh()
      setPosting(false)
      submitting.current = false
    }
  }
  return <main className="quiz-results" aria-label="答题评测">
    <div className="summary">
      <div className="row"><h1>答题评测</h1><span className="counter">LangSmith 本地评测</span></div>
      <div className="row">
        <a href="#questions" className="outline"><BookOpen size={15} />管理题库</a>
        <button className="outline" disabled={loading || posting} onClick={() => {
          setError('')
          library.refresh()
          history.refresh()
        }}><RefreshCw size={15} />刷新结果</button>
        <button className="quiz-start" onClick={start} disabled={!bank?.questions.length || !!active || posting || loading || failed}>
          <Play size={15} />{posting ? '提交中…' : active ? '评测中…' : '开始评测'}
        </button>
      </div>
    </div>
    <div className="quiz-pickers">
      <label>题库<select value={bankId ?? ''} disabled={!options.size || posting}
        onChange={event => {
          const id = event.target.value
          setChosen(id)
          if (banks.some(item => item.id === id)) selectBank(id)
          setRunId('')
        }}>
        {!options.size && <option value="">暂无题库</option>}
        {Array.from(options, ([id, name]) => <option key={id} value={id}>{name}</option>)}
      </select></label>
      {run && <label>评测记录<select value={run.id} onChange={event => setRunId(event.target.value)}>
        {records.map((item, i) => <option key={item.id} value={item.id}>
          {i === 0 ? '最新 · ' : ''}{stamp(item.started)} · {item.model}
        </option>)}
      </select></label>}
      {run && <span>记录版本 {run.revision} · LangSmith SDK {run.sdk_version}</span>}
    </div>
    <div className="row quiz-explain">
      <Info size={15} />本机模型只接收题面。按要点命中比例计分，全部命中才通过。无要点时按归一化全文匹配。关键词无法判断语义和否定，请展开原文复核。
    </div>
    {failed && <div className="notice" role="alert">读取{library.failed ? '题库' : '评测记录'}失败，请刷新核实。{run && '以下显示上次读取的结果。'}</div>}
    {error && <div className="notice" role="alert">{error}</div>}
    {history.data?.error && <div className="notice" role="alert">{history.data.error}</div>}
    {active && <div className="panel quiz-progress" role="status">
      <strong>{banks.find(item => item.id === active.bank_id)?.name ?? '本机题库'} · {failed ? '进度待核实' : '正在评测'}</strong>
      <progress max={active.total} value={active.done} aria-label="评测进度" />
      {active.done} / {active.total} 题{run && ' · 下方为历史结果'}
    </div>}
    {run && bank && !sameRubric(bank.questions, run.results) &&
      <div className="notice" role="status">当前题库与所选记录的题目或评分标准不同。下方展示评测时的快照，开始评测将使用当前题库。</div>}
    {run ? <Report key={run.id} run={run} runs={records} bank={bank} choose={setRunId} />
      : !failed && !active && <section className="panel quiz-blank" role="status">
        {loading ? '正在读取题库和评测记录…' : bank?.questions.length ? '暂无评测记录。点击「开始评测」让本机模型作答。'
          : '当前没有可评测的题目，请到「管理题库」添加或导入中文题目和标准答案。'}
      </section>}
  </main>
}
