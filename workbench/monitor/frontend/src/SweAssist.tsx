import { Sparkles } from 'lucide-react'
import { ratio } from './evaluation'
import { skipGroups } from './gemma-skips'
import { duration, formatCount } from './labels'
import { assistStages, netSavings, type AssistStage, type AssistUsage, type GemmaAssist, type TokenComparison } from './swe-assist'
import { hasLearning, type SweReport } from './swe-report'

function status(assist?: GemmaAssist) {
  if (!assist) return '缺少辅助归档'
  if (assist.mode === 'static') return '静态检索 · 未启用'
  if (assist.mode === 'other') return '其他检索模式'
  if (!assist.usage) return '已启用 · 缺少计量'
  return assist.usage.stages.some(row => row.calls) ? '已参与' : '已启用 · 未调用'
}

function savings(value: number | null, format: 'text' | 'signed' | 'percent' = 'text') {
  if (value === null || !(format === 'percent' ? Number.isFinite(value) : Number.isSafeInteger(value))) return '—'
  const amount = Math.abs(value)
  const label = format === 'percent' ? ratio(amount, 1) : formatCount(amount)
  if (!value) return label
  const sign = format === 'text' ? (value < 0 ? '多用 ' : '') : (value > 0 ? '+' : '−')
  return <span className={value > 0 ? 'swe-down' : 'swe-up'}>
    {sign}{label}
  </span>
}

function SearchSavings({ comparison }: { comparison: TokenComparison }) {
  const title = 'JP-001 · Gemma 独占定位'
  if (typeof comparison === 'string') return <div className="swe-notes">
    <strong>{title}</strong>　{comparison === 'no_baseline'
      ? '未找到更早且匹配的默认工作台轮次，无法比较。'
      : '本轮未通过验收，或无法确认 Gemma 已参与定位且 Codex 搜索为零，无法比较。'}
  </div>
  const { baseline_id, role_match, replaced_tokens, baseline_read_tokens, current_read_tokens,
    net_tokens, baseline_total, current_total, savings_rate } = comparison
  const missingEstimate = [replaced_tokens, baseline_read_tokens, current_read_tokens].includes(null)
  return <div className="swe-search-savings">
    <div className="row">
      <strong>{title}</strong>
      <span className="swe-cost">默认工作台基线　{baseline_id}</span>
      {role_match !== 'same' && <strong className="swe-result">
        {role_match === 'different' ? '实际角色、阶段、模型或推理档位不同' : '实际角色、阶段、模型或推理档位未知'}
      </strong>}
    </div>
    <dl>
      <div>
        <dt>搜索替代量 · 估算 Token</dt>
        <dd>{formatCount(replaced_tokens ?? undefined)}
          <small>{replaced_tokens === null ? '基线搜索返回计量不完整' : '基线 Codex 搜索返回量'}</small>
        </dd>
      </div>
      <div>
        <dt>搜读净节省 · 估算 Token</dt>
        <dd>{savings(net_tokens, 'signed')}
          <small>替代量 + 基线单独读取 − 本轮单独读取</small>
          <small>{formatCount(replaced_tokens ?? undefined)} + {formatCount(baseline_read_tokens ?? undefined)} − {formatCount(current_read_tokens ?? undefined)}
            {net_tokens === null && (missingEstimate ? ' · 搜读计量不完整' : ' · 超出安全整数范围')}
          </small>
        </dd>
      </div>
      <div>
        <dt>整轮 Codex 实测收益率</dt>
        <dd>{savings(savings_rate, 'percent')}
          <small>基线 → 本轮　{formatCount(baseline_total ?? undefined)} → {formatCount(current_total ?? undefined)} Token</small>
          <small>{baseline_total === 0 ? '基线用量为零，无法计算比例'
            : savings_rate === null ? '整轮用量不完整' : '（基线 − 本轮）÷ 基线'}</small>
        </dd>
      </div>
    </dl>
    <div className="swe-notes">
      搜索兼读取只计入替代量，排除 Git 和路径检查。整轮统计输入（含缓存）和输出，不含本机 Gemma。
      负值表示多用。两轮差异仅供观察，不能归因于 Gemma。
    </div>
  </div>
}

function StageCells({ row }: { row: AssistStage }) {
  return <>
    <td>{assistStages[row.stage]}</td>
    <td>{formatCount(row.calls)} / {formatCount(row.failures)}</td>
    <td>{ratio(row.calls - row.failures, row.calls)}</td>
    <td>{duration(row.elapsed_ms)}</td>
    <td>{row.usage_reports ? formatCount(row.known_tokens) : '—'} / {formatCount(row.calls - row.usage_reports)}</td>
  </>
}

