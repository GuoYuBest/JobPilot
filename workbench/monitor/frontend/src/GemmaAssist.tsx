import { Fragment, useRef, useState } from 'react'
import { ChartColumn, ChevronRight, Clock, Info, Target, X } from 'lucide-react'
import { ratio } from './evaluation'
import { duration, formatCount } from './labels'
import { assistHistory, datasets, qualityMetrics, specialMetrics, type AssistGroup, type AssistRun, type Fraction } from './gemma-assist'
import { demoGroups } from './gemma-demo'
import { methods, type Method, type CompareRun } from './gemma-compare'
import { GemmaCases } from './GemmaCases'

const names = { static: '静态检索', gemma: 'Gemma 辅助', codex: 'Codex 直连' }
const metrics = { pass: '通过率', ...qualityMetrics, mrr: 'MRR' }
type Key = AssistGroup['key']
type Measure = Fraction | number | undefined

export function AssistControls({ demo, change }: { demo: boolean; change: (demo: boolean) => void }) {
  const guide = useRef<HTMLDialogElement>(null)
  return <>
    <div className="ga-switch" role="group" aria-label="辅助报告来源">
      <button aria-pressed={!demo} onClick={() => change(false)}>本轮实测</button>
      <button aria-pressed={demo} onClick={() => change(true)}>模拟对照</button>
    </div>
    <button className="outline" onClick={() => guide.current?.showModal()}><Info size={15} />指标说明</button>
    <dialog ref={guide} className="ga-guide" aria-label="辅助测试集指标说明">
      <form method="dialog" className="row"><strong>辅助测试集指标说明</strong><button aria-label="关闭"><X size={18} /></button></form>
      <p>通过率按整项要求计。完全正确率只看选择集合。A、B、D、E 统计主定义，C 统计文件，F 统计交接补选。</p>
      <p>精确率为命中数占选出数的比例，召回率为命中数占应命中数的比例，F1 是两者的调和平均值。</p>
      <p>Recall@5 与 Rerank Recall@5 分别统计初排和重排前五位的目标召回率。MRR 为有目标评分项的首个命中排名倒数均值。</p>
      <p>C、F 不评排名。三路对照按补选集合统计 F 的精确率、召回率和 F1，旧单路缺少这些记录。直连自主搜索未记录初排。专项只计进入相应环节的样本，悬停可查看计数。C 的字符缩减不能换算为实际 Token 收益。</p>
      <p>只对照题库、版本、快照与计分项一致的三方报告，按显示值比较。红色表示数值较高，绿色表示较低，灰色数字表示持平。耗时、失败数和用量同样按数值比较。缺报的 Token 不作比较。</p>
      <p>用量和平均耗时按全部尝试项统计，含不计分项。共享调用只计一次。下方历史报告使用独立题库及原有标优规则，成绩不计入辅助卷。</p>
    </dialog>
  </>
}

function Label({ method }: { method: Method }) {
  return <span className="ga-label">{names[method]}{method === 'codex' && <span>基准</span>}</span>
}

function compare(value: number, base?: number) {
  if (base === undefined) return {}
  const [state, text] = value > base ? ['higher', '高于直连'] : value < base ? ['lower', '低于直连'] : ['equal', '与直连持平']
  return { 'data-compare': state, 'aria-description': text }
}

function asNumber(value: Measure) {
  return typeof value === 'number' ? value : value?.total ? value.hits / value.total : undefined
}

