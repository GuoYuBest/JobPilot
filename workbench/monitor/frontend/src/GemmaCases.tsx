import { useState } from 'react'
import { ListChecks } from 'lucide-react'
import { datasets } from './gemma-assist'
import { outcomes, type CompareRun, type Method } from './gemma-compare'
import { roles } from './gemma-evidence'

type Column = { method: Method; archive?: CompareRun }
const titles = { static: '静态检索', gemma: 'Gemma 辅助', codex: 'Codex 直连' }

export function GemmaCases({ columns, aligned }: { columns: Column[]; aligned: boolean }) {
  const active = columns.filter((c): c is Required<Column> => !!c.archive)
  if (!aligned) return active.map(c => <CaseTable key={c.method} sources={[c]} />)
  return <CaseTable sources={active} />
}

function CaseTable({ sources }: { sources: Required<Column>[] }) {
  const [group, setGroup] = useState('')
  const [mode, setMode] = useState('')
  const reference = sources[0].archive
  const complete = sources.length === 3
  const filter = complete ? mode : ''
  const rows = reference.details.flatMap(({ id, role }, i) => {
    if (!id.startsWith(group)) return []
    const excluded = reference.excluded.includes(id)
    const results = sources.map(({ method, archive }) => archive.details[i][method])
    const pass = results.map(result => result === 'passed')
    if (filter && (excluded || (filter === 'different' && pass.every(v => v === pass[0]))
      || (filter === 'gemma' && (!pass[1] || pass[2])) || (filter === 'codex' && (pass[1] || !pass[2]))
      || (filter === 'none' && pass.some(Boolean)))) return []
    return [{ id, role, excluded, results }]
  })
  return <section className="panel ga">
    <div className="panel-bar">
      <div className="row"><h2><ListChecks />逐题核对</h2>
        <span>{complete ? '首个未通过环节' : sources.map(c => titles[c.method]).join('、') + ' · 仅对照卷提供明细'}</span>
      </div>
      <div className="row ga-filters">
        <select aria-label="筛选测试集" value={group} onChange={e => setGroup(e.currentTarget.value)}>
          <option value="">所有测试集</option>
          {Object.entries(datasets).map(([k, name]) => <option key={k} value={k}>{k} · {name}</option>)}
        </select>
        {complete && <select aria-label="筛选通过情况" value={filter} onChange={e => setMode(e.currentTarget.value)}>
          <option value="">所有结果</option><option value="different">三路结论不同</option>
          <option value="gemma">Gemma 过、直连未过</option><option value="codex">直连过、Gemma 未过</option>
          <option value="none">三路均未通过</option>
        </select>}
        <span>{rows.length} 项</span>
      </div>
    </div>
    <div className="ga-scroll ga-details"><table aria-label="逐题结果">
      <thead><tr><th>编号 / 测试集</th><th>角色</th>
        {sources.map(c => <th key={c.method}>{titles[c.method]}</th>)}</tr></thead>
      <tbody>{rows.map(({ id, role, excluded, results }) => <tr key={id}>
        <th scope="row"><strong>{id}</strong>　{datasets[id[0] as keyof typeof datasets]}{excluded && ' · 不计分'}</th>
        <td>{role ? roles[role] : '—'}</td>
        {results.map((result, i) => <td key={sources[i].method} className={result === 'passed' ? '' : 'ga-miss'}>
          {outcomes[result]}</td>)}
      </tr>)}</tbody>
    </table></div>
    {!rows.length && <p>没有符合筛选条件的评分项。</p>}
  </section>
}
