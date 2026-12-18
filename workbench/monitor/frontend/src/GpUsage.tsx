import { Layers, Users } from 'lucide-react'
import { cacheRoles } from './swe-cache'
import { gpActions, gpPhases, gpTotals, type GpData, type GpPhase } from './swe-gp'
import { duration } from './labels'
import { ratio } from './evaluation'

export type GpEntry = { data: GpData; side: 'direct' | 'platform'; label: string }

const display = (n: number | null | undefined) => n?.toLocaleString('zh-CN') ?? '—'
const phaseLabel = (row: GpPhase) => row.phase ? gpPhases[row.phase] : '阶段未记录'
const verdict = (value: boolean | null | undefined) => value == null ? '—' : value ? '正确' : '错误'

export function GpDiagnosis({ data }: { data: GpData }) {
  const d = data.diagnostics
  if (!d && !data.assisted && data.repair_rounds == null) return null
  return <div className="swe-notes gp-diagnostics">
    {data.assisted && <div><b className="swe-result">规则辅助</b>
      Codex 编写的本地规则修正空白断言　开发 {display(d?.developer_padding_fixes)} 条 · 测试 {display(d?.tester_padding_fixes)} 条。此轮不计算对比差异。</div>}
    {d && <div><b>选材覆盖</b>经理 {display(d.manager_sources)} / 4 · 开发 {display(d.developer_sources)} / 4
      <b>测试缺口</b>首次 {display(d.first_gaps)} · 最终 {display(d.final_gaps)}
      <b>独立测试通过</b>{display(d.independent_cases)} 条<b>返修</b>{display(data.repair_rounds)} 轮</div>}
    {!d && data.repair_rounds != null && <div><b>返修</b>{data.repair_rounds} 轮</div>}
    {d && <div><b>模拟审查</b>{([['上限错误', d.review_limit], ['边界重复且漏测', d.review_duplicate], ['无缺陷对照', d.review_clean]] as const)
      .map(([name, value]) => <span key={name}>{name} <strong className={value === false ? 'swe-up' : value ? 'swe-down' : ''}>{verdict(value)}</strong></span>)}</div>}
  </div>
}

function groups(data: GpData, byRole: boolean) {
  const rows = new Map<string, GpPhase[]>()
  data.phases.forEach((row, i) => {
    const label = byRole ? cacheRoles[row.role] : (i + 1) + ' · ' + phaseLabel(row)
    rows.set(label, [...(rows.get(label) ?? []), row])
  })
  return [...rows]
}

export function GpUsage({ entries, byRole = false }: { entries: GpEntry[]; byRole?: boolean }) {
  const title = byRole ? '角色对比' : '阶段对比'
  const Icon = byRole ? Users : Layers
  return <section id={byRole ? 'swe-roles' : 'swe-stages'} className="panel swe-canvas swe-stages swe-overview" aria-label={title}>
    <div className="row"><h2><Icon size={17} />{title}</h2><span className="counter">GP · {byRole ? '按角色汇总' : '按调用顺序'}</span>
      <span className="swe-caption">各侧实测 · 不同阶段不计算相对差异</span></div>
    <div className="swe-scroll"><table aria-label={'GP ' + title}>
      <thead><tr>{['评测对象', byRole ? '角色' : '阶段', byRole ? '调用' : '角色', '响应', '工具', '耗时', '输入', '其中缓存', '输出', '总 Token', '用量占比']
        .map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
      {entries.map(({ data, label, side }) => {
        const total = gpTotals(data.phases).total
        return <tbody key={side} className={side}>
          {!data.phases.length && <tr><th scope="row">{label}</th><td className="swe-empty" colSpan={10}>未提供完整的阶段记录</td></tr>}
          {groups(data, byRole).map(([name, rows]) => {
            const stats = gpTotals(rows)
            const share = total && stats.total != null ? ratio(stats.total / total, 1) : null
            return <tr key={name}>
              <th scope="row">{label}</th><td>{name}</td><td>{byRole ? stats.calls : cacheRoles[rows[0].role]}</td>
              <td>{display(stats.responses)}</td><td>{display(stats.tools)}</td><td>{duration(stats.elapsed ?? undefined)}</td>
              <td>{display(stats.input)}</td><td>{display(stats.cached)}</td><td>{display(stats.output)}</td><td>{display(stats.total)}</td>
              <td>{share ? <div className="swe-share"><span className="swe-usage-bar"><i style={{ width: share }} /></span>{share}</div> : '—'}</td>
            </tr>
          })}
        </tbody>
      })}
    </table></div>
    <div className="swe-notes">按 GP 角色调用记录统计。总耗时另含编排开销，未提供的缓存与工具计量显示为「—」。</div>
  </section>
}

export function GpTools({ entries }: { entries: GpEntry[] }) {
  return <div className="swe-scroll"><table aria-label="GP 工具统计">
    <thead><tr>{['评测对象', '工具或阶段', '调用', '失败', '独立耗时'].map(label => <th key={label} scope="col">{label}</th>)}</tr></thead>
    {entries.map(({ data, label, side }) => {
      const actions = data.actions?.map(row => ({ ...row, label: gpActions[row.name] }))
      const rows = actions?.length ? actions : data.phases.map(row => ({
        label: phaseLabel(row) + ' · ' + cacheRoles[row.role], calls: row.tools, failed: null, elapsed_ms: null,
      }))
      return <tbody key={side} className={side}>
        {!rows.length && <tr><th scope="row">{label}</th><td className="swe-empty" colSpan={4}>缺少工具记录</td></tr>}
        {rows.map((row, index) => <tr key={index}>
          <th scope="row">{label}</th><td>{row.label}</td><td>{display(row.calls)}</td>
          <td className={row.failed ? 'swe-up' : ''}>{display(row.failed)}</td><td>{duration(row.elapsed_ms ?? undefined)}</td>
        </tr>)}
      </tbody>
    })}
  </table></div>
}
