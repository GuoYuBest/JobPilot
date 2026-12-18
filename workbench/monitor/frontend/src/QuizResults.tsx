import { useEffect, useRef, useState } from 'react'
import {
  ArrowUpRight, BookOpen, ChartNoAxesColumn, CheckCircle2, ChevronDown, CircleX, Clock3,
  Gauge, Info, ListChecks, Play, RefreshCw, Scale, Trash2, TrendingUp,
} from 'lucide-react'
import { ratio } from './evaluation'
import { duration } from './labels'
import {
  deleteComparisonModel, readLibrary, readRuns, selectBank, selectedBank, startJudge, startRun,
  type ComparisonRow, type Dataset, type JudgeGrade, type Result, type Run,
} from './quiz-api'
import {
  disagrees, judgeStats, latestComparison, quizPollDelay, quizStats, quizTrend, sameRubric,
} from './quiz-results'
import { useTaskRead } from './use-task-read'
import './quiz-results.css'

const stamp = (iso: string) => new Date(iso).toLocaleString('zh-CN', { hour12: false })
type Stats = ReturnType<typeof quizStats>
type Comparison = NonNullable<ReturnType<typeof latestComparison>>

type Action = 'local' | 'judge' | ComparisonRow

function confirmDeletion({ id, model, records }: ComparisonRow) {
  const answers = records.reduce((sum, run) => sum + run.results.length, 0)
  const grades = records.reduce((sum, run) => sum + (run.judge?.results.length ?? 0), 0)
  return window.confirm([
    '确定删除「' + model + '」在本轮的评测记录吗？此操作无法撤销。',
    '仅删除该模型的 ' + records.length + ' 组记录，包含 ' + answers + ' 份回答及成绩、' + grades + ' 条 Codex 评分。',
    '保留其他模型的成绩、其他轮次和题库，不卸载本机模型。',
    '',
    '对比编号 ' + id,
  ].join('\n'))
}

function ModelComparison({ data, selected, choose, posting, remove, deleting }: {
  data: Comparison; selected?: string; choose: (runs: Run[]) => void; posting: boolean
  remove?: (target: ComparisonRow) => void; deleting?: string
}) {
  const { rows, completed, complete, total, head } = data
  return <section className="panel model-comparison" aria-label="本轮模型对比">
    <div className="task-sets-heading">
      <h2><ChartNoAxesColumn size={16} />本轮模型对比</h2>
      <span>题库 v{head.revision} · 提示词 v{head.prompt_version ?? 1} · 本机离线作答 · 关闭思考</span>
      <span className="row">
        {!data.mismatch && (complete ? '已完成 · 点击模型查看各套结果' : `已完成 ${completed} / ${data.expected} 组 · 全部完成后显示评分`)}
      </span>
    </div>
    {data.mismatch ? <div className="notice" role="status">
      最近一轮对比的题库、评分标准或运行版本不一致。请在评测记录中核对各次快照。
    </div> : <table>
      <thead><tr>
        <th scope="col">模型</th><th scope="col">已测题数</th><th scope="col">规则通过</th>
        <th scope="col">规则均分</th><th scope="col">定式题准确率</th><th scope="col">开放题要点覆盖率</th>
        <th scope="col">本地总耗时</th><th scope="col">平均每题</th>
        <th scope="col">开放题语义均分 · 分歧</th><th scope="col">综合分 · 满分题数</th>
        <th scope="col">操作</th>
      </tr></thead>
      <tbody>{rows.map(({ model, records, all, exact, open, elapsed, judging }) =>
        <tr key={model} className={selected === model ? 'is-selected' : undefined}>
          <th scope="row"><button aria-pressed={selected === model} disabled={posting}
            onClick={() => choose(records)}>{model}</button></th>
          <td>{all.total} / {total}</td>
          {complete ? <>
            <td>{all.passed} 题 · <strong>{ratio(all.passed, all.total)}</strong></td>
            <td>{all.average?.toFixed(1)}</td>
            <td>{exact.total ? `${exact.passed}/${exact.total} · ${ratio(exact.passed, exact.total)}` : '—'}</td>
            <td>{open.total ? `${open.average?.toFixed(1)}% · ${open.total} 题` : '—'}</td>
            <td>{duration(elapsed)}</td><td>{duration(elapsed / all.total)}</td>
            {data.judgeMismatch || !judging.combined
              ? <td colSpan={2}>已评 {judging.reviewed} / {judging.open} 道开放题</td>
              : <>
                <td>{judging.semantic
                  ? <>{judging.semantic.average.toFixed(1)} · {judging.semantic.differences} 题</> : '—'}</td>
                <td><strong>{judging.combined.average.toFixed(1)}</strong> · {judging.combined.passed} / {total}</td>
              </>}
          </> : <td colSpan={8}><progress value={all.total} max={total} aria-label={model + '覆盖题数'} /></td>}
          <td><button className="delete-comparison" disabled={!complete || !remove}
            aria-label={`删除 ${model} 的本轮评测记录`}
            onClick={() => remove?.({ id: data.id, model, records })}>
            <Trash2 size={14} />{deleting === model ? '删除中…' : '删除'}
          </button></td>
        </tr>)}</tbody>
    </table>}
    {complete && <div className="judge-method">{data.judgeMismatch
      ? '本轮的评审模型或评审标准版本不一致，暂停汇总语义分和综合分。可点击模型查看各套成绩。'
      : '综合分按题等权计算，定式题取规则分，开放题取 Codex 语义分。同一模型的开放题全部评审后显示，耗时列仅含本机评测。'}
    </div>}
  </section>
}

