import { Fragment, useRef, useState } from 'react'
import { ChartColumn, ChevronRight, Clock, Info, Target, X } from 'lucide-react'
import { ratio } from './evaluation'
import { duration, formatCount } from './labels'
import { datasets, qualityMetrics, specialMetrics, type AssistGroup, type AssistRun, type Fraction } from './gemma-assist'
import { demoGroups } from './gemma-demo'

const methods = ['static', 'gemma', 'codex'] as const
type Method = typeof methods[number]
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
      <p>C、F 不评排名。F 缺少完整选出记录。专项只计进入相应环节的样本，悬停可查看计数。C 的字符缩减不能换算为实际 Token 收益。</p>
      <p>只对照同一测试集、同一指标。红色表示数值较高，绿色表示较低，灰色等号表示持平。耗时、失败数和用量同样按数值比较。缺报的 Token 不作比较。</p>
      <p>辅助卷的共享调用只计一次。下方历史报告使用独立题库及原有标优规则，成绩不计入辅助卷。</p>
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
  const comparison = compare(n, asNumber(base))
  const rate = typeof value === 'object' ? ratio(value.hits, value.total) : ratio(n, 1)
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

type Totals = Omit<AssistGroup, 'key' | 'metrics' | 'mrr'>
function total(groups: AssistGroup[]): Totals {
  const sum = (field: keyof Totals) => groups.reduce((n, g) => n + g[field], 0)
  return {
    cases: sum('cases'), passed: sum('passed'), elapsed_ms: sum('elapsed_ms'), known_tokens: sum('known_tokens'),
    calls: sum('calls'), failures: sum('failures'), usage_reports: sum('usage_reports'),
  }
}

function Cost({ item, base }: { item?: Totals; base?: Totals }) {
  if (!item) return <td className="ga-missing">—</td>
  const missing = item.calls - item.usage_reports
  const known = !item.calls || item.usage_reports > 0
  const tokens = !missing && base?.usage_reports === base?.calls ? base?.known_tokens : undefined
  return <td>
    <span {...compare(item.elapsed_ms, base?.elapsed_ms)}>{duration(item.elapsed_ms)}</span>
    <span {...compare(item.calls, base?.calls)}>{formatCount(item.calls)} 次</span>
    <span {...compare(item.failures, base?.failures)}>{formatCount(item.failures)} 失败</span>
    <span {...compare(item.known_tokens, tokens)}>{known ? formatCount(item.known_tokens) : '—'} Token</span>
    <small>平均 <span {...compare(item.elapsed_ms / item.cases, base && base.elapsed_ms / base.cases)}>{duration(item.elapsed_ms / item.cases)}</span>
     　·　缺报 <span {...compare(missing, base && base.calls - base.usage_reports)}>{missing}</span> 次</small>
  </td>
}

function Dataset({ id }: { id: Key }) {
  return <><span className="ga-key">{id}</span> {datasets[id]}</>
}