function CaseRows({ id, assist }: { id: string; assist?: GemmaAssist }) {
  const usage = assist?.usage
  const stages = usage?.stages.filter(row => row.calls) ?? []
  const span = stages.length || 1
  const net = usage && netSavings(usage)
  const skips = usage?.skips && skipGroups(usage.skips)
  return <tbody>
    <tr>
      <th scope="rowgroup" rowSpan={span}>{id}
        {assist && <small>{assist.policy === 'runtime' ? '运行时策略' : '固定策略'}</small>}
      </th>
      <td rowSpan={span}>{status(assist)}</td>
      {stages.length ? <StageCells row={stages[0]} /> : <>
        <td>—</td><td>{usage ? '0 / 0' : '—'}</td><td>—</td>
        <td>{usage ? duration(0) : '—'}</td><td>{usage ? '0 / 0' : '—'}</td>
      </>}
      <td rowSpan={span}>{formatCount(usage?.code_selected)}</td>
      <td rowSpan={span}>{usage ? formatCount(usage.measured) + ' / ' + formatCount(usage.rereads) : '—'}</td>
      <td rowSpan={span}>{savings(net ?? null)}
        {usage && net != null && <small>{formatCount(usage.before_tokens)} − {formatCount(usage.after_tokens)} − {formatCount(usage.reread_tokens)}</small>}
      </td>
    </tr>
    {stages.slice(1).map(row => <tr key={row.stage}><StageCells row={row} /></tr>)}
    {usage && assist.policy === 'runtime' && <tr className="swe-detail">
      <th scope="row">跳过原因</th>
      <td colSpan={9}><div className="swe-notes">
        {!skips ? '未记录跳过原因' : !skips.length ? '无跳过记录' :
          skips.map(({ stage, text }) => <div key={stage}><strong>{stage}</strong>　{text}</div>)}
      </div></td>
    </tr>}
  </tbody>
}

export function SweAssist({ report }: { report?: SweReport }) {
  const cases = report?.cases.filter(c => c.platform) ?? []
  const gp = cases[0]?.platform?.gp
  const comparison = !hasLearning(cases) && cases.find(c => c.id === 'JP-001')?.platform?.gemma_assist?.comparison
  const samples = cases.map(c => c.platform?.gemma_assist?.usage).filter((u): u is AssistUsage => !!u)
  const measured = samples.filter(u => u.measured)
  const total = measured.reduce<number | null>((sum, u) => {
    if (sum == null) return null
    const value = sum + netSavings(u)!
    return Number.isSafeInteger(value) ? value : null
  }, measured.length ? 0 : null)
  const stages = samples.flatMap(s => s.stages)
  const sum = (key: 'calls' | 'failures' | 'known_tokens' | 'usage_reports') => {
    const total = stages.reduce((n, row) => n + row[key], 0)
    return Number.isSafeInteger(total) ? total : undefined
  }
  const calls = sum('calls')
  const known = calls && !sum('usage_reports') ? undefined : sum('known_tokens')
  return <section id="swe-assist" className="panel swe-canvas swe-stages swe-assist" aria-label="Gemma 辅助">
    <div className="row">
      <h2><Sparkles size={17} />Gemma 辅助</h2>
      {report && <span className="counter">工作台 · 已测 {cases.length} / {report.cases.length} 题</span>}
      {samples.length > 0 && <span className="swe-cost">
        有计量 {samples.length} 题 · 调用 {formatCount(calls)} 次 · 失败 {formatCount(sum('failures'))} 次 · 已知 Token {formatCount(known)}
      </span>}
      {!gp && <span className="swe-caption">工具精简估算净节省 Token　{savings(total)}</span>}
    </div>
    {comparison && <SearchSavings comparison={comparison} />}
    {gp ? <div className="swe-notes">GP 轮次单独统计主模型和规则辅助，详见评测总览。此处仅统计 JP 工作台的 Gemma 检索辅助。</div>
      : !cases.length ? <div className="swe-notes">暂无工作台作答记录。</div>
      : !samples.length ? <div className="swe-notes">
        {cases.map(c => c.id + '　' + status(c.platform?.gemma_assist)).join('　·　')}。本轮没有可核实的辅助用量和工具精简节省量。
      </div> : <>
        <div className="swe-scroll"><table aria-label="工作台 Gemma 辅助明细">
          <thead><tr>
            <th>题号</th><th>辅助状态</th><th>参与环节</th><th>调用 / 失败</th><th>调用成功率</th>
            <th>耗时</th><th>已知 Token / 缺报次数</th><th>定位选中次数</th><th>精简送达 / 补读</th><th>工具精简估算净节省 Token</th>
          </tr></thead>
          {cases.map(c => <CaseRows key={c.id} id={c.id} assist={c.platform?.gemma_assist} />)}
        </table></div>
        <div className="swe-notes">
          {measured.length ? '已计 ' + measured.length + ' 题，工具精简估算净节省 = 精简前 − 已送达精简结果 − 补读。' : '未记录已送达的精简结果，无法估算工具精简节省量。'}
          仅估算工具返回文本，不代表整轮实际节省。调用成功率不衡量检索准确率。
          {samples.some(s => s.skips && Object.keys(s.skips).length > 0) && '跳过次数按环节分别统计，不计入模型调用或失败。'}
          {cases.some(c => c.platform?.gemma_assist?.policy === 'fixed') && '固定策略下，公开任务限制预检索和搜索结果筛选。'}
        </div>
      </>}
  </section>
}