function Rate({ value, base, bar = false, pass = false }: { value: Measure; base?: Measure; bar?: boolean; pass?: boolean }) {
  const n = asNumber(value)
  if (n === undefined) return <span className="ga-missing" title="未测、缺少完整记录或不适用">—</span>
  const count = typeof value === 'object' ? formatCount(value.hits) + ' / ' + formatCount(value.total) : ''
  const rate = typeof value === 'object' ? ratio(value.hits, value.total) : ratio(n, 1)
  const ref = asNumber(base)
  const comparison = compare(parseFloat(rate), ref === undefined ? undefined :
    parseFloat(typeof base === 'object' ? ratio(base.hits, base.total) : ratio(ref, 1)))
  return <span className={bar ? 'ga-meter' : 'ga-rate'} {...comparison}
    title={[count, comparison['aria-description']].filter(Boolean).join(' · ')}>
    {bar && <span className="ga-track"><i style={{ width: rate }} /></span>}
    {pass && <i style={{ width: ratio(n * .8, 1) }} />}
    <span>{rate}</span>
    {bar && <small>{count}</small>}
  </span>
}

function read(group: AssistGroup | undefined, key: string): Measure {
  if (!group) return
  if (key === 'pass') return { hits: group.passed, total: group.cases }
  return key === 'mrr' ? group.mrr : group.metrics[key]
}

type Group = AssistGroup & { attempted_items?: number }
type Totals = Omit<Group, 'key' | 'metrics' | 'mrr'>
function total(groups: Group[]): Totals {
  const sum = (field: keyof Required<Totals>) => groups.reduce((n, g) => n + (g[field] ?? g.cases), 0)
  return {
    cases: sum('cases'), attempted_items: sum('attempted_items'), passed: sum('passed'), elapsed_ms: sum('elapsed_ms'), known_tokens: sum('known_tokens'),
    calls: sum('calls'), failures: sum('failures'), usage_reports: sum('usage_reports'),
  }
}

function elapsed(ms: number) {
  return parseFloat(duration(ms)) * (ms >= 1000 ? 1000 : 1)
}

function average(item: Totals) {
  return item.elapsed_ms / (item.attempted_items ?? item.cases)
}

function Cost({ item, base }: { item?: Totals; base?: Totals }) {
  if (!item) return <td className="ga-missing">—</td>
  const missing = item.calls - item.usage_reports
  const known = !item.calls || item.usage_reports > 0
  const tokens = !missing && base?.usage_reports === base?.calls ? base?.known_tokens : undefined
  return <td>
    <span {...compare(elapsed(item.elapsed_ms), base && elapsed(base.elapsed_ms))}>{duration(item.elapsed_ms)}</span>
    <span {...compare(item.calls, base?.calls)}>{formatCount(item.calls)} 次</span>
    <span {...compare(item.failures, base?.failures)}>{formatCount(item.failures)} 失败</span>
    <span {...compare(item.known_tokens, tokens)}>{known ? formatCount(item.known_tokens) : '—'} Token</span>
    <small>平均 <span {...compare(elapsed(average(item)), base && elapsed(average(base)))}>{duration(average(item))}</span>
     　·　缺报 <span {...compare(missing, base && base.calls - base.usage_reports)}>{missing}</span> 次</small>
  </td>
}

function Dataset({ id }: { id: Key }) {
  return <><span className="ga-key">{id}</span> {datasets[id]}</>
}

type Props = { runs: AssistRun[]; comparisons: CompareRun[]; demo: boolean; unavailable: boolean }
type Archive = AssistRun | CompareRun

function sameScope(a: CompareRun, b: CompareRun) {
  return a.head === b.head && a.bank_sha256 === b.bank_sha256 && a.snapshot === b.snapshot
    && a.split === b.split && a.excluded.join() === b.excluded.join()
    && a.details.length === b.details.length && a.details.every((r, i) =>
      r.id === b.details[i].id && r.role === b.details[i].role)
}

function optionLabel(run: Archive) {
  const scope = 'methods' in run ? '对照' : run.split === 'diagnostic' ? '原卷' : '留出'
  const count = total('methods' in run ? run.methods.gemma : run.groups).cases
  const date = new Date(run.timestamp).toLocaleString('zh-CN', { hour12: false })
  return scope + ' ' + count + ' 项 · ' + date + ' · ' + run.id.slice(-10)
}