function TaskSets({ banks, runs, selected, choose, posting, model, combined }: {
  banks: Dataset[]; runs: Run[]; selected?: string; choose: (id: string) => void; posting: boolean
  model?: string; combined: boolean
}) {
  const tasks = banks.filter(bank => /^p[01]-/.test(bank.id))
  if (!tasks.length) return null
  return <section className="panel task-sets" aria-label="中文任务评测集">
    <div className="task-sets-heading">
      <h2><BookOpen size={16} />中文任务评测集</h2>
      <span>{tasks.length} 套 · {tasks.reduce((total, bank) => total + bank.questions.length, 0)} 题</span>
      <span>{model ? '本轮 · ' + model : '各题库最新记录'} · {combined ? '综合满分题数' : '规则通过数'} / 题数</span>
    </div>
    {['p0', 'p1'].map(level => {
      const group = tasks.filter(bank => bank.id.startsWith(level + '-'))
      return group.length > 0 && <div className="task-set-row" key={level}>
        <b>{level.toUpperCase()}</b>
        {group.map(bank => {
          const last = runs.find(item => item.bank_id === bank.id)
          const current = last && sameRubric(bank.questions, last.results)
          const count = (last && combined ? judgeStats([last]).combined?.passed : last?.results.filter(item => item.passed).length) ?? 0
          const total = bank.questions.length
          const label = current ? count + ' / ' + total : last ? '题目已更新' : total ? '待测 · ' + total + ' 题' : '空题库'
          return <button key={bank.id} disabled={posting || (!!model && !last)} aria-pressed={selected === bank.id}
            title={bank.name + (last ? ' · ' + last.model + ' · ' + stamp(last.started) : '')}
            onClick={() => choose(bank.id)}>
            <strong>{bank.name.replace(/^P[01] · /, '') || bank.name}</strong>
            <span>{last?.judge && <Scale size={14} aria-label="已有 Codex 评审" />}{label}</span>
            {current && <progress aria-label={bank.name + (combined ? '综合满分题数' : '规则通过数')} value={count} max={total} />}
          </button>
        })}
      </div>
    })}
  </section>
}

