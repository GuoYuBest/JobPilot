import { Sparkles, BookOpen, Layers, Users, ChartColumn, LayoutGrid, Wrench, CircleCheck, Info, X, ArrowDown, ArrowUp, ChevronDown, ExternalLink, RefreshCw } from 'lucide-react'
import { useRef, useEffect, useState } from 'react'
import { ratio } from './evaluation'
import { duration } from './labels'
import { type Arm, compareCases, gpBaseline, hasResults, type Picks, readPicks, resolvePicks, savePicks } from './swe-comparison'
import { cacheStats } from './swe-cache'
import { callLabel, isNative, stageComparison, roleComparison, responsePhase } from './swe-breakdown'
import {
  groupKeys, stageLabels, statusLabels, subtypeKeys, timingLabels, toolKinds, toolLabels, type ToolMeans,
  toolStages, toolSubtypes, traceLabels, traceRows, type TraceStage,
} from './swe-tools'
import {
  hasLearning, isJudged, measuredCases, type Outcome, outcomeLabels, pairedCases, readSwe, summarize, type SweCase, type SweReport, toolComparison,
} from './swe-report'
import { useTaskRead } from './use-task-read'
import { gpTotals } from './swe-gp'
import { SweAssist } from './SweAssist'
import { SweRag } from './SweRag'
import { DailyPanel } from './DailyPanel'
import { GpUsage, GpDiagnosis, GpTools, type GpEntry } from './GpUsage'
import './swe-panel.css'

const labels = { direct: 'Codex 直连', platform: 'JobPilot 工作台' }
const names = { direct: '左侧 · Codex 直连', platform: '右侧 · JobPilot 工作台' }
const sides = ['direct', 'platform'] as const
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
  return <span className={'swe-change ' + (up !== percent ? 'swe-up' : 'swe-down')} title={percent ? undefined : hint}>
    {text}<Arrow size={13} strokeWidth={2.6} aria-label={hint} />
  </span>
}

function ToolTrace({ outcome, stage, side }: { outcome: Outcome | null; stage: TraceStage; side: Arm }) {
  if (!outcome?.tool_trace) return <div className="swe-wait">报告未提供工具明细</div>
  const rows = traceRows(outcome.tool_trace, stage)
  if (!rows.length) return <div className="swe-wait">本阶段无匹配记录</div>
  return <div className="swe-trace">
    <table aria-label={names[side] + '工具明细'}>
      <thead><tr><th>工具与操作</th><th>独立耗时</th><th>返回大小</th><th>估算 Token</th></tr></thead>
      {rows.map(({ role, call, index, response, tools }) => <tbody key={call + ':' + index}>
        <tr><th scope="rowgroup" colSpan={4}>
          <b>{callLabel(outcome, role, call - 1)} · 调用 {call} · 响应 {index}</b>
          {' · '}{stageLabels[response.stage]} · {isNative(outcome) && '全局间隔 '}{duration(response.elapsed_ms)}
          <span>实际 Token　输入 {number(response.input_tokens)} · 其中缓存 {number(response.cached_input_tokens)}
            {' · '}输出 {number(response.output_tokens)}</span>
          <span>对比阶段 · {responsePhase(response)}</span>
        </th></tr>
        {tools.map((tool, k) => <tr key={k}>
          <td>{toolLabels[tool.kind]} · {statusLabels[tool.status]}
            <span>{tool.stages.map(stage => stageLabels[stage]).join('、')}{tool.actions.length > 0
              && ' · ' + tool.actions.join('、')}</span>
          </td>
          <td title={tool.elapsed_ms == null ? undefined : tool.elapsed_ms + ' ms'}>
            {duration(tool.elapsed_ms ?? undefined)}{tool.timing && <span>{timingLabels[tool.timing]}</span>}
          </td>
          <td>{tool.output_bytes == null ? '—' : <>{number(tool.output_bytes)} B
            <span>{number(tool.output_chars)} 字符</span></>}</td>
          <td>{number(tool.estimated_tokens)}</td>
        </tr>)}
      </tbody>)}
    </table>
  </div>
}

type ComparedCases = ReturnType<typeof compareCases>

function StageDetails({ cases, stage }: { cases: ComparedCases; stage: TraceStage }) {
  return <tr className="swe-detail"><td colSpan={1 + toolFields.length * 2}>
    <div className="swe-detail-scroll" tabIndex={0}>
      {cases.map(item => <div key={item.id + ':' + (item.absent ?? 'both')}>
        <div className="swe-detail-heading">
          <b>{item.id} · {item.title}</b>
        </div>
        <div className="swe-detail-grid">
          {sides.map(side => <div key={side}>
            <b className={side}>{names[side]}{item[side]?.tool_trace && !isJudged(item[side]) && ' · 未判，不计入均值'}</b>
            {item.absent === (side === 'direct' ? 'left' : 'right')
              ? <div className="swe-wait">此轮无同版本题目</div>
              : <ToolTrace outcome={item[side]} stage={stage} side={side} />}
          </div>)}
        </div>
      </div>)}
    </div>
  </td></tr>
}

