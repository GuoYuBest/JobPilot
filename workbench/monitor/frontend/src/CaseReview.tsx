import { useEffect, useRef, useState } from 'react'
import { Copy, ArrowUpRight } from 'lucide-react'
import { CaseInputError, caseStates, loadCase, reviewCase, type CaseAction, type CaseDetail, type CaseDraft } from './case-api'

const fields = {
  author: '分析人', symptom: '错误现象', cause: '已核实的原因', fix: '解决方法', evidence: '核验依据', limits: '适用范围与限制',
}
const keys = Object.keys(fields) as (keyof typeof fields)[]
const states = { pending: '待审核', rejected: '已拒绝', approved: '已通过' }
const destination = (draft: CaseDraft) => [draft.rag && 'RAG 知识', draft.sample_id && 'Gemma 样本'].filter(Boolean).join('、')
type Send = (action: CaseAction) => void

function EditCase({ detail, send }: { detail: CaseDetail; send: Send }) {
  const [draft, setDraft] = useState<CaseDraft>({
    author: '', symptom: detail.origin === 'desktop' ? '' : detail.title,
    cause: '', fix: '', evidence: '', limits: '', rag: false, sample_id: null,
    ...detail.draft, real_task: false,
  })
  const [confirm, setConfirm] = useState(false)
  const converting = !!destination(draft)
  const revoking = detail.status === 'ready'
  const eligible = !draft.sample_id || detail.samples.some(s => s.id === draft.sample_id && s.eligible)
  const valid = draft.author.trim() && draft.symptom.trim() && (!revoking || confirm)
    && (!converting || (eligible && draft.real_task && keys.every(key => draft[key].trim())))

  function save() {
    if (!valid) return
    const clean = { ...draft, real_task: converting && draft.real_task }
    for (const key of keys) clean[key] = clean[key].trim()
    send({ action: 'save', draft: clean })
  }

  return <>
    <p>仅记录已核实的事实，未知项留空。请勿填写个人资料、凭据、评测题面或参考答案。</p>
    <div className="case-grid">
      {keys.map(key => <label key={key}>{fields[key]}
        {key !== 'author' && key !== 'symptom' && !converting && <small>选填</small>}
        <input autoComplete="off" value={draft[key]} maxLength={key === 'author' ? 80 : 500}
          onInput={e => setDraft({ ...draft, [key]: e.currentTarget.value })} />
      </label>)}
    </div>
    <h3>转换方向</h3>
    <p>不选时只保存观察记录。选择转换须填全分析，并由另一人独立核验。</p>
    <label><input type="checkbox" checked={draft.rag}
      onChange={e => setDraft({ ...draft, rag: e.currentTarget.checked })} />整理为 RAG 知识文档</label>
    <label>关联 Gemma 训练样本
      <select value={draft.sample_id ?? ''} onChange={e => setDraft({ ...draft, sample_id: e.currentTarget.value || null })}>
        <option value="">不关联样本</option>
        {detail.samples.map(sample => <option key={sample.id} value={sample.id} disabled={!sample.eligible}>
          {sample.stage.toUpperCase()} · {sample.model} · {sample.id.slice(-8)} · {states[sample.state]}{!sample.eligible && '（不可选）'}
        </option>)}
      </select>
    </label>
    <p>只可选与本次错误直接相关、已通过审核的纠正样本，请在核验依据中说明关联。
      <a href="#datasets">查看训练样本 <ArrowUpRight size={14} /></a></p>
    {!eligible && <p role="alert">原样本已不可用，请重新选择。</p>}
    {converting && <label><input type="checkbox" checked={draft.real_task}
      onChange={e => setDraft({ ...draft, real_task: e.currentTarget.checked })} />已确认来自真实日常任务，排除了评测题与改写内容</label>}
    {revoking && <label><input type="checkbox" checked={confirm}
      onChange={e => setConfirm(e.currentTarget.checked)} />确认重新保存将撤销已核验的结果，已复制的文本需另行处理</label>}
    <button disabled={!valid} className="case-primary" onClick={save}>{converting ? '提交核验' : '保存观察记录'}</button>
  </>
}