function Metrics({ stats, elapsed }: { stats: Stats; elapsed: number }) {
  return <div className="metrics" aria-label="答题统计">
    <div>
      <span className="quiz-ring" aria-hidden="true"
        style={{ background: 'conic-gradient(var(--green) ' + ratio(stats.passed, stats.total) + ', var(--line) 0)' }} />
      <div>规则通过率<strong>{ratio(stats.passed, stats.total)}</strong></div>
    </div>
    <div>
      <span className="metric-icon"><CheckCircle2 /></span>
      <div>规则通过 / 未通过<strong>{stats.passed} <small>/</small> <span className={stats.failed ? 'danger-text' : ''}>{stats.failed}</span> <small>题</small></strong></div>
    </div>
    <div>
      <span className="metric-icon"><Gauge /></span>
      <div>规则均分<strong>{stats.average?.toFixed(1) ?? '—'} <small>/ 100</small></strong></div>
    </div>
    <div>
      <span className="metric-icon"><Clock3 /></span>
      <div>本地评测耗时<strong>{duration(elapsed)}</strong></div>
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
      { label: run.judge ? '部分正确' : '部分命中', count: stats.partial, color: 'var(--amber)' },
      { label: '零分', count: stats.zero, color: 'var(--red)' },
    ]
    return <section className="panel" aria-label="得分分布">
      <div className="panel-bar"><h2><ChartNoAxesColumn />{run.judge ? '综合' : '规则'}得分分布</h2><span>共 {stats.total} 题</span></div>
      <div className="quiz-distribution">
        <div aria-hidden="true">{bands.map(band =>
          <span key={band.label} style={{ flex: band.count, background: band.color }} />)}</div>
        <div>{bands.map(band =>
          <span key={band.label}><i style={{ color: band.color }} />{band.label} <b>{band.count} 题</b></span>)}</div>
        <span>暂无可比记录。模型、提示词版本、题目及评分标准相同时可比较趋势。</span>
      </div>
    </section>
  }
  return <section className="panel" aria-label="通过率趋势">
    <div className="panel-bar">
      <h2><TrendingUp />规则通过率趋势</h2><span>同模型、同提示词版本、同题同标准 · 从早到晚</span>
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

function JudgePanel({ run, disabled, start, showDifferences, toggle }: {
  run: Run; disabled: boolean; start: () => void; showDifferences: boolean; toggle: () => void
}) {
  const { open, semantic, combined } = judgeStats([run])
  const { judge } = run
  if (!open) return <div className="row quiz-explain">
    <Info size={15} />本套均为定式题，使用归一化全文匹配。本套综合分 {combined?.average.toFixed(1)}，满分 {combined?.passed} / {combined?.total} 题。
  </div>
  if (!judge || !semantic || !combined) return <section className="panel judge-entry" aria-label="开放题评审">
    <h2><Scale />开放题评审</h2>
    <span>本记录有 {open} 道开放题，规则分仅反映要点覆盖率。确认后将发给外部 Codex 服务评审，可能消耗额度。</span>
    <button className="outline" disabled={disabled} onClick={start}>
      Codex 评审<ArrowUpRight size={15} />
    </button>
  </section>
  return <section className="panel judge-summary" aria-label="Codex 评审">
    <div className="judge-heading">
      <h2><Scale />Codex 评审</h2>
      <span>{judge.model} · 评审标准 v{judge.version}</span>
      <span>仅供复核，不代表人工验收</span>
      <time dateTime={judge.started}>{stamp(judge.started)} · 耗时 {duration(judge.elapsed_ms)}</time>
    </div>
    <div className="judge-metrics">
      <div>本套综合分<strong>{combined.average.toFixed(1)} <small>/ 100</small></strong></div>
      <div>综合满分题数<strong>{combined.passed} <small>/ {combined.total} 题</small></strong></div>
      <div>开放题语义均分<strong>{semantic.average.toFixed(1)} <small>/ 100</small></strong></div>
      <div>开放题语义通过<strong>{semantic.passed} <small>/ {open} 题</small></strong></div>
      <div>通过判定分歧<strong>{semantic.differences} <small>题</small></strong></div>
      <button className="outline" disabled={!semantic.differences} aria-pressed={showDifferences}
        aria-controls="quiz-details" onClick={toggle}>{showDifferences ? '查看全部' : '查看分歧'}</button>
    </div>
    <div className="judge-method">
      定式题按规则评分，开放题按语义评 0、50 或 100 分。综合分按题等权，满分才通过。规则与语义的通过判定不同时标为分歧。
    </div>
  </section>
}