type Props = { runs: AssistRun[]; demo: boolean; unavailable: boolean }
export function GemmaAssist({ runs, demo, unavailable }: Props) {
  const [selected, choose] = useState<string>()
  const [rounds, setRounds] = useState({ static: 1, gemma: 2, codex: 1 })
  const [expanded, expand] = useState<Key[]>([])
  const [costs, showCosts] = useState(false)
  const targets = useRef<Partial<Record<Key, HTMLTableRowElement | null>>>({})
  const current = selected ?? runs[0]?.id
  const run = runs.find(r => r.id === current)
  const picker = <select aria-label="辅助测试集评测轮次" value={current} title={current}
    onChange={e => choose(e.currentTarget.value)} disabled={!runs.length}>
    {!run && <option value={current} disabled>暂不可读 · {current?.slice(-10)}</option>}
    {runs.map(r => <option key={r.id} value={r.id}>
      {r.split === 'diagnostic' ? '诊断' : '留出'} · {new Date(r.timestamp).toLocaleString('zh-CN', { hour12: false })} · {r.id.slice(-10)}
    </option>)}
  </select>
  if (!demo && !run) return <section className="panel ga-empty" role="status">
    {selected ? <>所选辅助测试集轮次暂不可读，请重新选择。{picker}</>
      : unavailable ? '辅助测试集报告暂不可读。' : '暂无可用的辅助测试集实测报告。'}
  </section>

  function log(method: Method) {
    if (demo) return <select aria-label={names[method] + '模拟检索日志'} value={rounds[method]}
      onChange={e => setRounds({ ...rounds, [method]: Number(e.currentTarget.value) })}>
      {[1, 2].map(n => <option key={n} value={n}>模拟检索日志 · 第 {n} 轮</option>)}
    </select>
    return method === 'gemma' ? picker : <select disabled aria-label={names[method] + '检索日志'}><option>暂无同题检索日志</option></select>
  }

  // 实测归档只包含 Gemma。模拟三列使用相同的题目顺序，完全独立于当前实测卷。
  const columns = methods.map(method => {
    const data = demo ? demoGroups(method, rounds[method]) : method === 'gemma' ? run?.groups : undefined
    return { method, data, totals: data && total(data) }
  })
  const [, gemma, direct] = columns
  const rows = gemma.data!
  const expandable = rows.map(g => g.key).filter(k => Object.keys(specialMetrics[k]).length > 1)
  const all = expandable.every(k => expanded.includes(k))
  function jump(key: Key) {
    if (!expanded.includes(key)) expand([...expanded, key])
    targets.current[key]?.scrollIntoView({ block: 'center', behavior: 'smooth' })
  }
  const headers = methods.map(method => <th scope="col" key={method}><Label method={method} /></th>)
  return <>
    <section className="panel ga">
      <div className="panel-bar">
        <div className="row"><h2><ChartColumn />通用指标</h2><span>{rows.length} 个测试集 · {gemma.totals!.cases} 个评分项</span></div>
        <div className="row ga-totals">{columns.map(({ method, totals: t }) => t &&
          <span key={method}>{names[method]} 通过　<b {...compare(t.passed / t.cases, method !== 'codex' && direct.totals
            ? direct.totals.passed / direct.totals.cases : undefined)}>{t.passed} / {t.cases}　{ratio(t.passed, t.cases)}</b></span>)}</div>
      </div>
      <div className="ga-legend">
        <b>对比基准　Codex 直连</b><span data-compare="higher">高于直连</span><span data-compare="lower">低于直连</span>
        <span data-compare="equal">与直连持平</span><span>—　无数据或不适用</span>
        <small>{demo ? '颜色仅表示数值高低，耗时与 Token 也按同一规则标注。' : '本轮缺少同题直连基准，实测值不标色。'}</small>
      </div>
      <div className="ga-scroll"><table className="ga-general" aria-label="辅助测试集通用指标">
        <thead><tr><th rowSpan={2} scope="col">测试集<small>编号 / 名称</small></th>
          {methods.map(m => <th scope="colgroup" key={m} colSpan={8}><div className="row"><Label method={m} />{log(m)}</div></th>)}
        </tr><tr>{methods.map(m => Object.entries(metrics).map(([k, label]) =>
          <th key={m + k} scope="col">{k === 'exact' ? <>完全<br />正确率</> : k === 'initial5' ? <>Recall<br />@5</> :
            k === 'final5' ? <>Rerank<br />Recall@5</> : label}</th>))}</tr></thead>
        <tbody>{rows.map(({ key }, i) => <tr key={key}>
          <th scope="row"><button onClick={() => jump(key)}><Dataset id={key} /></button></th>
          {columns.map(({ method, data }) => Object.keys(metrics).map(k =>
            <td key={method + k}><Rate pass={k === 'pass'} value={read(data?.[i], k)} base={method === 'codex' ? undefined : read(direct.data?.[i], k)} /></td>))}
        </tr>)}</tbody>
      </table></div>
      <div className="ga-foot"><Info size={15} />{demo ? '仅供演示，选择任一检索日志即可更新对应列。'
        : run && <><span>{run.model} · {run.split === 'diagnostic' ? '诊断卷，另留 20 项' : '留出卷，A、C 无留出项'}</span>
          <span title={run.head}>版本 {run.head.slice(0, 8)}</span><span title={run.bank_sha256}>题库 {run.bank_sha256.slice(0, 10)}</span>
          <span title={run.snapshot}>快照 {run.snapshot.slice(0, 10)}</span></>}
        <small>点击测试集名称查看对应专项指标</small></div>
    </section>
    <section className="panel ga">
      <div className="panel-bar">
        <div className="row"><h2><Target />专项指标</h2><span>按测试集分组 · 与上方检索日志同步</span></div>
        <button onClick={() => expand(all ? [] : expandable)}>{all ? '全部收起' : '全部展开'}</button>
      </div>
      <div className="ga-scroll"><table className="ga-special" aria-label="辅助测试集专项指标">
        <thead><tr><th>测试集</th><th>专项指标</th>{headers}</tr></thead>
        <tbody>{rows.map(({ key }, i) => {
          const items = Object.entries(specialMetrics[key])
          const open = expanded.includes(key)
          return <Fragment key={key}>{items.slice(0, open ? items.length : 1).map(([k, name], j) =>
            <tr key={k} ref={j ? undefined : el => { targets.current[key] = el }}>
              {!j && <th scope="rowgroup" rowSpan={open ? items.length : 1}>
                {items.length > 1 ? <button aria-expanded={open}
                  onClick={() => expand(open ? expanded.filter(v => v !== key) : [...expanded, key])}>
                  <ChevronRight size={14} /><Dataset id={key} /><small>{items.length} 项</small>
                </button> : <span className="ga-single"><Dataset id={key} /><small>1 项</small></span>}
              </th>}
              <th scope="row">{name}</th>
              {columns.map(({ method, data }) => <td key={method}>
                <Rate bar value={read(data?.[i], k)} base={method === 'codex' ? undefined : read(direct.data?.[i], k)} />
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
        {costs && <tbody>{rows.map(({ key }, i) => <tr key={key}><th scope="row"><Dataset id={key} /></th>
          {columns.map(({ method, data }) => <Cost key={method} item={data?.[i]} base={method === 'codex' ? undefined : direct.data?.[i]} />)}
        </tr>)}</tbody>}
        <tfoot><tr><th>全卷合计</th>{columns.map(({ method, totals }) =>
          <Cost key={method} item={totals} base={method === 'codex' ? undefined : direct.totals} />)}</tr></tfoot>
      </table></div>
    </section>
  </>
}
