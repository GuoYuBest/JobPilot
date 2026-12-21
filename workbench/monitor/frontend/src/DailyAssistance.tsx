import { BookOpen, Sparkles } from 'lucide-react'
import { DailyTable, amount, duration, missing, stageName } from './DailyTable'
import type { DailyDetailData } from './daily-detail'
import { ratio } from './evaluation'
import { stamp } from './EvaluationParts'
import { skipGroups } from './gemma-skips'
import { roleName } from './labels'
import { stageKeys, stages } from './model-settings'

type GemmaRow = DailyDetailData['assistance']['gemma'][number]
type RagRow = DailyDetailData['assistance']['rag'][number]

const gemmaStages: Record<string, string> = {
  ...Object.fromEntries(stageKeys.map(key => [key, key.toUpperCase() + ' · ' + stages[key][0]])),
  de: 'D/E 联合选材',
  'retrieval.keywords': '检索词提取', 'retrieval.locate': '代码定位', 'retrieval.filter': '结果筛选',
  'material.read': '补读精简', 'material.diff': '差异精简', 'material.test': '测试目标精简',
  'material.handoff': '交接精简', 'material.reread': '代码重读', 'material.diff_reread': '差异重读',
  'retrieval.delivered': '精简搜索送达', 'retrieval.reread': '完整重查', 'context.summarized': '历史摘要',
}
const gemmaStatuses: Record<string, string> = {
  completed: '调用完成', failed: '调用失败', skipped: '跳过',
  delivered: '已确认送达', reread: '已补读', prepared: '已生成精简副本', lookup: '采集批次',
}
const lookupStatuses = { skipped: '跳过', error: '检索异常', miss: '未命中', matched: '命中', provided: '已提供' }
const captureSkips: Record<string, string> = {
  no_candidates: '无候选', no_history: '无可用历史', protected: '资料受保护', ineligible: '条件不符',
  limit: '已达额度', cache: '缓存复用', scope: '范围受限',
}

function gemmaStageName(stage: string) {
  if (stage.startsWith('capture.')) {
    const [, phase, reason] = stage.split('.')
    return `${gemmaStages[phase] ?? phase} · ${captureSkips[reason] ?? reason}`
  }
  if (stage.startsWith('retrieval.skip_')) {
    const reason = stage.slice('retrieval.skip_'.length)
    const item = skipGroups({ [reason]: 1 })[0]
    if (item) return item.stage + ' · ' + item.text
  }
  return gemmaStages[stage] ?? stage
}

function totalRecorded(values: readonly (number | null)[]) {
  const recorded = values.filter(value => value !== null)
  const total = recorded.reduce((n, value) => n + value, 0)
  return {
    total: recorded.length > 0 && total <= Number.MAX_SAFE_INTEGER ? total : null,
    unreported: values.length - recorded.length,
  }
}

function ElapsedCell({ values }: { values: (number | null)[] }) {
  const { total, unreported } = totalRecorded(values)
  return <td>{duration(total)}{total !== null && unreported > 0 && <small>缺报 {amount(unreported)} 次</small>}</td>
}

function GemmaDetails({ rows }: { rows: GemmaRow[] }) {
  return <details className="daily-table-details">
    <summary>查看逐条辅助记录</summary>
    <DailyTable label="Gemma 辅助记录" columns={[
      '时间', '环节', '角色', '状态', '耗时', 'Gemma Token', '材料前 → 后（估算）', '经验检索',
    ]}>{rows.map((row, index) => <tr key={index}>
      <td>{stamp(row.timestamp)}
        {(row.status === 'lookup' || row.stage.startsWith('capture.')) && <small>采集批次开始</small>}</td>
      <th scope="row">{gemmaStageName(row.stage)}</th>
      <td>{row.role === null ? missing : roleName(row.role)}</td><td>{gemmaStatuses[row.status] ?? row.status}</td>
      <td>{duration(row.elapsed_ms)}</td><td>{amount(row.tokens)}</td>
      <td>{row.before_tokens === null && row.after_tokens === null
        ? missing : `${amount(row.before_tokens)} → ${amount(row.after_tokens)}`}</td>
      <td>{row.lookup ? lookupStatuses[row.lookup] : missing}</td>
    </tr>)}</DailyTable>
  </details>
}