function Answer({ row, number, bank, grade, judged }: {
  row: Result; number: number; bank?: Dataset; grade?: JudgeGrade; judged: boolean
}) {
  const difference = disagrees(row, grade)
  return <details className={judged ? 'quiz-answer judged-answer' : 'quiz-answer'}>
    <summary>
      <span>#{number}</span>
      <strong title={row.question}>{row.question}</strong>
      <span title={row.category}>{row.category}</span>
      <span className={row.passed ? 'quiz-pass' : 'quiz-fail'}>
        {row.passed ? <CheckCircle2 size={15} /> : <CircleX size={15} />}{row.passed ? '规则通过' : '规则未通过'}
      </span>
      <span>{Number((row.score * 100).toFixed(1))} 分</span>
      {grade ? <span className={difference ? 'judge-mark disagreement' : 'judge-mark'}>
        语义 {grade.score * 100} 分{difference && ' · 分歧'}
      </span> : judged && <span>定式题</span>}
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
      {grade && <div className="judge-detail">
        <b>Codex 评审 · {grade.score * 100} 分 · {grade.score === 1 ? '通过' : '未通过'}</b>
        <p>{grade.reason}</p>
        <b>回答原文摘录</b>
        <p>{grade.evidence}</p>
      </div>}
      {row.keywords.length ? <>
        <div className="row">
          <b>评分要点</b>
          <span>{row.missing.length ? '未命中 ' + row.missing.length + ' 项' : '全部命中'}</span>
          <span>开放题需人工复核 · 请检查照抄、否定词、过期结论及新增事实</span>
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

function Report({ run, runs, bank, choose, disabled, judge }: {
  run: Run; runs: Run[]; bank?: Dataset; choose: (id: string) => void; disabled: boolean; judge: () => void
}) {
  const [category, setCategory] = useState('')
  const [filter, setFilter] = useState<'all' | 'failed' | 'differences'>('all')
  const details = useRef<HTMLElement>(null)
  const rules = quizStats(run.results)
  const grades = new Map(run.judge?.results.map(grade => [grade.id, grade]))
  const answers = run.results.map((row, index) => {
    const grade = grades.get(row.id)
    const score = grade?.score ?? row.score
    return { row, number: index + 1, grade, score, passed: score === 1, category: row.category }
  })
  const stats = run.judge ? quizStats(answers) : rules
  const rows = answers.filter(({ row, grade, passed }) => (!category || category === row.category) &&
    (filter === 'all' || (filter === 'failed' ? !passed : disagrees(row, grade))))
  return <>
    <JudgePanel run={run} disabled={disabled} start={judge} showDifferences={filter === 'differences'}
      toggle={() => {
        setCategory('')
        setFilter(filter === 'differences' ? 'all' : 'differences')
        details.current?.scrollIntoView({ block: 'start' })
      }} />
    <Metrics stats={rules} elapsed={run.elapsed_ms} />
    <div className="quiz-charts">
      <section className="panel" aria-label="分类通过率">
        <div className="panel-bar"><h2><ChartNoAxesColumn />分类通过率</h2><span>{run.judge ? '综合评分' : '规则评分'} · 点击分类筛选明细</span></div>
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
    <section className="panel quiz-detail" aria-label="逐题明细" ref={details} id="quiz-details">
      <div className="panel-bar">
        <h2><ListChecks />逐题明细 <span className="counter">{rows.length} / {stats.total}</span></h2>
        <div className="row">
          {category && <button className="outline" onClick={() => setCategory('')}>清除分类筛选</button>}
          {run.judge && <button className="outline" aria-pressed={filter === 'differences'}
            onClick={() => setFilter(filter === 'differences' ? 'all' : 'differences')}>只看分歧</button>}
          <button className="outline" aria-pressed={filter === 'failed'}
            onClick={() => setFilter(filter === 'failed' ? 'all' : 'failed')}>{run.judge ? '只看综合未通过' : '只看未通过'}</button>
        </div>
      </div>
      {rows.length ? rows.map(item => <Answer key={item.row.id} {...item} bank={bank} judged={!!run.judge} />)
        : <p className="quiz-blank">当前范围没有符合筛选条件的题目。</p>}
    </section>
  </>
}

export default function QuizResults() {
  const [chosen, setChosen] = useState('')
  const [runId, setRunId] = useState('')
  const [pending, setPending] = useState<Action>()
  const posting = pending !== undefined
  const [error, setError] = useState('')
  const submitting = useRef(false)
  const library = useTaskRead(readLibrary, 0, '')
  const history = useTaskRead(readRuns, quizPollDelay, '', posting)
  const { active, runs = [] } = history.data ?? {}
  const judging = active?.judge_run_id ? runs.find(item => item.id === active.judge_run_id) : undefined
  const banks = library.data?.banks ?? []
  const options = new Map(banks.map(bank => [bank.id, bank.name + ' · ' + bank.questions.length + ' 题']))
  for (const run of runs) {
    if (!options.has(run.bank_id)) options.set(run.bank_id, run.bank_name + '（仅历史）')
  }
  const bankId = options.has(chosen) ? chosen : (library.data && selectedBank(library.data)?.id) ?? runs[0]?.bank_id
  const bank = banks.find(item => item.id === bankId)
  const records = runs.filter(item => item.bank_id === bankId)
  const run = records.find(item => item.id === runId) ?? records[0]
  const comparison = latestComparison(banks, runs, history.data?.comparison_size)
  const focused = comparison?.rows.find(row => row.records.some(item => item.id === run?.id))
  const loading = library.loading || history.loading
  const failed = library.failed || history.failed
  function chooseBank(id: string, selection = focused?.records) {
    setChosen(id)
    if (banks.some(item => item.id === id)) selectBank(id)
    setRunId(selection?.find(item => item.bank_id === id)?.id ?? '')
  }
  useEffect(() => {
    const original = document.title
    document.title = '答题评测 · JobPilot'
    return () => { document.title = original }
  }, [])
  async function submit(kind: Action) {
    if (submitting.current || posting || active || loading || failed) return
    if (typeof kind === 'object') {
      if (!comparison?.complete || !confirmDeletion(kind)) return
    } else if (kind === 'judge') {
      const open = run?.results.filter(item => item.keywords.length).length
      if (!run || run.judge || !open || !window.confirm([
        '是否将这份记录中的 ' + open + ' 道开放题发给外部 Codex 服务评审？',
        run.bank_name + ' · ' + run.model + ' · ' + stamp(run.started),
        '题库 v' + run.revision + ' · 记录 ' + run.id,
        '',
        '将发送题面、标准答案、评分要点和实际回答，可能消耗 Codex 额度。',
        '请确认上述内容均不含密钥、个人信息或其他敏感资料。评审结果单独保存，不会覆盖原规则分。',
      ].join('\n'))) return
    } else if (!library.data || !bank?.questions.length) return
    submitting.current = true
    setPending(kind)
    setError('')
    try {
      if (typeof kind === 'object') {
        await deleteComparisonModel(kind)
        if (run?.comparison_id === kind.id && run.model === kind.model) {
          const next = records.find(item => item.comparison_id === kind.id && item.model !== kind.model)
          setRunId(next?.id ?? '')
        }
      } else if (kind === 'judge') {
        await startJudge(run.id)
        setRunId(run.id)
      } else if (kind === 'local' && library.data && bank) {
        await startRun(library.data.revision, bank.id)
        setRunId('')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '提交结果未知，请刷新核实。')
      library.refresh()
    } finally {
      // 不自动重发。恢复 GET 后读取服务端当前状态，即使本次提交回执丢失。
      history.refresh()
      setPending(undefined)
      submitting.current = false
    }
  }
  return <main className="quiz-results" aria-label="答题评测">
    <div className="summary">
      <div className="row"><h1>答题评测</h1><span className="counter">LangSmith 本地评测</span></div>
      <div className="row">
        {comparison && <span className="quiz-explain">开始评测使用工作台默认模型</span>}
        <a href="#questions" className="outline"><BookOpen size={15} />管理题库</a>
        <button className="outline" disabled={loading || posting} onClick={() => {
          setError('')
          library.refresh()
          history.refresh()
        }}><RefreshCw size={15} />刷新结果</button>
        <button className="quiz-start" onClick={() => submit('local')} disabled={!bank?.questions.length || !!active || posting || loading || failed}>
          <Play size={15} />{pending === 'local' ? '提交中…' : active && !judging ? '评测中…' : '开始评测'}
        </button>
      </div>
    </div>
    {error && <div className="notice" role="alert">{error}</div>}
    {comparison && <ModelComparison data={comparison} selected={focused?.model} posting={posting}
      deleting={typeof pending === 'object' ? pending.model : undefined}
      remove={active || posting || loading || failed ? undefined : submit}
      choose={items => chooseBank((items.find(item => item.bank_id === bankId) ?? items[0]).bank_id, items)} />}
    {history.data && <TaskSets banks={banks} runs={focused?.records ?? runs} model={focused?.model}
      combined={!!(comparison?.complete && !comparison.judgeMismatch && focused?.judging.semantic)}
      selected={bankId} choose={chooseBank} posting={posting} />}
    <div className="quiz-pickers">
      <label>题库<select value={bankId ?? ''} disabled={!options.size || posting}
        onChange={event => chooseBank(event.target.value)}>
        {!options.size && <option value="">暂无题库</option>}
        {Array.from(options, ([id, name]) => <option key={id} value={id}>{name}</option>)}
      </select></label>
      {run && <label>评测记录<select value={run.id} disabled={posting} onChange={event => setRunId(event.target.value)}>
        {records.map((item, i) => <option key={item.id} value={item.id}>
          {i === 0 ? '最新 · ' : ''}{stamp(item.started)} · {item.model}{item.judge && ' · 已评审'}
        </option>)}
      </select></label>}
      {run && <span>题库 v{run.revision} · 提示词 v{run.prompt_version ?? 1} · LangSmith SDK {run.sdk_version}</span>}
    </div>
    {failed && <div className="notice" role="alert">读取{library.failed ? '题库' : '评测记录'}失败，请刷新核实。{run && '以下显示上次读取的结果。'}</div>}
    {history.data?.error && <div className="notice" role="alert">{history.data.error}</div>}
    {active && <div className="panel quiz-progress" role="status">
      <strong>{judging ? judging.bank_name + ' · ' + judging.model : banks.find(item => item.id === active.bank_id)?.name ?? '本机题库'}
        {failed ? ' · 进度待核实' : judging ? ' · Codex 评审中' : ' · 正在评测'}</strong>
      <progress max={active.total} value={active.done} aria-label="评测进度" />
      {active.done} / {active.total} 题{!judging && run && ' · 下方为历史结果'}
      {judging && judging.id !== run?.id && <button className="link" onClick={() => chooseBank(judging.bank_id, [judging])}>
        查看评审中记录
      </button>}
    </div>}
    {pending === 'judge' && <div className="row quiz-explain" role="status">正在提交 Codex 评审，请稍候…</div>}
    {run && bank && !sameRubric(bank.questions, run.results) &&
      <div className="notice" role="status">当前题库与所选记录的题目或评分标准不同。下方展示评测时的快照，开始评测将使用当前题库。</div>}
    {run ? <Report key={run.id} run={run} runs={records} bank={bank} choose={setRunId}
      disabled={!!active || posting || loading || failed} judge={() => submit('judge')} />
      : !failed && !active && <section className="panel quiz-blank" role="status">
        {loading ? '正在读取题库和评测记录…' : bank?.questions.length ? '暂无评测记录。点击「开始评测」让本机模型作答。'
          : '当前没有可评测的题目，请到「管理题库」添加或导入中文题目和标准答案。'}
      </section>}
  </main>
}
