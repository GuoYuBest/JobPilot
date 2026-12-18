import { useEffect, useRef, useState, type FormEvent } from 'react'
import { X } from 'lucide-react'
import { previewQuestions, type Dataset, type Library, type Question } from './quiz-api'
import { bankIssue, csvTemplate, downloadText, fileLimit, fileLimitMiB, splitKeywords, upsert } from './question-bank'

export type Editor = { type: 'create' | 'rename' | 'import' } | { type: 'question'; item?: Question }
type Props = {
  editor: Editor
  library: Library
  bank?: Dataset
  saving: boolean
  error: string
  close: () => void
  save: (bank: Dataset, selected?: string) => Promise<void>
}
const titles = { create: '新建题库', rename: '重命名题库', import: '批量导入', question: '新增题目' }

export function BankEditor(props: Props) {
  const { editor, bank, saving, close } = props
  const ref = useRef<HTMLDialogElement>(null)
  const item = editor.type === 'question' ? editor.item : undefined
  const title = item ? '编辑题目' : titles[editor.type]
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return <dialog ref={ref} className="bank-editor" aria-label={title} onCancel={event => {
    event.preventDefault()
    if (!saving) close()
  }}>
    <div className="panel-bar">
      <h2>{title}</h2>
      <button className="icon-button" aria-label="关闭" disabled={saving} onClick={close}><X /></button>
    </div>
    {editor.type === 'import' ? <ImportForm {...props} />
      : editor.type === 'question' && bank ? <QuestionForm {...props} bank={bank} item={item} />
      : <NameForm {...props} />}
  </dialog>
}

function Actions({ saving, error, close, label = '保存', disabled }: Pick<Props, 'saving' | 'error' | 'close'> & {
  label?: string; disabled?: boolean
}) {
  return <>
    {error && <div className="notice" role="alert">{error}</div>}
    <div className="row bank-actions">
      <button type="button" className="outline" disabled={saving} onClick={close}>取消</button>
      <button type="submit" className="bank-primary" disabled={saving || disabled}>{saving ? '保存中…' : label}</button>
    </div>
  </>
}

function NameForm(props: Props) {
  const { bank, editor, saving, save } = props
  const original = editor.type === 'rename' ? bank : undefined
  const [name, setName] = useState(original?.name ?? '')
  return <form onSubmit={event => {
    event.preventDefault()
    void save({ id: original?.id ?? crypto.randomUUID(), name: name.trim(), questions: original?.questions ?? [] })
  }}>
    <label>题库名称<input type="text" disabled={saving} required maxLength={60} value={name} placeholder="例如，开发回归评测"
      onChange={event => setName(event.target.value)} /></label>
    <Actions {...props} disabled={!name.trim() || name.trim() === original?.name} />
  </form>
}

function QuestionForm(props: Props & { bank: Dataset; item?: Question }) {
  const { bank, item, save, saving } = props
  const [draft, setDraft] = useState(item ?? { question: '', answer: '', category: '自定义', source: '' })
  const [keywords, setKeywords] = useState(item?.keywords.join('\n') ?? '')
  const [problem, setProblem] = useState('')
  function submit(event: FormEvent) {
    event.preventDefault()
    const { question, answer, category, source } = draft
    if (![question, answer].every(text => /[\u3400-\u9fff]/u.test(text))) {
      setProblem('题目和标准答案都需要包含中文。')
      return
    }
    const groups = splitKeywords(keywords)
    if (groups.length > 12 || groups.some(word => [...word].length > 80 || word.split('|').some(s => !s.trim()))) {
      setProblem('最多 12 组要点，每组最多 80 字，同义词不能为空。')
      return
    }
    const next: Question = {
      id: item?.id ?? crypto.randomUUID(), category: category.trim(), question: question.trim(),
      answer: answer.trim(), keywords: groups, source: source.trim(),
    }
    setProblem('')
    void save({ ...bank, questions: upsert(bank.questions, next) }, next.id)
  }
  return <form onSubmit={submit}>
    <fieldset disabled={saving}>
      <div className="row">
        <label>分类<input type="text" value={draft.category} required maxLength={32} list="bank-categories"
          onChange={e => setDraft({ ...draft, category: e.target.value })} /></label>
        <datalist id="bank-categories">
          {[...new Set(bank.questions.map(q => q.category))].map(name => <option key={name} value={name} />)}
        </datalist>
        <label>来源（选填）<input type="text" value={draft.source} maxLength={120} placeholder="例如，问题编号或提交记录"
          onChange={e => setDraft({ ...draft, source: e.target.value })} /></label>
      </div>
      <label>题目<textarea value={draft.question} required rows={3} maxLength={1000} placeholder="用中文描述要验证的问题"
        onChange={e => setDraft({ ...draft, question: e.target.value })} /></label>
      <label>标准答案<textarea value={draft.answer} required rows={5} maxLength={2000} placeholder="用中文写明预期处理和判断依据"
        onChange={e => setDraft({ ...draft, answer: e.target.value })} /></label>
      <label>评分要点（选填）<textarea rows={2} value={keywords} placeholder="请求编号|请求ID&#10;暂停状态"
        onChange={e => setKeywords(e.target.value)} /></label>
      <small>每行一组，也可用分号分隔。组内用 | 分隔同义词。所有组均命中才通过，留空则匹配标准答案全文。</small>
    </fieldset>
    <Actions {...props} error={problem || props.error} disabled={!draft.category.trim() || !draft.question.trim() || !draft.answer.trim()} />
  </form>
}

