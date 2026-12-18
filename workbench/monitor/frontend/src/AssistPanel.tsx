import { useEffect, useRef, useState } from 'react'
import {
  BookOpenCheck, Check, ClipboardList, Copy, Cpu, FileText, ListChecks, LoaderCircle,
  MessageSquareText, ScanText, Search, Sparkles, Telescope, Trash2, type LucideIcon,
} from 'lucide-react'
import {
  assistTasks, inputLimit, readAssistConfig, runAssist, type AssistResult, type AssistTask,
} from './assist-api'
import { duration } from './labels'
import { useTaskRead } from './use-task-read'
import './assist.css'

type TaskGuide = { name: string; icon: LucideIcon; hint: string; sample: string }
const guides: Record<AssistTask, TaskGuide> = {
  intent: {
    name: '意图初筛', icon: MessageSquareText,
    hint: '初步判断用户意图，标出需要澄清的地方。初筛结果不授予执行权限。',
    sample: '先讨论一下把待办列表按优先级排序的做法，暂时不要改代码。',
  },
  requirements: {
    name: '需求整理', icon: ListChecks,
    hint: '整理目标、限制和待确认项，方便核对需求范围。',
    sample: '给评测记录加日期筛选，只做桌面端，不改接口。默认显示几天还没定。',
  },
  summary: {
    name: '上下文摘要', icon: FileText,
    hint: '归纳对话中的最新决定、进展和未决事项。',
    sample: '用户说先做 CSV 导入。开发者回复预检已通过，还未写入。用户补充先保留原题，等确认后再追加。',
  },
  logs: {
    name: '日志摘录', icon: ScanText,
    hint: '从脱敏日志中摘录关键事实，核对状态和缺失的证据。',
    sample: '10:00 收到导入请求 R7。\n10:01 完成预检，共 20 行。\n10:02 等待用户确认，未写入。',
  },
  retrieval: {
    name: '检索词提取', icon: Search,
    hint: '生成可用于搜索的关键词。此处不会查询知识库或访问网络。',
    sample: '想查找本地评测在题库版本变化后不能合并趋势的相关设计说明。',
  },
  examples: {
    name: '评测数据整理', icon: BookOpenCheck,
    hint: '把场景和预期行为整理成评测草稿。结果不会自动写入题库。',
    sample: '用户连续点击两次开始评测。预期只启动一次任务，第二次点击不会重复调用模型。',
  },
}

function CopyResult({ result }: { result: AssistResult }) {
  const [state, setState] = useState('复制结果')
  async function copy() {
    setState('复制中')
    try {
      await navigator.clipboard.writeText(result.fields.map(f => f.label + '\n' + f.value).join('\n\n'))
      setState('已复制')
    } catch {
      setState('请手动复制')
    }
  }
  return <button className="outline" disabled={state === '复制中'} onClick={copy}>
    {state === '已复制' ? <Check size={15} /> : <Copy size={15} />}
    <span aria-live="polite">{state}</span>
  </button>
}

export default function AssistPanel() {
  const config = useTaskRead(readAssistConfig, 0, '')
  const [task, setTask] = useState<AssistTask>('intent')
  const [text, setText] = useState('')
  const [result, setResult] = useState<AssistResult>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const pending = useRef<AbortController | null>(null)
  const guide = guides[task]
  const model = config.data?.models[task]
  const length = [...text].length
  const invalid = length > inputLimit ? '请缩短原文' : text.includes('\0') ? '请移除空字符' : ''
  const canSubmit = !!model && !!text.trim() && !invalid && !busy

  useEffect(() => {
    const original = document.title
    document.title = '辅助任务 · JobPilot'
    return () => {
      pending.current?.abort()
      document.title = original
    }
  }, [])
  function edit(value: string) {
    setText(value)
    setError('')
    setResult(undefined)
  }
  function choose(next: AssistTask) {
    if (task === next || pending.current) return
    edit(text === guide.sample ? '' : text)
    setTask(next)
  }
  async function generate() {
    if (!canSubmit || pending.current) return
    const controller = new AbortController()
    pending.current = controller
    setBusy(true)
    setResult(undefined)
    setError('')
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(150000)])
      const response = await runAssist(task, text, signal)
      if (!controller.signal.aborted) setResult(response)
    } catch (err) {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : '生成失败，请检查本机服务。')
    } finally {
      pending.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  return <main className="assist" aria-label="辅助任务">
    <div className="summary">
      <div className="row">
        <h1>辅助任务</h1>
        {model && <span className="assist-model" title={model}>
          <Cpu size={15} />本机 · {model === 'gemma4:12b' ? 'Gemma 4 12B' : model}
        </span>}
        {config.loading && <span role="status">正在读取模型配置…</span>}
      </div>
      <span>开发与决策由 Codex 负责，此处仅生成参考内容。</span>
    </div>
    {config.failed && !config.loading && <div className="notice row" role="alert">
      无法读取本机模型配置。<button className="link" onClick={config.refresh}>重新读取</button>
    </div>}
    <div className="assist-picks panel" role="group" aria-label="任务类型">
      {assistTasks.map(id => {
        const { name, icon: Icon } = guides[id]
        return <button key={id} aria-pressed={task === id} disabled={busy} onClick={() => choose(id)}>
          <Icon size={17} />{name}
        </button>
      })}
    </div>
    <div className="assist-work">
      <section className="panel" aria-label="输入原文">
        <div className="panel-bar">
          <h2><ClipboardList /><label htmlFor="assist-text">输入原文</label></h2>
          {text ? <button className="link" onClick={() => edit('')} disabled={busy}>
            <Trash2 size={14} />清空
          </button> : <button className="link" onClick={() => edit(guide.sample)}>填入示例</button>}
        </div>
        <textarea id="assist-text" placeholder={'输入或粘贴用于' + guide.name + '的内容…'}
          autoComplete="off" spellCheck={false} readOnly={busy} value={text}
          onChange={e => edit(e.target.value)} aria-describedby="assist-count" aria-invalid={!!invalid} />
        <div className="assist-actions">
          <span id="assist-count" className={invalid ? 'assist-over' : ''}>
            {length} / {inputLimit} 字{invalid && '，' + invalid}
          </span>
          <button className="assist-run" disabled={!canSubmit} onClick={generate}>
            <Sparkles size={16} />{busy ? '生成中…' : '生成结果'}
          </button>
        </div>
      </section>
      <section className="panel" aria-label="辅助结果" aria-busy={busy}>
        <div className="panel-bar">
          <h2><guide.icon />{guide.name}结果</h2>
          {result && <CopyResult result={result} />}
        </div>
        {result ? <>
          <dl>{result.fields.map(f => <div key={f.label}><dt>{f.label}</dt><dd>{f.value}</dd></div>)}</dl>
          <div className="assist-actions" role="status">
            <span>{result.model}</span><span>用时 {duration(result.elapsed_ms)}</span>
          </div>
        </> : <div className="assist-empty" role={error ? 'alert' : 'status'}>
          {busy ? <><LoaderCircle className="assist-spin" />正在本机生成，请稍候…</>
            : error ? <div className="notice">{error}</div>
              : <><Telescope size={30} /><strong>等待生成</strong><span>{guide.hint}</span></>}
        </div>}
      </section>
    </div>
    <span>请先移除密钥和个人信息。离开本页会清空输入和结果。</span>
  </main>
}
