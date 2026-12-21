import { useRef, useState } from 'react'
import { InvalidReviewError, reviewCandidate, type CandidateDetail, type ReviewAction } from './candidate-api'

const reasons: Record<string, string> = {
  preflight: '调用前检查失败', service: '模型服务异常', response: '响应异常', json: 'JSON 格式错误',
  model: '无法核实响应模型，仅可查看或拒绝此样本。', truncated: '答复达到长度上限',
  empty: '空白答复', unexpected: '响应包含非预期工具调用或推理内容',
  duplicate: '编号重复', range: '编号越界', schema: '输出不符合约束', unknown: '原因未知',
}
const results = { passed: '通过', failed: '未通过', unknown: '暂无法判断' }
const actions = { propose: '提交纠正', verify: '独立核验', reject: '拒绝样本' }

function canKeepAnswer(detail: CandidateDetail) {
  return detail.origin === 'desktop' && detail.source.result.status === 'success'
}

function actionName(detail: CandidateDetail, key: ReviewAction['action']) {
  return key === 'propose' && canKeepAnswer(detail) ? '提交答案' : actions[key]
}

function answerHint({ stage, source }: CandidateDetail) {
  if (stage === 'i') return '填写摘要正文，遵守系统提示中的长度上限。'
  if (stage === 'a') return '填写 JSON 检索词数组，最多 8 个不重复的词。'
  if (stage === 'e' || stage === 'de' || (stage === 'd' && 'provided' in source.candidate)) {
    return '填写含 planning、development、testing、review 的 JSON 对象。每组最多 3 个编号，排除已提供项。'
  }
  return '填写 JSON 编号数组，从 1 开始，最多 3 个不重复的编号。'
}

