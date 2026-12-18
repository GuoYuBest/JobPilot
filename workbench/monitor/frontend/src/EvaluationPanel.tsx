import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import {
  ArrowRight, ChartColumn, CheckCheck, ChevronDown, Clock3, FlaskConical, Gauge,
  History, Info, RefreshCw, Search, Users, Wrench,
} from 'lucide-react'
import {
  byPeriod, comparableRuns, evidenceLabels, outcomes, passed, ratio, readEvaluation,
  scopes, selectScores, stateNames, summarizeScores,
  type CaseScore, type Evaluation, type Experiment, type Scope, type Score,
} from './evaluation'
import { duration, formatCount, intentName, roles } from './labels'
import { requestHash } from './request-link'
import { useTaskRead } from './use-task-read'
import './evaluation.css'

type Stats = ReturnType<typeof summarizeScores>
const titles = { overview: '质量概览', experiments: '评测实验', compare: '实验对比' }
type EvaluationView = keyof typeof titles
const number = (n: number | null) => formatCount(n ?? undefined)
const stamp = (s: string) => new Date(s).toLocaleString('zh-CN', { hour12: false })
function time(ms: number | null) {
  if (ms == null || ms < 60000) return duration(ms ?? undefined)
  const seconds = Math.round(ms / 1000)
  if (seconds >= 3600) return Math.floor(seconds / 3600) + ' 小时 ' + Math.floor(seconds % 3600 / 60) + ' 分'
  return Math.floor(seconds / 60) + ' 分 ' + seconds % 60 + ' 秒'
}
function Panel({ title, icon, action, children }: {
  title: string; icon: ReactNode; action?: ReactNode; children: ReactNode
}) {
  return (
    <section className="panel eval-panel" aria-label={title}>
      <div className="panel-bar"><h2>{icon}{title}</h2>{action}</div>
      {children}
    </section>
  )
}

function Cards({ stats: s }: { stats: Stats }) {
  const cards = [
    [<CheckCheck />, '分派完成率', ratio(s.routed, s.closed), s.routed + ' / ' + s.closed + ' 个已明确结果'],
    [<Gauge />, '开发首轮通过率', ratio(s.pass, s.judged), s.pass + ' / ' + s.judged + ' 个可判定 · ' + (s.development-s.judged) + ' 个缺证据'],
    [<Wrench />, '工具成功率', ratio(s.success, s.finished), number(s.success) + ' / ' + number(s.finished) + ' 次已确认调用'],
    [<Clock3 />, '耗时中位数', time(s.median), 'P95  ' + time(s.p95) + ' · ' + s.timed + ' 个样本'],
  ] as const
  return <div className="eval-cards">
    {cards.map(([icon,label,value,note]) => <div className="panel" key={label}>
      <span className="eval-icon">{icon}</span>
      <div><span>{label}</span><strong>{value}</strong><small>{note}</small></div>
    </div>)}
  </div>
}