function Overview({ method, model, item, base }: { method: Method; model?: string; item?: Totals; base?: Totals }) {
  const complete = item && item.calls === item.usage_reports
  return <section className={'panel ga-card ga-' + method}>
    <div className="row"><Label method={method} /><span>{model}</span></div>
    {item ? <>
      <div className="ga-score">
        <Rate value={{ hits: item.passed, total: item.cases }} base={base && { hits: base.passed, total: base.cases }} />
        <span>通过 {item.passed} / {item.cases}</span>
      </div>
      <div className="row ga-usage">
        <span>模型调用 <b {...compare(item.calls, base?.calls)}>{formatCount(item.calls)}</b></span>
        <span>失败 <b {...compare(item.failures, base?.failures)}>{item.failures}</b></span>
        <span>已知 Token <b {...compare(item.known_tokens, complete && base?.usage_reports === base?.calls ? base?.known_tokens : undefined)}>
          {complete || item.usage_reports ? formatCount(item.known_tokens) : '—'}</b></span>
        {!complete && <span>缺报 {item.calls - item.usage_reports} 次</span>}
      </div>
    </> : <p>暂无可用的实测数据</p>}
  </section>
}

export function GemmaAssist({ runs, comparisons, demo, unavailable }: Props) {
  const [selected, choose] = useState<Partial<Record<Method, string>>>({})
  const [rounds, setRounds] = useState({ static: 1, gemma: 2, codex: 1 })
  const [expanded, expand] = useState<Key[] | undefined>()
  const [costs, showCosts] = useState(false)
  const [compact, setCompact] = useState(false)
  const targets = useRef<Partial<Record<Key, HTMLTableRowElement | null>>>({})
  const { all: history, paired, latest } = assistHistory(comparisons, runs)
  const columns = methods.map(method => {
    const options = method === 'gemma' ? history : paired
    const id = selected[method] ?? (options.length ? latest?.id : undefined)
    const run = options.find(r => r.id === id)
    const archive = !demo && run && 'methods' in run ? run : undefined
    const data = demo ? demoGroups(method, rounds[method]) : archive?.methods[method]
      ?? (run && 'groups' in run ? run.groups : undefined)
    const model = demo || !run ? undefined : method === 'static' ? '无模型调用'
      : 'model' in run ? run.model : method === 'gemma' ? run.gemma : run.codex + ' · ' + run.effort
    return { method, id, options, run, archive, data, model, totals: data && total(data) }
  })
  const [, gemma, direct] = columns
  const active = columns.filter(c => c.data)
  const archives = columns.flatMap(c => c.archive ? [c.archive] : [])
  const aligned = archives.every(r => sameScope(r, archives[0]))
  const mixed = !aligned || (!!archives.length && archives.length !== active.length)
  const missing = columns.filter(c => !demo && c.id && !c.run)
  const comparable = (column: typeof columns[number]) => column !== direct && (demo ||
    !!(column.archive && direct.archive && sameScope(column.archive, direct.archive)))
  const group = (column: typeof columns[number], key: Key) => column.data?.find(g => g.key === key)
  const keys = (Object.keys(datasets) as Key[]).filter(key => columns.some(c => group(c, key)))
  const expandable = keys.filter(k => Object.keys(specialMetrics[k]).length > 1)
  const opened = expanded ?? (archives.length ? expandable : [])
  const all = expandable.every(k => opened.includes(k))
  const first = (active.find(c => c.archive) ?? active[0])?.totals
  const run = gemma.run
  const labels = compact ? { pass: metrics.pass } : metrics

  function log({ method, id, run, options }: typeof columns[number]) {
    if (demo) return <select aria-label={names[method] + '模拟检索日志'} value={rounds[method]}
      onChange={e => setRounds({ ...rounds, [method]: Number(e.currentTarget.value) })}>
      {[1, 2].map(n => <option key={n} value={n}>模拟检索日志 · 第 {n} 轮</option>)}
    </select>
    return <select aria-label={method === 'gemma' ? '辅助测试集评测轮次' : names[method] + '评测轮次'}
      value={id ?? ''} title={id} disabled={!options.length}
      onChange={e => choose({ ...selected, [method]: e.currentTarget.value })}>
      {!run && <option value={id ?? ''} disabled>{id ? '暂不可读 · ' + id.slice(-10) : '暂无同题检索日志'}</option>}
      {options.map(r => <option key={r.id} value={r.id}>{optionLabel(r)}</option>)}
    </select>
  }

  if (!first) return <section className="panel ga-empty" role="status">
    {missing.length ? <>所选辅助测试集轮次暂不可读，请重新选择。{columns.map(c =>
      (c.id || c.options.length > 0) && <label key={c.method}>{names[c.method]}{log(c)}</label>)}</>
      : unavailable ? '辅助测试集报告暂不可读。' : '暂无可用的辅助测试集实测报告。'}
  </section>

  function jump(key: Key) {
    if (!opened.includes(key)) expand([...opened, key])
    targets.current[key]?.scrollIntoView({ block: 'center', behavior: 'smooth' })
  }
  const headers = methods.map(method => <th scope="col" key={method}><Label method={method} /></th>)
  return <>
    {!!missing.length && <div role="status" className="notice">所选{missing.map(c => names[c.method]).join('、')}轮次暂不可读，请重新选择。</div>}
    {mixed && <div className="notice" role="status">所选报告的来源、版本、快照或评分范围不同。仅与直连可比的列标色。旧单路报告没有逐题明细。</div>}
    <div className="ga ga-cards">{columns.map(c => <Overview key={c.method} method={c.method}
      item={c.totals} model={c.model} base={comparable(c) ? direct.totals : undefined} />)}</div>
    <section className="panel ga">
      <div className="panel-bar">
        <div className="row"><h2><ChartColumn />通用指标</h2>
          <span>{keys.length} 个测试集 · {mixed ? '按各列所选轮次统计' : first.cases + ' 个评分项'}</span></div>
        <div className="ga-switch">{[false, true].map(short => <button key={String(short)}
          aria-pressed={compact === short} onClick={() => setCompact(short)}>{short ? '仅看通过率' : '全部指标'}</button>)}</div>
      </div>
      <div className="ga-legend">
        <b>对比基准　Codex 直连</b><span data-compare="higher">高于直连</span><span data-compare="lower">低于直连</span>
        <span data-compare="equal">与直连持平</span><span>—　无数据或不适用</span>
        <small>{demo || columns.some(comparable) ? '颜色仅表示数值高低，耗时与 Token 也按同一规则标注。' : '本轮缺少同题直连基准，实测值不标色。'}</small>
      </div>
      <div className="ga-scroll"><table className={'ga-general' + (compact ? ' ga-short' : '')} aria-label="辅助测试集通用指标">
        <thead><tr><th rowSpan={2} scope="col">测试集<small>编号 / 名称</small></th>
          {columns.map(c => <th scope="colgroup" key={c.method} colSpan={compact ? 1 : 8}><div className="row"><Label method={c.method} />{log(c)}</div></th>)}
        </tr><tr>{methods.map(m => Object.entries(labels).map(([k, label]) =>
          <th key={m + k} scope="col">{k === 'exact' ? <>完全<br />正确率</> : k === 'initial5' ? <>Recall<br />@5</> :
            k === 'final5' ? <>Rerank<br />Recall@5</> : label}</th>))}</tr></thead>
        <tbody>{keys.map(key => <tr key={key}>
          <th scope="row"><button onClick={() => jump(key)}><Dataset id={key} /></button></th>
          {columns.map(c => Object.keys(labels).map(k =>
            <td key={c.method + k}><Rate pass={!compact && k === 'pass'} bar={compact} value={read(group(c, key), k)} base={comparable(c) ? read(group(direct, key), k) : undefined} /></td>))}
        </tr>)}</tbody>
        <tfoot><tr><th>全卷通过率</th>{columns.map(c => <td key={c.method} colSpan={compact ? 1 : 8}>
          {c.totals && <>{c.totals.passed} / {c.totals.cases}　</>}
          <Rate value={c.totals && { hits: c.totals.passed, total: c.totals.cases }}
            base={comparable(c) && direct.totals ? { hits: direct.totals.passed, total: direct.totals.cases } : undefined} />
        </td>)}</tr></tfoot>
      </table></div>
      <div className="ga-foot"><Info size={15} />{demo ? '仅供演示，选择任一检索日志即可更新对应列。'
        : run && <><span>{gemma.model} · {run.split === 'diagnostic' ? '诊断卷，另留 20 项' : '留出卷，A、C 无留出项'}</span>
          <span title={run.head}>版本 {run.head.slice(0, 8)}</span><span title={run.bank_sha256}>题库 {run.bank_sha256.slice(0, 10)}</span>
          <span title={run.snapshot}>快照 {run.snapshot.slice(0, 10)}</span></>}
        {archives.length > 0 && aligned && archives[0].excluded.length > 0 &&
          <span>三方对照 · {archives[0].excluded.join('、')} 未确认 · 计分 {first.cases} 项 · 计量 {first.attempted_items} 项</span>}
        <small>点击测试集名称查看对应专项指标</small></div>
    </section>
    <section className="panel ga">
      <div className="panel-bar">
        <div className="row"><h2><Target />专项指标</h2><span>按测试集分组 · 与上方检索日志同步</span></div>
        <button onClick={() => expand(all ? [] : expandable)}>{all ? '全部收起' : '全部展开'}</button>
      </div>
      <div className="ga-scroll"><table className="ga-special" aria-label="辅助测试集专项指标">
        <thead><tr><th>测试集</th><th>专项指标</th>{headers}</tr></thead>
        <tbody>{keys.map(key => {
          const items = Object.entries(specialMetrics[key])
          const open = opened.includes(key)
          return <Fragment key={key}>{items.slice(0, open ? items.length : 1).map(([k, name], j) =>
            <tr key={k} ref={j ? undefined : el => { targets.current[key] = el }}>
              {!j && <th scope="rowgroup" rowSpan={open ? items.length : 1}>
                {items.length > 1 ? <button aria-expanded={open}
                  onClick={() => expand(open ? opened.filter(v => v !== key) : [...opened, key])}>
                  <ChevronRight size={14} /><Dataset id={key} /><small>{items.length} 项</small>
                </button> : <span className="ga-single"><Dataset id={key} /><small>1 项</small></span>}
              </th>}
              <th scope="row">{name}</th>
              {columns.map(c => <td key={c.method}>
                <Rate bar value={read(group(c, key), k)} base={comparable(c) ? read(group(direct, key), k) : undefined} />
              </td>)}
            </tr>)}</Fragment>
        })}</tbody>
      </table></div>
    </section>
    <section className="panel ga">
      <div className="panel-bar">
        <div className="row"><h2><Clock />性能与成本</h2><span>按所选日志统计</span></div>
        <button aria-expanded={costs} onClick={() => showCosts(!costs)}>{costs ? '收起各组' : '展开各组'}</button>
      </div>
      <div className="ga-scroll"><table className="ga-cost" aria-label="辅助测试集性能与成本">
        <thead><tr><th>测试集</th>{headers}</tr></thead>
        {costs && <tbody>{keys.map(key => <tr key={key}><th scope="row"><Dataset id={key} /></th>
          {columns.map(c => <Cost key={c.method} item={group(c, key)} base={comparable(c) ? group(direct, key) : undefined} />)}
        </tr>)}</tbody>}
        <tfoot><tr><th>全卷合计</th>{columns.map(c =>
          <Cost key={c.method} item={c.totals} base={comparable(c) ? direct.totals : undefined} />)}</tr></tfoot>
      </table></div>
    </section>
    {archives.length > 0 && <GemmaCases columns={columns} aligned={aligned} />}
  </>
}
