import { useState } from 'react'
import { BookOpen, ChevronDown } from 'lucide-react'
import { duration, formatCount, roles } from './labels'
import { ragTotals, type RagAssist, type RagEntry } from './swe-rag'
import { hasLearning, outcomeLabels, type Outcome, type SweReport } from './swe-report'

function status(assist?: RagAssist) {
  if (!assist) return '未记录或缺少归档'
  if (assist.status === 'off') return '未开启'
  if (assist.status === 'unavailable') return '计量不可核实'
  return assist.entries.length ? '已检索' : '未触发检索'
}

function Metrics({ entries }: { entries: RagEntry[] }) {
  const summary = ragTotals(entries)
  return <>
    <td>{formatCount(summary.calls)}</td>
    <td>{formatCount(summary.hits)}</td>
    <td>{formatCount(summary.delivered)}
      {summary.hits > summary.delivered && <small>未确认 {summary.hits - summary.delivered}</small>}</td>
    <td>{formatCount(summary.used)}{summary.unknown > 0 && <small>未知 {summary.unknown}</small>}</td>
    <td>{formatCount(summary.errors)}</td>
    <td>{duration(summary.elapsed)}</td>
    <td>{formatCount(summary.tokens)}</td>
  </>
}

function EntryTable({ id, entries }: { id: string; entries: RagEntry[] }) {
  return <table aria-label={id + ' 检索明细'}>
    <thead><tr>
      <th>顺序</th><th>阶段</th><th>角色</th><th>结果</th><th>知识条目</th>
      <th>送达</th><th>采纳反馈</th><th>检索耗时</th><th>估算 Token</th>
    </tr></thead>
    <tbody>{entries.map((row, index) => <tr key={index}>
      <td>{index + 1}</td>
      <td>{row.phase === 'task' ? '首次开发' : '返修'}</td>
      <td>{roles[row.role]}</td>
      <td>{row.outcome === 'hit' ? '命中' : row.outcome === 'miss' ? '未命中' : '检索失败'}</td>
      <td>{row.lesson ? row.lesson + ' · ' + row.title : '—'}</td>
      <td>{row.outcome !== 'hit' ? '—' : row.tokens === null ? '未确认' : '已送达'}</td>
      <td>{row.outcome !== 'hit' ? '—' : row.adoption === 'used' ? '已采纳' : row.adoption === 'unused' ? '明确未用' : '未知'}</td>
      <td>{duration(row.elapsed_ms)}</td>
      <td>{formatCount(row.tokens ?? undefined)}</td>
    </tr>)}</tbody>
  </table>
}

function CaseRows({ id, title, result }: { id: string; title: string; result: Outcome }) {
  const [open, setOpen] = useState(false)
  const assist = result.rag_assist
  return <tbody>
    <tr>
      <th scope="row">{assist?.version ? <button type="button" className="swe-stage-toggle"
        aria-expanded={open} onClick={() => setOpen(!open)}><ChevronDown size={14} />{id}</button> : id}</th>
      <td>{result.rag_learning && <><span className="swe-result">学习实验</span> </>}{status(assist)}</td>
      {assist?.status === 'recorded' ? <Metrics entries={assist.entries} />
        : <td className="swe-empty" colSpan={7}>—</td>}
      <td><span className={'swe-result ' + result.status}>{outcomeLabels[result.status]}</span></td>
    </tr>
    {open && assist?.version && <tr className="swe-detail"><td colSpan={10}>
      <div className="swe-notes">{title}　·　知识版本　<code>{assist.version}</code></div>
      {!!assist.entries.length && <div className="swe-detail-scroll"><EntryTable id={id} entries={assist.entries} /></div>}
    </td></tr>}
  </tbody>
}

export function SweRag({ report }: { report?: SweReport }) {
  const cases = report?.cases.flatMap(row => row.platform ? [{ id: row.id, title: row.title, result: row.platform }] : []) ?? []
  const gp = cases[0]?.result.gp
  const learning = hasLearning(report?.cases)
  const recorded = cases.filter(row => row.result.rag_assist?.status === 'recorded')
  const groups = learning ? [
    ['学习实验小计', recorded.filter(row => row.result.rag_learning)],
    ['普通组小计', recorded.filter(row => !row.result.rag_learning)],
  ] as const : [['本轮合计', recorded]] as const
  const passed = recorded.filter(({ result }) => result.status === 'resolved'
    && result.rag_assist!.entries.some(entry => entry.adoption === 'used'))
  return <section id="swe-rag" className="panel swe-canvas swe-stages swe-rag" aria-label="RAG 辅助">
    <div className="row">
      <h2><BookOpen size={17} />RAG 辅助</h2>
      {learning && <b className="swe-result">RAG 学习实验</b>}
      {!gp && cases.length > 0 && <span className="counter">工作台 · 有计量 {recorded.length} / {cases.length} 题</span>}
      {passed.length > 0 && <span className={learning ? 'swe-cost' : 'swe-down'}>明确采纳且整题通过　{passed.map(row => row.id).join('、')}</span>}
      {!gp && <span className="swe-caption">仅 JP 工作台实际策略 · <code>{learning ? '--rag --rag-learning' : '--rag'}</code></span>}
    </div>
    {learning && <div className="swe-notes">
      学习实验题号　{cases.filter(row => row.result.rag_learning).map(row => row.id).join('、')}。
      计量缺失不改变实验分组。检索命中、资料送达、角色自报采纳和同类错误是否复发需分别核实，整题通过不能证明错误未复发。
    </div>}
    {gp ? <div className="swe-notes">GP 专用轮次不参与 RAG 辅助统计。</div>
      : !cases.length ? <div className="swe-notes">暂无工作台作答记录。</div>
      : !cases.some(row => row.result.rag_assist?.version) ? <div className="swe-notes">
        {cases.every(row => !row.result.rag_assist) ? '本轮未记录 RAG 辅助或缺少归档，无法核实检索情况。'
          : cases.every(row => row.result.rag_assist?.status === 'off') ? '本轮未开启 RAG 辅助。'
            : cases.map(row => row.id + ' · ' + status(row.result.rag_assist)).join('　')}
      </div> : <>
        <div className="swe-scroll"><table aria-label="工作台 RAG 辅助明细">
          <thead><tr>
            <th>题号</th><th>辅助状态</th><th>检索</th><th>命中</th><th>确认送达</th><th>明确采纳</th>
            <th>检索失败</th><th>检索耗时</th><th>注入估算 Token</th><th>整题验收</th>
          </tr></thead>
          {cases.map(row => <CaseRows key={row.id} {...row} />)}
          {!!recorded.length && <tfoot>{groups.map(([label, rows]) => rows.length > 0 && <tr key={label}>
            <th scope="row">{label}</th><td>{rows.length} 题</td>
            <Metrics entries={rows.flatMap(row => row.result.rag_assist!.entries)} /><td>—</td>
          </tr>)}</tfoot>}
        </table></div>
        <div className="swe-notes">
          展开题号查看知识版本与调用顺序。仅汇总有计量的题目。注入估算只计确认送达的资料，不重复计入总 Token。
          采纳由开发角色自报，整题验收独立判定，无法据此推断因果。
        </div>
      </>}
  </section>
}