function VerifyCase({ detail, approve, send }: { detail: CaseDetail; approve: boolean; send: Send }) {
  const [name, setName] = useState('')
  const [evidence, setEvidence] = useState('')
  const [independent, setIndependent] = useState(false)
  const [real, setReal] = useState(false)
  const reviewer = name.trim()
  const verification = evidence.trim()
  const self = reviewer && reviewer.normalize('NFKC').toLowerCase() === detail.draft?.author.normalize('NFKC').toLowerCase()
  const valid = reviewer && verification && (!approve || (independent && real && !self))
  const revoke = detail.status === 'ready'
  return <>
    <label>核验人<input autoComplete="off" maxLength={80} value={name} onInput={e => setName(e.currentTarget.value)} /></label>
    <label>{approve ? '核验方法与证据' : '处理理由'}
      <input autoComplete="off" maxLength={500} value={evidence} onInput={e => setEvidence(e.currentTarget.value)} /></label>
    {approve && <>
      {self && <p role="alert">核验人与分析人必须不同。</p>}
      <label><input type="checkbox" checked={independent} onChange={e => setIndependent(e.currentTarget.checked)} />
        已独立核对原因、解决方法、证据和所选去向{detail.gemma && '，并确认样本与本次错误直接相关'}</label>
      <label><input type="checkbox" checked={real} onChange={e => setReal(e.currentTarget.checked)} />
        已核实真实开发来源，排除了评测题与改写内容</label>
    </>}
    {!approve && revoke && <p>撤回后本页将不再提供原结果，已复制的文本需另行处理。</p>}
    <button className={approve ? 'case-primary' : 'case-danger'} disabled={!valid} onClick={() => valid && send(approve
      ? { action: 'approve', reviewer, verification, independent: true, real_task: true }
      : { action: 'dismiss', reviewer, verification })}>
      {approve ? '核验通过并生成文本' : revoke ? '确认撤回' : '确认忽略'}
    </button>
  </>
}

function CopyResult({ detail, field }: { detail: CaseDetail; field: 'rag_document' | 'training_json' }) {
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const pending = useRef<AbortController | null>(null)
  useEffect(() => () => pending.current?.abort(), [])
  const value = detail[field]
  if (!value) return null
  async function copy() {
    if (pending.current) return
    const controller = new AbortController()
    pending.current = controller
    setBusy(true)
    setNotice('')
    try {
      const latest = await loadCase(detail, AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]))
      if (controller.signal.aborted) return
      if (!value || latest[field] !== value) throw new Error()
      try {
        await navigator.clipboard.writeText(value)
        setNotice('已复制')
      } catch {
        setNotice('剪贴板不可用，请手动选择文本。')
      }
    } catch {
      setNotice('结果无法核实，请刷新列表。')
    } finally {
      pending.current = null
      setBusy(false)
    }
  }
  return <section>
    <div className="case-heading">
      <h3>{field === 'rag_document' ? 'RAG 知识文档' : 'Gemma 训练样本 JSON'}</h3>
      <button className="outline" disabled={busy} onClick={copy}><Copy size={14} />复制文本</button>
    </div>
    {notice && <p role="status">{notice}</p>}
    <pre>{value}</pre>
  </section>
}

export function CaseReview({ detail, saved, saving }: {
  detail: CaseDetail; saved: (message: string) => void; saving: (flag: boolean) => void
}) {
  const { draft, status, reviewer, verification } = detail
  const [mode, setMode] = useState(status === 'review' ? 'approve' : 'edit')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const locked = useRef(false)

  async function send(action: CaseAction) {
    if (locked.current) return
    locked.current = true
    setBusy(true)
    saving(true)
    setError('')
    try {
      const result = await reviewCase(detail, action, AbortSignal.timeout(15000))
      saved('案例已更新 · ' + caseStates[result.status])
    } catch (cause) {
      locked.current = !(cause instanceof CaseInputError)
      setError(cause instanceof Error ? cause.message : '结果未知，请刷新核对。')
    } finally {
      saving(false)
      setBusy(false)
    }
  }

  return <section className="case-analysis">
    {draft && <section>
      <h3>分析记录 · {draft.author}</h3>
      <dl className="case-fields">
        {keys.slice(1).filter(key => draft[key]).map(key =>
          <div key={key}><dt>{fields[key]}</dt><dd>{draft[key]}</dd></div>)}
        <dt>所选去向</dt><dd>{destination(draft) || '仅观察'}</dd>
        {draft.sample_id && <><dt>关联样本</dt><dd>{draft.sample_id} <a href="#datasets">查看训练样本</a></dd></>}
      </dl>
    </section>}
    {reviewer && <section>
      <h3>{status === 'ready' ? '已核验' : '已忽略'} · {reviewer}</h3>
      <p>{verification}</p>
    </section>}
    {status === 'ready' && !locked.current && <>
      <p>仅生成本机文本，尚未启动训练或写入 RAG 索引。</p>
      <CopyResult detail={detail} field="rag_document" />
      <CopyResult detail={detail} field="training_json" />
    </>}
    <fieldset disabled={locked.current} spellCheck={false}>
      <div className="case-actions">
        {status === 'review' && <button aria-pressed={mode === 'approve'} onClick={() => setMode('approve')}>独立核验</button>}
        <button aria-pressed={mode === 'edit'} onClick={() => setMode('edit')}>{draft ? '重新编辑' : '记录分析'}</button>
        {status !== 'dismissed' && <button aria-pressed={mode === 'dismiss'} onClick={() => setMode('dismiss')}>
          {status === 'ready' ? '撤回结果' : '忽略案例'}</button>}
      </div>
      {mode === 'edit' ? <EditCase detail={detail} send={send} />
        : <VerifyCase key={mode} detail={detail} approve={mode === 'approve'} send={send} />}
    </fieldset>
    {busy && <p role="status">正在提交…</p>}
    {error && <p role="alert">{error}</p>}
  </section>
}