function GemmaAssist({ rows, incomplete }: { rows: GemmaRow[]; incomplete: boolean }) {
  const calls = rows.filter(row => row.status === 'completed' || row.status === 'failed')
  const stageCalls = new Map<string, GemmaRow[]>()
  for (const row of calls) {
    const stageRows = stageCalls.get(row.stage)
    if (stageRows) stageRows.push(row)
    else stageCalls.set(row.stage, [row])
  }
  const tokens = totalRecorded(calls.map(row => row.tokens))
  const failures = calls.filter(row => row.status === 'failed').length
  const capturedSkips = rows.filter(row => row.status === 'skipped' && row.stage.startsWith('capture.')).length
  const runtimeSkips = rows.filter(row => row.status === 'skipped' && row.stage.startsWith('retrieval.skip_')).length
  return <section id="daily-assist" className="panel swe-canvas swe-stages daily-section" aria-label="Gemma 辅助">
    <div className="row">
      <h2><Sparkles size={17} />Gemma 辅助</h2>
      {calls.length > 0 && <span className="swe-cost">
        已记录模型调用 {amount(calls.length)} 次 · 失败 {amount(failures)} 次 · 已知 Token {amount(tokens.total)}
        {tokens.unreported > 0 && `（${amount(tokens.unreported)} 次缺报）`}
      </span>}
    </div>
    <DailyTable label="Gemma 调用小计" columns={[
      '参与环节', '调用 / 失败', '调用成功率', '已计时耗时', '已知 Token / 缺报次数',
    ]}>{stageCalls.size ? [...stageCalls].map(([stage, entries]) => {
      const failed = entries.filter(row => row.status === 'failed').length
      const { total, unreported } = totalRecorded(entries.map(row => row.tokens))
      return <tr key={stage}>
        <th scope="row">{gemmaStageName(stage)}</th>
        <td>{amount(entries.length)} / {amount(failed)}</td>
        <td>{ratio(entries.length - failed, entries.length)}</td>
        <ElapsedCell values={entries.map(row => row.elapsed_ms)} />
        <td>{amount(total)} / {amount(unreported)}</td>
      </tr>
    }) : <tr><td className="swe-empty" colSpan={5}>未记录可核实的 Gemma 调用。</td></tr>}</DailyTable>
    {rows.length > 0 && <GemmaDetails rows={rows} />}
    {rows.length > 0 && <div className="swe-notes">
      {runtimeSkips > 0 && <span>运行日志跳过 {amount(runtimeSkips)} 次。 </span>}
      {capturedSkips > 0 && <span>采集记录跳过 {amount(capturedSkips)} 次。 </span>}
      Gemma Token 为本机模型用量。逐条记录中的材料量为估算。
    </div>}
    {incomplete && <div className="swe-notes" role="status">部分 Gemma 记录缺失或无法核实。</div>}
  </section>
}

const yesNo = (flag: boolean | null) => flag === null ? missing : flag ? '是' : '否'

function RagDetails({ rows }: { rows: RagRow[] }) {
  return <details className="daily-table-details">
    <summary>查看逐条检索记录</summary>
    <DailyTable label="开发知识检索记录" columns={[
      '时间', '阶段', '角色', '触发', '检索耗时', '命中条目（编号和版本）', '提供', '采纳', '角色结果',
    ]}>{rows.map((row, index) => <tr key={index}>
      <td>{stamp(row.timestamp)}</td><td>{stageName(row.phase)}</td><td>{roleName(row.role)}</td>
      <td>{row.trigger === 'start' ? '调用前' : row.trigger === 'failure' ? '工具失败时' : missing}</td>
      <td>{duration(row.latency_ms)}</td>
      <td>{row.entries.length ? row.entries.map(entry => <code key={entry.id} title={entry.id + ' / ' + entry.version}>
        {entry.id.slice(0, 8)} · {entry.version.slice(0, 8)}
      </code>) : '未命中'}</td>
      <td>{yesNo(row.provided)}</td><td>{yesNo(row.adopted)}</td>
      <td>{row.result === 'completed' ? '已完成' : row.result === 'failed' ? '失败' : missing}</td>
    </tr>)}</DailyTable>
  </details>
}

function RagAssist({ rows, incomplete }: { rows: RagRow[]; incomplete: boolean }) {
  const matched = rows.filter(row => row.entries.length > 0).length
  const provided = rows.filter(row => row.provided).length
  const adoptionReports = rows.filter(row => row.adopted !== null)
  const adopted = adoptionReports.filter(row => row.adopted).length
  return <section id="daily-rag" className="panel swe-canvas swe-stages daily-section" aria-label="RAG 辅助">
    <div className="row">
      <h2><BookOpen size={17} />RAG 辅助</h2>
      {rows.length > 0 && <span className="swe-cost">
        已记录检索 {amount(rows.length)} 次 · 命中 {amount(matched)} 次 · 提供 {amount(provided)} 次
      </span>}
    </div>
    <DailyTable label="开发知识检索统计" columns={[
      '来源', '检索', '命中', '已提供', '已采纳', '采纳未记录', '已计时检索耗时',
    ]}>{rows.length ? <tr>
      <th scope="row">开发知识检索</th>
      <td>{amount(rows.length)}</td><td>{amount(matched)}</td><td>{amount(provided)}</td>
      <td>{adoptionReports.length ? amount(adopted) : missing}</td>
      <td>{amount(rows.length - adoptionReports.length)}</td>
      <ElapsedCell values={rows.map(row => row.latency_ms)} />
    </tr> : <tr><td className="swe-empty" colSpan={7}>未记录可核实的开发知识检索。</td></tr>}</DailyTable>
    {rows.length > 0 && <RagDetails rows={rows} />}
    {incomplete && <div className="swe-notes" role="status">部分开发知识检索记录缺失或无法核实。</div>}
  </section>
}

export function DailyAssistance({ detail }: { detail: DailyDetailData }) {
  const { gemma, rag, gemma_incomplete: gemmaIncomplete, rag_incomplete: ragIncomplete } = detail.assistance
  return <>
    <GemmaAssist rows={gemma} incomplete={gemmaIncomplete} />
    <RagAssist rows={rag} incomplete={ragIncomplete} />
  </>
}