function Results({ item, outcome, base }: {
  item: SweCase; outcome: Outcome | null; base: Outcome | null
}) {
  if (!outcome) return <div className="swe-wait">待测</div>
  const tokens = (row: Outcome | null) => row?.input_tokens == null || row.output_tokens == null
    ? null : row.input_tokens + row.output_tokens
  return <div>
    <div className="row">
      {outcome.gp && <b>{outcome.gp.model}{outcome.gp.assisted && ' · 辅助'}</b>}
      {outcome.rag_learning && <b className="swe-result">RAG 学习实验</b>}
      <b className={'swe-result ' + outcome.status}>{outcomeLabels[outcome.status]}</b>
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

const metrics = ['工具', '响应', '耗时', '输入', '其中缓存', '命中率', '未缓存', '输出', '总 Token']
const fields = ['tools', 'responses', 'elapsed', 'input', 'cached', 'hitRate', 'uncached', 'output', 'total'] as const
type StageRow = ReturnType<typeof stageComparison>['overall']

function coverage(sample: ReturnType<typeof measuredCases>[Arm]) {
  return sample.results.length + ' / ' + sample.judged + ' 题'
}

function cacheHint(row: StageRow, side: Arm, count: number) {
  const usage = row[side]
  if (usage?.hitRate == null) return undefined
  // 表格是每题均值。先还原同一批题的整数总量，避免用已格式化的均值相除。
  const sum = (mean: number) => number(Math.round(mean * count))
  const rate = (value: number) => (value * 100).toFixed(2) + '%'
  const hint = `${row.label} · ${labels[side]} · 共 ${sum(usage.responses)} 次响应\n`
    + `缓存输入 ${sum(usage.cached)} ÷ 输入 ${sum(usage.input)} ≈ ${rate(usage.hitRate)}`
  const base = row.direct?.hitRate
  if (side === 'direct' || !row.comparable || base == null) return hint
  const diff = (usage.hitRate - base) * 100
  const points = Math.abs(diff) < 0.005 ? '不足 0.01' : Math.abs(diff).toFixed(2)
  return hint + `\n直连 ${rate(base)}，` + (diff === 0 ? '两侧持平'
    : `工作台${diff > 0 ? '高' : '低'} ${points} 个百分点`)
}

function Stages({ cases }: { cases: ComparedCases }) {
  const [full, setFull] = useState(true)
  const { measured, traced, counted, rows, overall } = stageComparison(cases)
  const columns = fields.filter(field => full || (field !== 'input' && field !== 'cached' && field !== 'output'))
  function line(row: StageRow) {
    return <tr key={row.label}>
      <th scope="row">{row.label}</th>
      {sides.map(side => columns.map(field => {
        const read = (arm: Arm) => field === 'tools' ? row.tools[arm] : row[arm]?.[field]
        const value = read(side)
        const count = measured[side].results.length
        const comparable = field === 'tools' ? row.toolsComparable : row.comparable
        const missing = value != null ? undefined
          : field === 'tools' || !count ? '本侧缺少记录'
          : row[side] ? '无输入，无法计算命中率'
          : traced[side].results.length < count ? '无单独响应或缺少明细'
          : row.tools[side] ? '工具出现在组合响应中，未单独报告本项用量' : '本阶段无单独响应'
        const hint = field === 'hitRate' ? cacheHint(row, side, count) : undefined
        return <td key={side + field} className={missing ? 'swe-missing' : undefined}
          title={missing ?? hint} aria-label={hint}>
          <Metric value={value} base={side === 'platform' && comparable ? read('direct') : null}
            time={field === 'elapsed'} percent={field === 'hitRate'} />
        </td>
      }))}
    </tr>
  }
  return <section id="swe-stages" className="panel swe-canvas swe-stages" aria-label="阶段对比">
    <div className="row">
      <h2><Layers size={17} />阶段对比</h2>
      <span className="counter">每题平均</span><span className="counter">{rows.length} 个阶段</span>
      <span className="swe-caption">缓存命中率 = 缓存输入 ÷ 输入 · {hasLearning(cases) ? '学习实验仅列各侧结果' : '绿色 ↑ 表示命中率高于直连，悬停查看计算明细'}</span>
      <div className="swe-grouping" role="group" aria-label="阶段指标">
        <button type="button" aria-pressed={!full} onClick={() => setFull(false)}>核心指标</button>
        <button type="button" aria-pressed={full} onClick={() => setFull(true)}>全部指标</button>
      </div>
    </div>
    {!measured.comparable && !hasLearning(cases) && <div className="swe-coverage">两侧分别统计已判题，仅同题同版且覆盖一致的指标显示差异。</div>}
    <div className="swe-scroll">
      <table aria-label="按阶段比较每题平均工具调用、响应、耗时和 Token 用量">
        <colgroup span={1} />
        {sides.map(side => <colgroup key={side} span={columns.length} />)}
        <thead>
          <tr>
            <th rowSpan={2} scope="col">阶段</th>
            {sides.map(side => <th key={side} colSpan={columns.length} scope="colgroup" className={side}>
              {labels[side]}
            </th>)}
          </tr>
          <tr>{sides.map(side => columns.map(field => <th key={side + field} scope="col">{metrics[fields.indexOf(field)]}</th>))}</tr>
        </thead>
        <tbody>{rows.map(line)}</tbody>
        <tfoot>{line(overall)}</tfoot>
      </table>
    </div>
    <div className="swe-notes">
      单项工具次数包含组合中的调用，组合行显示该组的调用次数。工具次数不可跨行相加，全程按调用去重。每次响应的耗时和 Token 仅归入一个阶段。
      “—”表示无独立响应或缺少记录。按本侧已判题统计覆盖，无法拆分的用量仅保留在全程合计。
      {sides.map(side => <div key={side}>{labels[side]}　阶段记录 {coverage(measured[side])}，工具计数 {coverage(counted[side])}，响应细分 {coverage(traced[side])}</div>)}
      {measured.direct.results.some(isNative) && '直连响应耗时按各线程共用的全局计量更新间隔归属，包含等待时间。'}
    </div>
  </section>
}

function UsageBar({ share }: { share: Value }) {
  return share == null ? null : <span className="swe-usage-bar" aria-hidden="true">
    <i style={{ width: ratio(share, 1) }} />
  </span>
}

function RoleCanvas({ cases }: { cases: ComparedCases }) {
  const rows = roleComparison(cases)
  const learning = hasLearning(cases)
  const measured = measuredCases(cases, 'cache_calls')
  return <section id="swe-roles" className="panel swe-canvas swe-stages swe-roles" aria-label="角色对比">
    <div className="row">
      <h2><Users size={17} />角色对比</h2><span className="counter">按实际调用</span>
      {sides.map(side => <span className="swe-cost" key={side}>{labels[side]} · 缓存调用明细 {coverage(measured[side])}</span>)}
    </div>
    <div className="swe-scroll">
      <table aria-label="按角色比较响应和上下文用量">
        <thead><tr>{['调用方', '调用', '响应', '工具', '最长连续搜读', '响应耗时', '首响未缓存', '命中率', '平均公共前缀', '平均重复字符', '总 Token']
          .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
        <tbody>{rows.map(row => <tr key={row.side + (row.summary ? 'total' : row.label)} className={row.side + (row.summary ? ' swe-role-total' : '')}>
          <th scope="row">{row.summary ? labels[row.side] : row.label}</th>
          <td>{number(row.calls)}</td><td>{number(row.responses)}</td><td>{number(row.tools)}</td>
          <td>{number(row.readStreak)}</td>
          <td>{duration(row.elapsed ?? undefined)}</td><td>{number(row.firstUncached)}</td>
          <td>{row.hitRate == null ? '—' : ratio(row.hitRate, 1)}</td>
          <td>{number(row.prefix == null ? null : Math.round(row.prefix))}</td><td>{number(row.repeated == null ? null : Math.round(row.repeated))}</td>
          <td>{learning ? number(row.total) : <div className="swe-share"><UsageBar share={row.share} />{number(row.total)}</div>}</td>
        </tr>)}</tbody>
      </table>
    </div>
    <div className="swe-notes">
      {sides.map(side => {
        const calls = measured[side].results.flatMap(item => item.cache_calls ?? [])
        const stats = calls.length ? cacheStats(calls) : null
        const native = measured[side].results.some(isNative)
        const warmup = calls.filter(call => call.role === 'warmup')
        const cost = warmup.reduce((sum, call) => sum + call.input_tokens - call.cached_input_tokens, 0)
        return <div key={side} className="swe-call-summary">
          <b>{names[side]}</b><span>累计调用 {stats ? number(calls.length) + ' 次' : '—'}</span>
          <span>平均首响 {stats && !native ? duration(stats.firstMs) : '—'}</span>
          <span>首次命中率 {stats ? ratio(stats.hit, stats.first) : '—'}</span><span>后续命中率 {stats ? ratio(stats.laterHit, stats.later) : '—'}</span>
          {stats && warmup.length > 0 && <span>预热未缓存 {number(cost)} / {number(stats.first + stats.later - stats.hit - stats.laterHit)} Token</span>}
        </div>
      })}
      {measured.direct.results.some(isNative) && '直连各线程的响应耗时按全局计量更新间隔分摊，含等待，无法推算独立首响时延。'}
      各侧按已判题统计，角色明细只列已记录的调用。最长连续搜读按单次调用内连续只做检索或阅读的响应数计算。
      {learning ? '学习实验不与直连标差异。' : '色条表示该角色占本侧总 Token 的比例。'}首响未缓存为各次调用首次响应的未缓存输入之和。预热分母为本侧未缓存输入。公共前缀与重复行按字符计，两者可能重叠。
    </div>
  </section>
}


const toolFields = [
  ['calls', '工具次数'], ['failures', '失败次数'], ['elapsed', '工具耗时'],
  ['bytes', '返回大小'], ['estimate', '估算 Token'],
] as const

function ToolRow({ stage, cases, stats }: {
  stage: TraceStage; cases: ComparedCases; stats: (Record<Arm, ToolMeans> & { comparable: boolean }) | null
}) {
  const [open, setOpen] = useState(false)
  return <>
    <tr>
      <th scope="row">
        <button type="button" className="swe-stage-toggle" aria-expanded={open}
          onClick={() => setOpen(!open)}><ChevronDown size={14} />{traceLabels[stage]}</button>
      </th>
      {stats ? sides.map(side => toolFields.map(([key]) => {
        const { value, observed, total } = stats[side][key]
        const left = stats.direct[key]
        const comparable = side === 'platform' && stats.comparable && observed === total && left.observed === left.total
        return <td key={side + key}>
          <Metric value={value} base={comparable ? left.value : null} time={key === 'elapsed'} />
          {key === 'bytes' && value != null && ' B'}
          {observed < total && <small title="有记录的工具次数 / 工具总次数"> ({observed}/{total})</small>}
        </td>
      })) : <td className="swe-empty" colSpan={2 * toolFields.length}>
        {stage === 'mixed' ? '展开查看同一响应中的所有工具，已计入各分类' : '展开查看未调用工具的响应'}
      </td>}
    </tr>
    {open && <StageDetails cases={cases} stage={stage} />}
  </>
}

function ToolCanvas({ cases, entries }: { entries: GpEntry[]; cases: ComparedCases }) {
  const [group, setGroup] = useState<'group' | 'stage' | 'kind' | 'action'>('group')
  const { traced, summary } = toolComparison(cases)
  const turns = cases.flatMap(item => sides.flatMap(side => item[side]?.tool_trace ?? []))
  const hasTrace = turns.length > 0
  const tools = turns.flatMap(turn => turn.responses.flatMap(response => response.tools))
  const operations = new Set(tools.flatMap(toolSubtypes))
  const filters = group === 'group' ? groupKeys : group === 'action' ? subtypeKeys.filter(key => operations.has(key))
    : group === 'kind' ? toolKinds.filter(kind => tools.some(tool => tool.kind === kind)) : toolStages
  return <section id="swe-tools" className="panel swe-canvas swe-stages swe-tools" aria-label="工具对比">
    <div className="row">
      <h2><Wrench size={17} />工具对比</h2>
      {entries.length ? <span className="counter">GP · 实际调用</span> : <>
        <span className="counter">每题平均</span>
        {sides.map(side => <span key={side} className="counter">{labels[side]} · 明细 {coverage(traced[side])}</span>)}
      </>}
      {hasTrace && <>
        <span className="swe-cost">点击行名展开工具明细</span>
        <div className="swe-grouping" role="group" aria-label="工具分组">
          <button type="button" aria-pressed={group === 'group'} onClick={() => setGroup('group')}>按分类</button>
          <button type="button" aria-pressed={group === 'stage'} onClick={() => setGroup('stage')}>按阶段</button>
          <button type="button" aria-pressed={group === 'kind'} onClick={() => setGroup('kind')}>按工具类型</button>
          <button type="button" aria-pressed={group === 'action'} onClick={() => setGroup('action')}>按操作</button>
        </div>
      </>}
    </div>
    {!!entries.length && <>
      <GpTools entries={entries} />
      <div className="swe-notes">缺少工具操作明细时按阶段列出调用数，独立耗时与失败数不推算。</div>
    </>}
    {hasTrace ? <>
      {group === 'action' && tools.some(tool => !tool.subtypes) && <div className="swe-coverage">
        部分工具没有细分标签，仅按已有操作识别，无法确认的标为未细分。
      </div>}
      <div className="swe-scroll">
        <table aria-label="按工具比较每题平均调用、失败、耗时和返回量">
          <colgroup span={1} />
          {sides.map(side => <colgroup key={side} span={toolFields.length} />)}
          <thead>
            <tr>
              <th rowSpan={2} scope="col">{group === 'group' ? '工具类别' : group === 'action' ? '操作' : group === 'kind' ? '工具类型' : '阶段'}</th>
              {sides.map(side => <th key={side} className={side} scope="colgroup" colSpan={toolFields.length}>
                {names[side]}
              </th>)}
            </tr>
            <tr>{sides.map(side => toolFields.map(([key, label]) =>
              <th key={side + key} scope="col">{label}</th>))}</tr>
          </thead>
          <tbody>{filters.map(stage => <ToolRow key={stage} stage={stage} cases={cases} stats={summary(stage)} />)}</tbody>
          <tfoot><ToolRow stage="total" cases={cases} stats={summary('total')} /></tfoot>
        </table>
      </div>
      <div className="swe-notes">
        各侧仅统计有工具明细的已判题，{hasLearning(cases) ? '学习实验不与直连标升降。' : '覆盖的题目和版本一致才标升降。'}一次工具调用可涉及多个阶段或操作，全程只计一次。展开后只列匹配工具，实测 Token 属于整次响应。
        <br />工具耗时为各次独立耗时之和，可能并行。返回大小按 UTF-8 字节计，估算 Token 不计入实测。括号为已记录次数 / 工具次数，部分缺测只汇总已知值，不标升降。文件修改未返回文本时，大小与估算值显示“—”。
      </div>
    </> : entries.length ? null : <div className="swe-notes">所选报告未提供工具明细，无法比较独立耗时和返回量。</div>}
  </section>
}

type ComparisonProps = {
  reports: SweReport[]
  picks: Picks
  setPicks: (value: Partial<Picks>) => void
}

function gpData(report: SweReport | undefined, side: Arm) {
  return report?.cases[0][side]?.gp
}

function ragLabel(report?: SweReport) {
  if (hasLearning(report?.cases)) return 'RAG 学习实验'
  const calls = report?.cases.flatMap(row => row.platform ? [row.platform.rag_assist] : []) ?? []
  const enabled = calls.filter(row => row?.version)
  if (enabled.length) return enabled.length === calls.length ? 'RAG 已开启' : '部分题确认开启 RAG'
  return calls.length && calls.every(row => row?.status === 'off') ? 'RAG 未开启' : ''
}

function Picker({ side, selected, reports, onChange, single }: {
  single?: boolean
  side: Arm; selected: string; reports: SweReport[]; onChange: (id: string) => void
}) {
  const available = reports.filter(report => hasResults(report, side))
  const current = available.find(item => item.id === selected)
  const label = (item: SweReport) => {
    const data = gpData(item, side)
    const rag = side === 'platform' ? ragLabel(item) : ''
    return dateLabel(item) + ' · ' + (data ? data.model + (data.assisted ? ' · 规则辅助' : '') + ' · ' + item.id.slice(4)
      : (rag ? rag + ' · ' : '') + item.id)
  }
  return <div className="swe-picker">
    <h2>{labels[side]}</h2>
    <select aria-label={side === 'direct' ? '左侧评测记录' : '右侧评测记录'}
      className={side === 'platform' && hasLearning(current?.cases) ? 'swe-learning' : undefined}
      value={selected} title={current && label(current)} disabled={!available.length}
      onChange={event => onChange(event.target.value)}>
      {single ? <option value="">仅查看工作台</option> : !available.length && <option value="">暂无记录</option>}
      {available.map(item => {
        const tested = item.cases.filter(row => row[side]).length
        const coverage = tested === item.cases.length ? '' : ' · 已测 ' + tested + '/' + item.cases.length
        return <option key={item.id} value={item.id}>{label(item)}{coverage}</option>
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

const canvases = [
  ['overview', '评测总览', LayoutGrid], ['stages', '阶段对比', Layers],
  ['assist', 'Gemma 辅助', Sparkles], ['rag', 'RAG 辅助', BookOpen],
  ['tools', '工具对比', Wrench], ['roles', '角色对比', Users], ['cases', '逐题验收', CircleCheck],
] as const

function CanvasNav() {
  const ref = useRef<HTMLElement>(null)
  const target = useRef<string | null>(null)
  const [active, setActive] = useState<string>('overview')
  useEffect(() => {
    const nav = ref.current
    const root = nav?.closest?.('main')
    if (!root || !nav) return
    const track = () => {
      const top = nav.getBoundingClientRect().bottom + 8
      const visible = canvases.filter(([id]) => (document.getElementById('swe-' + id)?.getBoundingClientRect().top ?? Infinity) <= top)
      const atEnd = root.scrollTop + root.clientHeight >= root.scrollHeight - 2
      const requested = target.current
      target.current = null
      setActive(atEnd ? requested ?? 'cases' : visible.at(-1)?.[0] ?? 'overview')
    }
    root.addEventListener('scroll', track)
    return () => root.removeEventListener('scroll', track)
  }, [])
  return <nav className="swe-nav" ref={ref} aria-label="评测分区">
    {canvases.map(([id, name, Icon]) => <button type="button" key={id}
      aria-current={active === id ? 'location' : undefined} aria-controls={'swe-' + id}
      onClick={() => {
        target.current = id
        setActive(id)
        document.getElementById('swe-' + id)?.scrollIntoView({ block: 'start' })
      }}>
      <Icon size={16} />{name}</button>)}
    <button type="button" className="swe-help" onClick={() => document.querySelector<HTMLDialogElement>('#swe-guide')?.showModal()}>
      <Info size={15} />统计口径</button>
    <dialog id="swe-guide">
      <form method="dialog" className="row"><h2>统计口径</h2><button aria-label="关闭"><X size={18} /></button></form>
      <p>总览汇总各侧所选轮次，解决率只计已判任务。同题同版本且均已判分才比较差异。缓存属于输入，总 Token 为输入与输出之和。</p>
      <p>Gemma 辅助按所选工作台轮次的实际请求统计，含受阻和执行异常题。成功率仅表示调用成功，离线检索质量见 Gemma 评测。精简估算不并入主模型用量。</p>
      <p>JP 工作台实际策略下，--rag 使用冻结知识，另加 --rag-learning 进入独立的学习实验。学习实验不与普通组计算差异。每次最多命中一条。送达与开发角色自报采纳分别计数。注入估算 Token 不重复计入总用量。</p>
      <p>阶段和工具均值按各侧有记录的已判题计算，指标覆盖的题目和版本一致才比较。一次响应仅归一行。仅含检索和阅读的归入检索与阅读，多类操作中含测试或检查的归入组合验证，其余多类操作归入其他组合。</p>
      <p>耗时按连续用量更新的间隔统计，可能包含上次工具执行时间。全程含未分配耗时。工具独立计时，返回 Token 为估算值，不加入实际用量。</p>
      <p>GP 按角色阶段统计，每条阶段记录代表一次调用。辅助轮次及评测材料不同的题不计算差异。</p>
    </dialog>
  </nav>
}

function overviewStats(items: (Outcome | null)[]) {
  const summary = summarize(items)
  const results = items.filter((row): row is Outcome => row !== null)
  const gp = results[0]?.gp
  const stats = gp?.phases.length ? gpTotals(gp.phases) : null
  const complete = results.length && results.every(row => row.stages?.length)
  const stages = results.flatMap(row => row.stages ?? [])
  const input = stats ? stats.input : stages.reduce((v, s) => v + s.input_tokens, 0)
  const cached = stats?.cached ?? (complete ? stages.reduce((v, s) => v + s.cached_input_tokens, 0) : null)
  return {
    ...summary,
    rate: summary.judged ? summary.resolved / summary.judged : null,
    uncached: cached != null && input != null ? input - cached : null,
    hit: cached != null && input ? cached / input : null,
    calls: stats ? stats.calls : results.length && results.every(row => row.cache_calls || row.tool_trace)
      ? results.reduce((v, r) => v + (r.cache_calls?.length ?? r.tool_trace?.length ?? 0), 0) : null,
    responses: stats ? stats.responses : complete ? stages.reduce((v, r) => v + r.responses, 0) : null,
    tools: stats ? stats.tools : results.length && results.every(row => row.tool_counts)
      ? results.reduce((v, r) => v + (r.tool_counts?.total ?? 0), 0) : null,
  }
}

const overviewLabels = {
  rate: '解决率', elapsed: '总耗时', tokens: '总 Token', uncached: '未缓存输入',
  hit: '缓存命中率', calls: '模型调用', responses: '模型响应', tools: '工具调用',
}
type OverviewKey = keyof typeof overviewLabels
const overviewKeys = Object.keys(overviewLabels) as OverviewKey[]
const isRate = (field: OverviewKey) => field === 'rate' || field === 'hit'

function Overview({ left, right, comparable }: { left?: SweReport; right?: SweReport; comparable: boolean }) {
  const data = {
    direct: overviewStats(left?.cases.map(c => c.direct) ?? []),
    platform: overviewStats(right?.cases.map(c => c.platform) ?? []),
  }
  const platform = gpData(right, 'platform')
  const rag = ragLabel(right)
  const models = [gpData(left, 'direct')?.model ?? left?.model, platform?.model ?? right?.model]
  const single = !left && !!platform
  function delta(field: OverviewKey) {
    const a = data.direct[field], b = data.platform[field]
    if (!comparable || a == null || b == null) return '—'
    if (field === 'elapsed' || field === 'tokens' || field === 'uncached') return <Delta before={a} after={b} time={field === 'elapsed'} />
    if (a === b) return '持平'
    const sign = a < b ? '+' : '−'
    const diff = Math.abs(b - a)
    return <span className={'swe-delta ' + ((a < b) === isRate(field) ? 'swe-down' : 'swe-up')}>
      {sign}{isRate(field) ? (diff * 100).toFixed(1) + ' 个百分点' : number(diff)}
    </span>
  }
  return <section className="panel swe-canvas swe-stages swe-overview" id="swe-overview" aria-label="评测总览">
    <div className="row">
      <h2><ChartColumn size={17} />评测总览</h2>
      <span className="counter">{comparable ? '同版本 ' + data.direct.total + ' 题' : '仅展示各侧结果'}</span>
      <span className="swe-cost">{[...new Set(models.filter(Boolean))].join(' / ')}</span>
      {platform?.assisted && <span className="swe-result">辅助评测</span>}
      {rag && <span className="swe-result">{rag}</span>}
      <span className="swe-caption">{single ? '仅查看工作台' : comparable
        ? '工作台相对 Codex 直连 · 比率差异按百分点计算' : '仅同题同版且均已判分的可比轮次计算差异'}</span>
    </div>
    <div className="swe-scroll"><table aria-label="评测结果与用量">
      <thead><tr><th>评测对象</th>{overviewKeys.map(k => <th key={k}>{overviewLabels[k]}</th>)}</tr></thead>
      <tbody>{sides.map(side => single && side === 'direct' ? null : <tr key={side} className={side}>
        <th scope="row">{labels[side]}<small>已解决 {data[side].resolved} / {data[side].total}</small></th>
        {overviewKeys.map(k => {
          const value = data[side][k], a = data.direct[k], b = data.platform[k]
          const max = isRate(k) ? 1 : Math.max(a ?? 0, b ?? 0)
          return <td key={k}>
            {value == null ? '—' : isRate(k) ? ratio(value, 1) : k === 'elapsed' ? duration(value) : number(value)}
            {comparable && a != null && b != null && value != null && max > 0 && <UsageBar share={value / max} />}
          </td>
        })}
      </tr>)}</tbody>
      {!single && <tfoot><tr><th scope="row">工作台差异</th>{overviewKeys.map(k => <td key={k}>{delta(k)}</td>)}</tr></tfoot>}
    </table></div>
    {platform && <GpDiagnosis data={platform} />}
    {hasLearning(right?.cases) ? <div className="swe-notes">
      RAG 学习实验题号　{right?.cases.filter(row => row.platform?.rag_learning).map(row => row.id).join('、')}。
      {right?.cases.some(row => row.platform && !row.platform.rag_learning) && '右侧含多种策略，汇总仅代表整轮。'}
      各侧保留本轮统计，整轮和逐题均不与直连计算差异。
    </div> : right?.cases.some(row => row.platform?.rag_assist?.version) && <div className="swe-notes">
      右侧包含开启 RAG 的实验条件。与直连或其他策略的差异反映整体表现，不能单独归因于 RAG。
    </div>}
    {sides.map(side => {
      if (single && side === 'direct') return null
      const t = data[side]
      return t.resolved === t.total && t.total > 0 ? null : <div key={side} className="swe-notes">
        {t.total ? labels[side] + '　未解决 ' + (t.judged - t.resolved) + '　受阻 ' + t.blocked + '　执行异常 ' + t.errors + '　待测 ' + t.pending
          : '暂无' + labels[side] + '评测记录'}
      </div>
    })}
  </section>
}


function Comparison({ reports, picks, setPicks }: ComparisonProps) {
  const left = reports.find(item => item.id === picks.left)
  const right = reports.find(item => item.id === picks.right)
  const entries: GpEntry[] = sides.flatMap(side => {
    const report = side === 'direct' ? left : right
    const data = gpData(report, side)
    return data && report ? [{ data, side, label: report.cases[0].id + ' · ' + data.model }] : []
  })
  const cases = compareCases(left, right)
  const paired = new Set<SweCase>(pairedCases(cases))
  const sameSet = cases.every(item => !item.absent)
  const columns = {
    direct: { report: left, key: 'left' },
    platform: { report: right, key: 'right' },
  } as const
  const single = !left && !!gpData(right, 'platform')
  const comparable = sameSet && paired.size === cases.length && paired.size > 0
  return <section className="swe-comparison" aria-label="评测对比">
    <div className="swe-sticky">
      <div className="swe-toolbar">
        <Picker side="direct" single={!!gpData(right, 'platform')} selected={picks.left} reports={reports} onChange={left => setPicks({ left })} />
        <Picker side="platform" selected={picks.right} reports={reports} onChange={right => setPicks({ right })} />
      </div>
      <CanvasNav />
    </div>
    <Overview left={left} right={right} comparable={comparable} />
    {entries.length === 1 && left && right && <div className="swe-notes gp-mixed">
      GP 与 JP 使用不同的计量口径。下方阶段与角色仅列 GP 记录，两侧结果可在逐题验收核对。
    </div>}
    {entries.length ? <GpUsage entries={entries} /> : <Stages cases={cases} />}
    <SweAssist report={right} />
    <SweRag key={right?.id} report={right} />
    <ToolCanvas key={picks.left + ':' + picks.right} cases={cases} entries={entries} />
    {entries.length ? <GpUsage entries={entries} byRole /> : <RoleCanvas cases={cases} />}
    <div className="panel swe-canvas" id="swe-cases">
      <div className="row"><h2><CircleCheck size={17} />逐题验收</h2><span className="counter">{cases.length} 题</span></div>
      <section className="swe-grid" aria-label="逐题验收">
        {cases.map(item => <article key={item.id + ':' + (item.absent ?? 'both')} className={single ? 'swe-columns gp-single' : 'swe-columns'}>
          <div>
            <div className="row"><span className="counter">{item.id}</span><b>{item.title}</b></div>
            <details>
              <summary>查看需求与版本 <ChevronDown size={14} /></summary>
              <p>{item.requirement}</p>
              <p>起点 <code>{item.base}</code><br />{item.materials ? '参考补丁' : '参考'} <code>{item.reference}</code>
                {item.materials && <><br />评测材料 <code>{item.materials}</code></>}</p>
            </details>
          </div>
          {sides.map(side => single && side === 'direct' ? null : item.absent === columns[side].key
            ? <div className="swe-wait" key={side}>此轮无同版本题目</div>
            : <Results key={side + ':' + columns[side].report?.id} item={item} outcome={item[side]}
              base={side === 'platform' && paired.has(item) ? item.direct : null} />)}
        </article>)}
      </section>
      <div className="swe-notes">
        修复用例需从失败转为通过，回归用例需保持通过。两组全部通过才算解决。
        已判解决率仅统计已解决和未解决的任务。受阻、异常及待测单列，覆盖不全时请逐题核对。
        累计耗时与 Token 统计各侧已返回的记录，缺少数据用「—」表示。
      </div>
    </div>
  </section>
}

export default function SwePanel({ daily }: { daily: boolean }) {
  const { data, failed, loading, refresh } = useTaskRead(readSwe, 0, '', daily)
  const [selection, setSelection] = useState(readPicks)
  const [storageFailed, setStorageFailed] = useState(false)
  const reports = data?.reports ?? []
  const picks = resolvePicks(reports, selection)
  const latest = reports.find(report => /^gemma/i.test(gpData(report, 'platform')?.model ?? ''))
  const missing = !!(picks && selection && (
    (selection.left && selection.left !== picks.left) || (selection.right && selection.right !== picks.right)
  ))
  function select(next: Partial<Picks>) {
    if (!picks) return
    const value = {
      left: next.left ?? (selection?.left ?? picks.left),
      right: next.right ?? (selection?.right || picks.right),
    }
    setSelection(value)
    setStorageFailed(!savePicks(value))
  }
  useEffect(() => {
    const previous = document.title
    document.title = daily ? '日常开发 · 代码评测 · JobPilot' : '代码评测 · JobPilot'
    return () => { document.title = previous }
  }, [daily])
  const heading = <div className="row">
    <h1>代码评测</h1>
    <nav className="swe-views" aria-label="代码评测视图">
      <a href="#swe" aria-current={!daily ? 'page' : undefined}>自建 SWE</a>
      <a href="#swe-daily" aria-current={daily ? 'page' : undefined}>日常开发</a>
    </nav>
  </div>
  if (daily) return <DailyPanel heading={heading} />
  return <main className="swe" aria-label="代码评测">
    <div className="summary">
      {heading}
      <div className="row">
        {latest && <button type="button" className="outline" disabled={loading}
          onClick={() => select({ left: gpBaseline(reports, latest), right: latest.id })}>最新 Gemma</button>}
        <button className="outline" disabled={loading} onClick={refresh}><RefreshCw size={14} />刷新报告</button>
      </div>
    </div>
    <div className="row swe-meta">
      <span>JobPilot 中文开发任务 · 非官方 SWE-bench 成绩</span>
    </div>
    {data?.latestOnly && <div className="notice" role="alert">历史记录读取失败，当前仅显示最新报告。</div>}
    {!!data?.skipped && <div className="notice" role="status">另有 {data.skipped} 份记录未载入。</div>}
    {missing && <div className="notice" role="status">已选记录暂不可用，缺失的一侧暂时显示可用轮次。</div>}
    {storageFailed && <div className="notice" role="alert">浏览器无法保存选择，刷新网页后可能无法恢复。</div>}
    {failed && <div className="notice" role="alert">报告读取失败，请检查本机评测文件。{picks && '下方保留上次读取的报告。'}</div>}
    {picks ? <Comparison reports={reports} picks={picks} setPicks={select} /> : !failed && <section className="panel swe-blank" role="status">
      {loading ? '正在读取代码评测报告…' : data?.skipped ? '没有可读取的报告，请检查本机评测文件。' : '暂无代码评测报告。此页面只读取本机结果，刷新不会启动评测。'}
    </section>}
  </main>
}