function Comparison({ groups, version, toggle, selected, choose }: {
  groups: Map<string, Score[]>; version: boolean; toggle: (value: boolean) => void
  selected: string; choose: (period: string) => void
}) {
  return <Panel title="历史对比" icon={<ChartColumn />} action={
    <div className="eval-switch">
      <button aria-pressed={!version} onClick={() => toggle(false)}>按日期</button>
      <button aria-pressed={version} onClick={() => toggle(true)}>按版本</button>
    </div>
  }>
    <div className="eval-scroll">
      <table>
        <thead><tr>
          <th>{version ? '开发版本' : '请求日期'}</th><th>请求数</th><th>分派完成</th><th>测试与审查通过</th><th>已核验交付</th>
          <th>首轮通过</th><th>退回批次</th><th>退回后 Token</th><th>工具异常率</th><th>耗时中位数</th><th>已报 Token</th>
        </tr></thead>
        <tbody>
          {Array.from(groups, ([key,rows]) => {
            const s = summarizeScores(rows)
            return <tr key={key} className={key === selected ? 'eval-current' : ''}>
              <td><button className="link" aria-pressed={key === selected} onClick={() => choose(selected === key ? '' : key)}>{key}</button></td>
              <td>{rows.length}</td><td>{s.routed} / {s.closed}</td><td>{s.states.verified}</td>
              <td>{s.covered ? s.delivered : '—'}</td>
              <td>{s.judged ? s.pass + ' / ' + s.judged : '—'}</td><td>{s.returned}</td>
              <td>{number(s.repairTokens)}</td><td>{ratio(s.counts.errors,s.finished)}</td><td>{time(s.median)}</td><td>{number(s.tokens)}</td>
            </tr>
          })}
        </tbody>
      </table>
    </div>
    <p className="eval-caption">{version ? '版本按请求开始时的开发代码指纹分组，旧记录不补填版本。' : '按请求开始日期汇总，样本组成可能不同。'}点击首列查看该组明细，再点一次恢复全部。</p>
  </Panel>
}

function RoleTable({ stats }: { stats: Stats }) {
  const peak = Math.max(1, ...stats.roles.map(r => r.chain_ms))
  return <Panel title="角色用量" icon={<Users />} action={<span>已报 {number(stats.tokens)} Token · {stats.withUsage} 个请求</span>}>
    {stats.roles.length ? <div className="eval-scroll"><table>
      <thead><tr><th>角色</th><th>调用</th><th>链计时</th><th>累计耗时</th><th>已报 Token</th></tr></thead>
      <tbody>{stats.roles.map(r => <tr key={r.role}>
        <td>{roles[r.role] ?? '意图识别'}</td><td>{r.calls}</td><td>{r.timed} 次</td>
        <td><div className="eval-time"><progress max={peak} value={r.chain_ms} />{r.timed ? time(r.chain_ms) : '—'}</div></td>
        <td>{number(r.tokens)}</td>
      </tr>)}</tbody>
    </table></div> : <p className="eval-blank">暂无角色调用记录</p>}
    <p className="eval-caption">链耗时按次相加，包含模型调用。Token 为已报告的输入和输出之和，缺报时可能偏低。</p>
  </Panel>
}

function Failures({ stats: s }: { stats: Stats }) {
  return <Panel title="工具失败原因" icon={<Wrench />} action={<span>{number(s.failed)} 次失败 · {s.pending} 次待核实</span>}>
    <div className="eval-reasons">
      {s.reasons.map(([label,n]) => <div key={label}>
        <span>{label}</span><progress max={s.failed} value={n} aria-label={label} /><b>{number(n)}</b>
      </div>)}
      {!s.reasons.length && <span>{s.finished ? '没有失败记录' : '暂无已确认的工具调用'}</span>}
    </div>
    <p className="eval-caption">工具异常 {s.counts.errors} · 检查未通过 {s.counts.checks} · 无匹配 {s.counts.empty} · 未识别 {s.counts.unknown}</p>
  </Panel>
}