type Format = 'csv' | 'json' | 'jsonl'
const placeholders = {
  csv: csvTemplate,
  json: '[{"question":"如何定位任务？","answer":"核对完整请求编号。","category":"回归验证","keywords":["请求编号"]}]',
  jsonl: '{"inputs":{"question":"如何定位任务？"},"outputs":{"answer":"核对完整请求编号。"},"metadata":{"keywords":["请求编号"]}}',
}

function ImportForm(props: Props) {
  const { bank, library, saving, save } = props
  const [mode, setMode] = useState(bank ? 'append' : 'new')
  const [name, setName] = useState('')
  const [format, setFormat] = useState<Format>('json')
  const [text, setText] = useState('')
  const [loading, setLoading] = useState(false)
  const [preview, setPreview] = useState<Question[]>()
  const [problem, setProblem] = useState('')
  const create = mode === 'new' || !bank
  const next = preview && {
    id: create ? '' : bank.id,
    name: create ? name.trim() : bank.name,
    questions: bank && mode === 'append' ? [...bank.questions, ...preview] : preview,
  }
  const issue = next && bankIssue(library.banks, next)

  function reset() {
    setProblem('')
    setPreview(undefined)
  }
  async function load(file: File) {
    reset()
    setText('')
    setLoading(true)
    try {
      const ext = file.name.split('.').pop()?.toLowerCase()
      if (ext !== 'csv' && ext !== 'json' && ext !== 'jsonl') { setProblem('仅支持 CSV、JSON 或 JSONL 文件。'); return }
      if (file.size > fileLimit) { setProblem(`文件超过 ${fileLimitMiB} MiB，请分批导入。`); return }
      const content = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
      setFormat(ext)
      setText(content)
      if (!content.trim()) setProblem('文件内容为空。')
    } catch {
      setProblem('文件读取失败，请使用 UTF-8 文本文件。')
    } finally {
      setLoading(false)
    }
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (loading || saving) return
    if (next && preview) {
      if (issue) return
      if (mode === 'replace' && bank?.questions.length && !window.confirm(
        '将用 ' + preview.length + ' 道题替换「' + bank.name + '」原有的 ' + bank.questions.length + ' 道题。确认继续？',
      )) return
      await save({ ...next, id: next.id || crypto.randomUUID() }, preview[0].id)
      return
    }
    if (new Blob([text]).size > fileLimit) { setProblem(`内容超过 ${fileLimitMiB} MiB，请分批导入。`); return }
    setLoading(true)
    setProblem('')
    try {
      const items = await previewQuestions(format, text)
      if (items.length) setPreview(items)
      else setProblem('没有可导入的题目。')
    } catch (error) {
      setProblem(error instanceof Error ? error.message : '预检失败，请检查格式或网络。')
    } finally {
      setLoading(false)
    }
  }
  return <form onSubmit={submit}>
    <fieldset disabled={loading || saving}>
      <div className="row">
        <label>导入方式<select value={mode} onChange={e => setMode(e.target.value)}>
          {bank && <option value="append">追加到当前题库</option>}
          <option value="new">导入新题库</option>
          {bank && <option value="replace">替换当前题库</option>}
        </select></label>
        {create ? <label>题库名称<input type="text" maxLength={60} required value={name} onChange={e => setName(e.target.value)} /></label>
          : <label>目标题库<input readOnly value={bank.name} /></label>}
      </div>
      <div className="row bank-import-file">
        <label>文件格式<select value={format} onChange={e => { reset(); setFormat(e.target.value as Format) }}>
          <option value="json">JSON</option><option value="jsonl">JSONL</option><option value="csv">CSV</option>
        </select></label>
        <label>选择文件（UTF-8，最多 {fileLimitMiB} MiB）<input type="file" accept=".json,.jsonl,.csv"
          onChange={event => {
            const file = event.target.files?.[0]
            if (file) void load(file)
          }} /></label>
      </div>
      <label>文件内容或粘贴文本<textarea rows={5} required value={text} placeholder={placeholders[format]}
        onChange={e => { reset(); setText(e.target.value) }} /></label>
      <small>支持 JSON 数组、逐行 JSON 及 LangSmith 的 inputs / outputs 字段。题目和标准答案须包含中文。请勿导入凭据或个人信息。
        <button type="button" className="link" onClick={() => downloadText('题库模板.csv', '\uFEFF' + csvTemplate)}>下载 CSV 模板</button>
      </small>
      {preview && next && <section className="bank-preview">
        <strong>预检 {preview.length} 道 · 导入后共 {next.questions.length} 道</strong>
        <div>{preview.map((q, index) => <details key={q.id}>
          <summary>{index + 1}. {q.question}</summary>
          <p>{q.category} · {q.answer}</p>
          {q.keywords.length > 0 && <p>评分要点　{q.keywords.join('；')}</p>}
          {q.source && <p>来源　{q.source}</p>}
        </details>)}</div>
      </section>}
    </fieldset>
    <Actions {...props} disabled={!text.trim() || loading || !!issue}
      label={loading ? '处理中…' : preview ? '确认导入' : '预检题目'} error={problem || issue || props.error} />
  </form>
}