function Evidence({ detail }: { detail: CandidateDetail }) {
  const { candidate, result, uses, feedback, metadata, request_id } = detail.source
  const [system, input, answer] = result.messages
  const { candidates, originals, ...context } = candidate
  const { desktop } = feedback
  const { messages: _, ...outcome } = result
  return <>
    <p>配置模型 {detail.model} · 请求 {request_id}</p>
    {result.status === 'failed' &&
      <p className="sample-failure">调用失败 · {reasons[result.reason ?? 'unknown'] ?? '原因未知'}</p>}
    <details><summary>系统提示</summary><pre>{system.content}</pre></details>
    <h3>原始输入</h3>
    <pre>{input.content}</pre>
    <h3>原始答复</h3>
    {!answer ? <p>未收到答复，无法提交纠正或核验。</p> : <>
      {!answer.content.trim() && <p>收到空白答复（{answer.content.length} 个字符）</p>}
      <pre>{answer.content}</pre>
    </>}
    {candidates.length > 0 && <details>
      <summary>候选材料 · {candidates.length} 项</summary>
      {Array.isArray(candidate.provided) && <p>已提供编号 {candidate.provided.join('、')}</p>}
      {candidates.map((part, index) => <div key={index}>
        <h3>#{index + 1} {originals ? '模型预览' : '候选内容'}</h3><pre>{part}</pre>
        {originals && <><h3>#{index + 1} 原文</h3><pre>{originals[index]}</pre></>}
      </div>)}
    </details>}
    {desktop ? <section>
      <h3>桌面 Codex 报告的实际使用材料</h3>
      <p>这些记录仅供参考，请根据任务和当时的候选内容独立判断正确答案。</p>
      <pre>{desktop.used.map(n => '#' + n + ' ' + candidates[n - 1]).join('\n') || '未用到候选列表中的材料'}</pre>
      <p>{desktop.outside ? '使用了候选以外的材料，详见开发记录。' : '未使用候选以外的材料。'}</p>
      <h3>开发记录</h3><pre>{desktop.development}</pre>
      <h3>测试记录</h3><pre>{desktop.testing}</pre>
      <h3>审查记录</h3><pre>{desktop.review}</pre>
    </section> : <details><summary>使用记录与返修证据</summary>
      <h3>使用记录</h3><pre>{JSON.stringify(uses, null, 2)}</pre>
      <h3>任务反馈与关联回执</h3><pre>{JSON.stringify(feedback, null, 2)}</pre>
    </details>}
    <details><summary>来源与输出约束</summary>
      <pre>{JSON.stringify({ id: detail.id, metadata, candidate: context, result: outcome }, null, 2)}</pre>
    </details>
    <details><summary>审核历史 · {detail.history.length} 条</summary>
      {detail.history.map(({ current_source, review }, index) => <div key={index}>
        <h3>{index + 1} · {actionName(detail, review.action)} · {current_source ? '当前来源' : '旧来源，已失效'}</h3>
        <pre>{JSON.stringify(review, null, 2)}</pre>
      </div>)}
    </details>
  </>
}

type Verification = Extract<ReviewAction, { action: 'verify' }>
type Mode = ReviewAction['action']

function ReviewForm({ detail, mode, submit, disabled }: {
  detail: CandidateDetail; mode: Mode; submit: (action: ReviewAction) => void; disabled: boolean
}) {
  const [name, setName] = useState('')
  const [reason, setReason] = useState('')
  const keepable = canKeepAnswer(detail)
  const [answer, setAnswer] = useState(keepable ? detail.source.result.messages[2].content : '')
  const [method, setMethod] = useState('')
  const [evidence, setEvidence] = useState('')
  const [result, setResult] = useState<Verification['result']>('unknown')
  const [independent, setIndependent] = useState(false)
  const [realTask, setRealTask] = useState(false)
  const { version } = detail
  const revoke = detail.state === 'approved'
  const reasonLabel = mode === 'propose' ? (keepable ? '提案依据' : '纠正依据') : (revoke ? '撤销理由' : '拒绝理由')
  const submitLabel = {
    verify: '提交核验', propose: keepable ? '保存提案' : '保存纠正', reject: revoke ? '确认撤销' : '确认拒绝',
  }
  const ready = name.trim() && (mode === 'verify'
    ? method.trim() && evidence.trim() && (result !== 'passed' || (independent && realTask))
    : reason.trim() && (mode === 'reject' || answer.trim()))

  function send() {
    if (!ready || disabled) return
    if (mode === 'propose') submit({ action: mode, version, author: name, reason, answer })
    else if (mode === 'reject') submit({ action: mode, version, reviewer: name, reason })
    else submit({ action: mode, version, reviewer: name, method, evidence, result, independent, real_task: realTask })
  }

  return <fieldset disabled={disabled} autoCapitalize="off">
    <label>{mode === 'propose' ? '提案人' : '审核人'}
      <input autoComplete="off" maxLength={80} value={name} onInput={e => setName(e.currentTarget.value)} />
    </label>
    {mode === 'verify' ? <>
      <label>核验方法<input autoComplete="off" value={method} onInput={e => setMethod(e.currentTarget.value)} /></label>
      <label>核验证据<textarea rows={3} value={evidence} placeholder="记录可回查的依据及核验结果"
        onInput={e => setEvidence(e.currentTarget.value)} /></label>
      <label>核验结论<select value={result} onChange={e => setResult(e.currentTarget.value as Verification['result'])}>
        {Object.entries(results).map(([key, label]) => <option value={key} key={key}>{label}</option>)}
      </select></label>
      <label><input type="checkbox" checked={independent} onChange={e => setIndependent(e.currentTarget.checked)} />
        我与提案人不同，已独立核对原始输入、提案答案和证据</label>
      <label><input type="checkbox" checked={realTask} onChange={e => setRealTask(e.currentTarget.checked)} />
        已确认来自真实日常任务，排除评测题、参考答案及其改写</label>
      <p>通过须确认以上两项。未通过将拒绝样本，暂无法判断会保留待审核状态。</p>
    </> : <>
      {mode === 'propose' && <label>正确答案
        <p>{answerHint(detail)} {keepable ? '已填入原答复，请核对后保留或纠正，并说明依据。' : '请填写与原答复不同的内容。'}</p>
        <textarea rows={4} value={answer} onInput={e => setAnswer(e.currentTarget.value)} />
      </label>}
      <label>{reasonLabel}
        <textarea rows={3} value={reason} onInput={e => setReason(e.currentTarget.value)} /></label>
    </>}
    <button className={'sample-submit ' + mode} disabled={!ready || disabled} onClick={send}>
      {submitLabel[mode]}
    </button>
  </fieldset>
}

export function SampleReview({ detail, onSaving, onSaved }: {
  detail: CandidateDetail; onSaving: (value: boolean) => void; onSaved: (message: string) => void
}) {
  const proposal = [...detail.history].reverse().find(h => h.current_source && h.review.action === 'propose')?.review
  const { result } = detail.source
  const canReview = result.messages.length === 3 && result.reason !== 'model'
  const modes: Mode[] = []
  if (canReview && detail.state !== 'approved') {
    if (detail.state === 'pending' && proposal?.action === 'propose') modes.push('verify')
    modes.push('propose')
  }
  if (detail.state !== 'rejected') modes.push('reject')
  const [mode, setMode] = useState(modes[0])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const locked = useRef(false)

  async function submit(action: ReviewAction) {
    if (locked.current) return
    locked.current = true
    setError('')
    setBusy(true)
    onSaving(true)
    try {
      await reviewCandidate(detail, action, AbortSignal.timeout(15000))
      onSaved(action.action === 'verify' ? '已记录核验结论 · ' + results[action.result]
        : action.action === 'propose' ? '提案已保存，请由另一人核验。'
        : detail.state === 'approved' ? '已撤销通过。' : '已拒绝样本。')
    } catch (cause) {
      locked.current = !(cause instanceof InvalidReviewError)
      setError(cause instanceof Error ? cause.message : '结果未知，请刷新列表后核对。')
    } finally {
      setBusy(false)
      onSaving(false)
    }
  }

  return <>
    <Evidence detail={detail} />
    {canReview && proposal?.action === 'propose' && detail.state !== 'rejected' && <section className="sample-proposal">
      <h3>{detail.state === 'approved' ? '已通过的' : '待核验的'}{canKeepAnswer(detail) ? '提案答案' : '纠正答案'} · {proposal.author}</h3>
      <pre>{proposal.answer}</pre>
      <h3>{canKeepAnswer(detail) ? '提案依据' : '纠正依据'}</h3><pre>{proposal.reason}</pre>
    </section>}
    {detail.state === 'rejected' && <p>当前样本已拒绝，历史核验结论不再生效。</p>}
    {modes.length > 0 && <div className="sample-editor" autoCorrect="off" spellCheck={false}>
      <div className="sample-modes">
        {modes.map(key => <button key={key} disabled={locked.current} aria-pressed={mode === key}
          onClick={() => { setMode(key); setError('') }}>
          {key === 'reject' && detail.state === 'approved' ? '撤销通过' : actionName(detail, key)}
        </button>)}
      </div>
      <ReviewForm key={mode} mode={mode} detail={detail} submit={submit} disabled={locked.current} />
      {busy && <p role="status">正在提交，请勿重复操作…</p>}
      {error && <p role="alert">{error}</p>}
    </div>}
  </>
}