function Details({ rows, stats: s }: { rows: Score[]; stats: Stats }) {
  const [query,setQuery] = useState('')
  const [outcome, setOutcome] = useState('')
  const [evidence, setEvidence] = useState('')
  const matches = rows.filter(row => (!outcome || row.outcome === outcome)
    && (!evidence || row.delivery?.status === evidence)
    && row.request_id.includes(query.trim().replace(/^#/, '')))
  return <>
    <details className="panel eval-details">
      <summary><Wrench size={17} />工具明细 · {s.tools.length} 种<span>相邻同类失败 {s.repeated} 次</span><ChevronDown size={16} /></summary>
      <div className="eval-scroll"><table>
        <thead><tr><th>工具</th><th>成功</th><th>失败</th><th>待核实</th><th>成功率</th><th>相邻同类失败</th><th>主要原因</th></tr></thead>
        <tbody>{s.tools.map(tool => <tr key={tool.name}>
          <td>{tool.name}</td><td>{tool.success}</td><td>{tool.failed}</td><td>{tool.pending}</td>
          <td>{ratio(tool.success, tool.success + tool.failed)}</td><td>{tool.repeated}</td>
          <td>{Object.entries(tool.reasons).sort((a,b) => b[1] - a[1])[0]?.[0] ?? '—'}</td>
        </tr>)}</tbody>
      </table></div>
      <p className="eval-caption">相邻失败按同一轮的角色、操作标签和失败原因匹配。日志不含工具参数，无法据此断定是相同命令。</p>
    </details>
    <Panel title={'请求明细 · ' + matches.length} icon={<History />} action={<div className="row">
      {s.covered > 0 && <select className="outline" aria-label="筛选交付证据" value={evidence} onChange={e => setEvidence(e.target.value)}>
        <option value="">全部交付状态</option>
        {Array.from(s.evidence, ([key,count]) => <option key={key} value={key}>{evidenceLabels[key]} ({count})</option>)}
      </select>}
      <select className="outline" aria-label="筛选请求结果" value={outcome} onChange={e => setOutcome(e.target.value)}>
        <option value="">全部结果</option>
        {Object.entries(outcomes).map(([key,label]) => <option key={key} value={key}>{label} ({s.states[key as Score['outcome']]})</option>)}
      </select>
      <label className="search"><Search size={15} /><input type="search" aria-label="按请求编号搜索" placeholder="搜索请求编号" value={query} onChange={e=>setQuery(e.target.value)} /></label>
    </div>}>
      {matches.length ? <div className="eval-scroll"><table>
        <thead><tr><th>请求编号</th><th>开始时间</th><th>类型</th><th>分派结果</th><th>交付证据</th><th>耗时</th><th>工具失败 / 已确认</th><th>退回批次</th><th>退回后 Token</th><th>已报 Token</th></tr></thead>
        <tbody>{matches.map(row => {
          const tools = row.tools.reduce((n,t) => n + t.success + t.failed, 0)
          const failed = row.tools.reduce((n,t) => n+t.failed,0)
          return <tr key={row.request_id}>
            <td><a title={row.request_id} href={requestHash(row.request_id)}>#{row.request_id.slice(0,8)}</a></td>
            <td>{stamp(row.started)}</td><td>{row.intent === 'other' ? '其他' : intentName(row.intent)}</td>
            <td className={'eval-' + row.outcome}>{outcomes[row.outcome]}</td>
            <td className={row.delivery?.status === 'confirmed' ? 'eval-verified' : ''}>
              {row.delivery ? evidenceLabels[row.delivery.status] : '—'}
              {row.delivery?.commit_id && <span title={row.delivery.commit_id}> · {row.delivery.commit_id.slice(0,8)}</span>}
              {row.delivery?.status === 'pending' && <span> · v{row.delivery.revision}</span>}
            </td>
            <td>{time(row.elapsed_ms)}</td><td>{tools ? failed + ' / ' + tools : '—'}</td><td>{row.returns}</td>
            <td>{number(row.repair_tokens)}</td><td>{number(row.tokens)}</td>
          </tr>
        })}</tbody>
      </table></div> : <div className="eval-blank">没有符合条件的请求</div>}
      <p className="eval-caption">点击编号回到监测台。旧请求可能已超出实时日志窗口，评测库只保留统计结果。</p>
    </Panel>
  </>
}

function Baseline({ runs }: { runs: Evaluation['benchmarks'] }) {
  return <Panel title="固定评测集" icon={<FlaskConical />}>
    <p className="eval-caption">使用模拟角色和虚构数据验证工作流规则。每个场景的所有分支均通过才记为通过，结果独立于历史请求。</p>
    {runs.map(run => <div className="eval-run" key={run.started}>
      <div className="row"><strong>{run.suite}</strong><span>{stamp(run.started)}</span>
        <span>版本 {run.build_id ?? '未知'}</span><span>{time(run.elapsed_ms)}</span></div>
      <div>{run.groups.map(g => <div key={g.name}>
        {g.name}<b className={g.passed === g.total ? 'eval-verified' : 'eval-failed'}>{g.passed} / {g.total}</b>
      </div>)}</div>
    </div>)}
    {!runs.length && <div className="eval-blank">还没有本地基准记录</div>}
    <p className="eval-caption">在项目根目录运行 <code>uv run --locked --no-cache python -m workbench.evaluation.benchmark</code> 后刷新。页面不执行命令。</p>
  </Panel>
}

function describeStates(paths: CaseScore['observed']) {
  return paths.map(path => path.map(state => stateNames[state]).join(' → ') || '缺记录').join(' / ') || '缺记录'
}

function experimentLabel(run: Experiment) {
  return stamp(run.started) + ' · ' + (run.build_id ?? '版本未知')
}

function ExperimentResults({ run, baseline }: { run: Experiment; baseline?: Experiment }) {
  const prev = new Map(baseline?.cases.map(row => [row.name, passed(row)]))
  const cases = run.cases
  const improved = cases.filter(row => passed(row) && prev.get(row.name) === false).length
  const regressed = cases.filter(row => !passed(row) && prev.get(row.name)).length
  return <>
    <div className="eval-experiments eval-totals">
      <strong>场景通过 {cases.filter(passed).length} / {cases.length}</strong>
      <span>断言通过 {cases.filter(c => c.assertions).length}</span>
      <span>状态符合预期 {cases.filter(c => c.matched).length}</span>
      <span>共 {cases.reduce((n,c) => n + c.expected.length, 0)} 个预期分支</span>
      {baseline && <span>较对照改善 {improved} 项 · 退步 {regressed} 项</span>}
    </div>
    <div className="eval-scroll eval-paths"><table>
      <thead><tr><th>场景</th><th>分组</th><th>实际状态（各分支用 / 分隔）</th><th>断言</th><th>状态核对</th>{baseline && <th>较对照</th>}</tr></thead>
      <tbody>{cases.map(row => {
        const previous = prev.get(row.name)
        const changed = previous !== undefined && previous !== passed(row)
        return <tr key={row.name}>
          <td>{row.name}</td><td>{row.group}</td>
          <td>{describeStates(row.observed)}
            {!row.matched && <div className="eval-failed">预期 {describeStates(row.expected)}</div>}
          </td>
          <td className={row.assertions ? 'eval-verified' : 'eval-failed'}>{row.assertions ? '通过' : '未通过'}</td>
          <td className={row.matched ? 'eval-verified' : 'eval-failed'}>{row.matched ? '符合' : '不符'}</td>
          {baseline && <td className={changed ? (passed(row) ? 'eval-verified' : 'eval-failed') : ''}>
            {previous === undefined ? '—' : changed ? (passed(row) ? '改善' : '退步') : '持平'}
          </td>}
        </tr>
      })}</tbody>
    </table></div>
    <p className="eval-caption">场景通过需满足全部断言且各分支按预期暂停或结束。模拟受阻和异常属于预设场景。结果仅反映工作流规则，不衡量模型回答质量。</p>
  </>
}

function Experiments({ data, compare }: { data: Evaluation; compare: boolean }) {
  const [showBaseline, setShowBaseline] = useState(false)
  const [choice, setChoice] = useState('')
  const [reference, setReference] = useState('')
  const latest = data.benchmarks[0]
  const fixed = latest?.groups.reduce((n,g) => n + g.passed,0)
  const total = latest?.groups.reduce((n,g) => n + g.total,0)
  const source = !compare && <div className="eval-switch" role="group" aria-label="实验类型">
    <button aria-pressed={!showBaseline} onClick={() => setShowBaseline(false)}>
      <ChartColumn size={16} /> LangSmith 本地评测
    </button>
    <button aria-pressed={showBaseline} onClick={() => setShowBaseline(true)}>
      <FlaskConical size={16} /> 离线基准 {latest && <b className={fixed === total ? 'eval-verified' : 'eval-failed'}>{fixed} / {total}</b>}
    </button>
  </div>
  if (!compare && showBaseline) return <>{source}<Baseline runs={data.benchmarks} /></>
  const runs = data.langsmith_runs
  const run = runs?.find(item => item.started === choice) ?? runs?.[0]
  const earlier = runs && run ? comparableRuns(runs, run) : []
  const baseline = compare ? earlier.find(item => item.started === reference) ?? earlier[0] : undefined
  return <>
    {source}
    <Panel title={compare ? 'LangSmith 本地评测' : '场景结果'} icon={<FlaskConical />}
      action={run && <span>{run.suite} · SDK {run.sdk_version} · 耗时 {time(run.elapsed_ms)}</span>}>
      {runs && run ? <>
        <div className="eval-experiments">
          <label>查看实验<select value={run.started} onChange={event => {
            setChoice(event.target.value)
            setReference('')
          }}>
            {runs.map(item => <option key={item.started} value={item.started}>{experimentLabel(item)}</option>)}
          </select></label>
          {baseline && <label>对照实验<select value={baseline.started} onChange={event => setReference(event.target.value)}>
            {earlier.map(item => <option key={item.started} value={item.started}>{experimentLabel(item)}</option>)}
          </select></label>}
          {!compare && earlier.length > 0 && <a href="#compare">与历史实验对比 <ArrowRight size={15} /></a>}
        </div>
        {compare && !baseline
          ? <div className="eval-blank">暂无相同评测集的更早记录。仅可对比套件、场景、分组和预期都相同的实验。</div>
          : <ExperimentResults run={run} baseline={baseline} />}
      </> : <div className="eval-blank">{runs ? '还没有本地实验记录' : '当前监测服务未提供本地实验，请使用新版监测服务。'}</div>}
      <p className="eval-caption">
        在项目根目录运行 <code>uv run --locked --no-cache python -m workbench.evaluation.benchmark --langsmith</code> 后刷新。
        本地工作流实验只使用模拟数据，关闭上传。中文开发题的模型回答和得分见<a href="#quiz">答题评测</a>。
      </p>
    </Panel>
  </>
}

function Dashboard({ data, view }: { data: Evaluation; view: EvaluationView }) {
  const [scope, setScope] = useState<Scope>('execution')
  const [version,setVersion] = useState(false)
  const [period,setPeriod] = useState('')
  if (view !== 'overview') return <Experiments data={data} compare={view === 'compare'} />
  const selected = selectScores(data.requests, scope)
  const periods = byPeriod(selected, version ? 'version' : 'date')
  const rows = periods.get(period) ?? selected
  const stats = summarizeScores(rows)
  return <>
    <div className="eval-switch" role="group" aria-label="评测样本">
      {(Object.keys(scopes) as Scope[]).map(key =>
        <button key={key} aria-pressed={scope === key} onClick={()=>{setScope(key);setPeriod('')}}>
          {scopes[key]} <span>{selectScores(data.requests,key).length}</span>
        </button>)}
    </div>
    {!rows.length ? <div className="panel eval-blank">这类请求暂无可用样本</div> :
    <>
      <div className="eval-notes">
        <span><Info size={15} />{period || '全部时段'} · {rows.length} 个请求 · 测试与审查通过 {stats.states.verified} · 失败 {stats.states.failed} · 受阻 {stats.states.blocked} · 等待确认 {stats.states.waiting} · 待核实 {stats.states.unknown}</span>
        <span>可判定任务返工率 {ratio(stats.judged-stats.pass, stats.judged)} · 退回 {stats.returned} 批 · 退回后已报 {number(stats.repairTokens)} Token</span>
      </div>
      <Cards stats={stats} />
      {stats.development > 0 && <div className="panel eval-delivery">
        <strong><CheckCheck size={17}/>交付证据</strong>
        {stats.covered ? <>
          <span>已核验交付 <b>{stats.delivered}</b></span>
          <span>待入口核验 <b>{stats.evidence.get('pending') ?? 0}</b></span>
          {Array.from(stats.evidence, ([key,count]) => key !== 'confirmed' && key !== 'pending'
            && <span key={key}>{evidenceLabels[key]} <b>{count}</b></span>)}
          <span>每次交付已报 Token <b>{number(stats.perDelivery)}</b></span>
        </> : <span>当前服务未提供原任务证据，请检查监测服务版本。</span>}
      </div>}
      <Comparison groups={periods} version={version} toggle={value=>{setPeriod('');setVersion(value)}} selected={period} choose={setPeriod} />
      <div className="eval-pair"><RoleTable stats={stats} /><Failures stats={stats} /></div>
      <details className="panel eval-details">
        <summary><Info size={17} />统计口径与数据覆盖<span>可读日志与本地历史</span><ChevronDown size={16} /></summary>
        <p>分派完成率以分派完成、失败和受阻为分母。测试与审查通过另需开发、独立测试和审查依次返回完成回执。交付证据按原任务逐项核对，只列首个缺口。缺少快照或自检记录不表示历史任务交付失败。</p>
        <p>入口核验全部子任务、测试与审查并关联本机提交后才计入交付。每次交付已报 Token 用本组开发请求总用量除以确认数，包含失败尝试。没有确认、缺少原任务或有开发请求未报用量时不估算。</p>
        <p>开发首轮通过率只看可核实的首次退回或无退回且测试与审查通过的执行请求。当前可判定 {stats.judged} 个，其中 {stats.judged-stats.pass} 个有退回。已记录修复完成 {stats.repairs} 轮，旧日志可能缺失。取消 {stats.states.cancelled} 个。</p>
        <p>耗时取有记录的请求，恢复请求按首次开始至结束计算，包含等待。P95 使用最近秩。工具成功与异常均以已确认调用为分母。缺失用量显示为 —，计入缓存的输入和推理输出不再叠加。</p>
        <p>开发版本标识入口、角色、提示词与日志代码，未记录模型配置。归档过期后保留 {data.retained} 个历史请求，跳过 {data.skipped} 条无效事件、{data.fragments} 个缺少唯一开始事件的片段。</p>
      </details>
      <Details key={scope+period} rows={rows} stats={stats} />
    </>}
  </>
}

export default function EvaluationPanel({ view }: { view: EvaluationView }) {
  const { data, failed, loading, refresh } = useTaskRead(readEvaluation, 0, '')
  const panel = useRef<HTMLElement>(null)
  const title = titles[view]
  useLayoutEffect(() => {
    if (panel.current) panel.current.scrollTop = 0
  }, [view])
  useEffect(() => {
    const original = document.title
    document.title = title + ' · JobPilot'
    return () => { document.title = original }
  }, [title])
  return <main ref={panel} className="evaluation" aria-label={title}>
    <div className="summary">
      <div className="row"><h1>{title}</h1><span className="counter">本地评测库</span></div>
      <div className="row">{data && <time>更新于 {stamp(data.refreshed)}</time>}
        <button className="outline" disabled={loading} onClick={refresh}><RefreshCw size={15} />{loading ? '正在汇总' : '刷新评测'}</button>
      </div>
    </div>
    {failed && <div role="alert" className="notice">评测读取失败。请检查监测服务版本、本机日志和评测库。{data && '当前保留上次成功读取的数据。'}</div>}
    {view === 'overview' && data && (data.skipped > 0 || data.fragments > 0) && <div className="notice" role="status">本次跳过 {data.skipped} 条无效事件、{data.fragments} 个不完整请求，部分统计可能不完整。</div>}
    {data && <Dashboard data={data} view={view} />}
  </main>
}
