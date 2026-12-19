import { useEffect, useRef, useState } from 'react'
import {
  Circle, CircleAlert, CircleCheck, CircleCheckBig, Cpu, LoaderCircle, RefreshCw, Save, Terminal,
} from 'lucide-react'
import { isGemmaModel, readSettings, saveSettings, type ModelChoice, type Settings } from './model-settings'
import { useTaskRead } from './use-task-read'
import './model-settings.css'

function gemmaUnavailable(config: Settings, name: string | null) {
  if (!isGemmaModel(name)) return '未配置 Gemma 模型'
  if (!config.ollama_available) return 'Ollama 未连接'
  return config.models.includes(name) ? '' : '未找到本机模型'
}

function retrievalWarning(config: Settings, choice: ModelChoice) {
  const model = config.retrieval_override ?? choice.assistant_model
  if (!isGemmaModel(model)) return config.retrieval_override
    ? '请将单独指定的检索模型设为本机 Gemma。'
    : '如需启用，请在上方选择本机 Gemma 作为辅助模型。'
  const warning = gemmaUnavailable(config, model)
  return warning ? warning + '，请检查 Ollama 和检索模型后刷新设置。' : ''
}

function ModelOptions({ config, choice, disabled, onChange }: {
  config: Settings
  choice: ModelChoice
  disabled: boolean
  onChange: (choice: ModelChoice) => void
}) {
  const unavailable = gemmaUnavailable(config, config.gemma_model)
  const retrievalModel = config.retrieval_override ?? choice.assistant_model
  const warning = retrievalWarning(config, choice)
  const models = config.ollama_available ? config.models : []
  const current = config.assistant_model
  const missing = current && !models.includes(current)
  const status = !config.ollama_available ? 'Ollama 未连接'
    : models.length ? 'Ollama · ' + models.length + ' 个本机模型' : 'Ollama 暂无可用模型'
  return <>
    <section aria-labelledby="agent-label">
      <h2 id="agent-label">主 Agent</h2>
      <p>选择工作台处理新请求时默认使用的 Agent。</p>
      <div className="agent-choices">
        {(['codex', 'gemma'] as const).map(provider => {
          const gemma = provider === 'gemma'
          const active = choice.agent_provider === provider
          const Icon = gemma ? Cpu : Terminal
          const Indicator = active ? CircleCheck : Circle
          return <button key={provider} type="button" aria-pressed={active}
            disabled={disabled || (gemma && !!unavailable && config.agent_provider !== 'gemma')}
            onClick={() => onChange({ ...choice, agent_provider: provider })}>
            <span className="agent-icon"><Icon size={21} /></span>
            <span>
              <strong>{gemma ? '本机 Gemma' : 'Codex CLI'}</strong>
              {gemma && config.gemma_model && <code>{config.gemma_model}</code>}
              <small>{gemma ? '仅支持只读和受控测试' : '支持开发、测试和代码审查'}</small>
              {gemma && unavailable && <small className="model-warning">{unavailable}</small>}
            </span>
            <Indicator className="agent-selection" size={19} aria-hidden="true" />
          </button>
        })}
      </div>
    </section>
    <section aria-labelledby="assistant-label">
      <div className="summary">
        <h2 id="assistant-label">辅助模型</h2>
        <span className={'model-availability' + (models.length ? '' : ' model-warning')}>
          <i />{status}
        </span>
      </div>
      <p>用于需求整理、上下文摘要等 Web 辅助任务。单独指定了模型的任务沿用各自设置。</p>
      <select aria-labelledby="assistant-label" value={choice.assistant_model ?? ''}
        disabled={disabled || !models.length} onChange={event => {
          const name = event.currentTarget.value || null
          if (name === current || (name && models.includes(name))) onChange({ ...choice, assistant_model: name })
        }}>
        {current === null && <option value="">未设置</option>}
        {missing && <option value={current}>{current}（保留原设置）</option>}
        {models.map(name => <option key={name} value={name}>{name}</option>)}
      </select>
      {(!models.length || (missing && current === choice.assistant_model)) &&
        <p className="model-warning">
          {!config.ollama_available ? '请检查本机 Ollama 服务后刷新。'
            : missing ? '当前辅助模型不在本机列表中。' : '请在本机安装可对话的模型后刷新。'}
          可保留原辅助模型。
        </p>}
      <div className="retrieval-choice">
        <label>
          <input type="checkbox" checked={choice.gemma_retrieval} aria-describedby="retrieval-info"
            disabled={disabled || (!!warning && !choice.gemma_retrieval && !config.gemma_retrieval)}
            onChange={event => onChange({ ...choice, gemma_retrieval: event.currentTarget.checked })} />
          Gemma 辅助代码检索
        </label>
        <div id="retrieval-info">
          <p>仅用于 Codex 工作台请求。本机 Gemma 可筛选代码候选项和较长的多文件搜索结果。用相同参数再查可获取当前版本的未筛选结果。未勾选或筛选失败时沿用默认检索。</p>
          {retrievalModel && (config.retrieval_override || isGemmaModel(retrievalModel)) &&
            <p>{config.retrieval_override ? '单独指定' : '跟随辅助模型'} · <code>{retrievalModel}</code></p>}
          {warning && <p className="model-warning">{warning}
            {choice.gemma_retrieval && '也可取消勾选，恢复静态检索。'}</p>}
        </div>
      </div>
    </section>
  </>
}

export default function ModelSettings({ onSaved }: { onSaved: (revision: string) => void }) {
  const read = useTaskRead(readSettings, 0, '')
  const [saved, setSaved] = useState<Settings>()
  const [draft, setDraft] = useState<ModelChoice>()
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const pending = useRef<AbortController | null>(null)
  const config = saved ?? read.data
  const choice = draft ?? config
  const changed = choice?.agent_provider !== config?.agent_provider || choice?.assistant_model !== config?.assistant_model
    || choice?.gemma_retrieval !== config?.gemma_retrieval
  const invalidRetrieval = config && choice?.gemma_retrieval
    && (!config.gemma_retrieval || (!config.retrieval_override && choice.assistant_model !== config.assistant_model))
    && !!retrievalWarning(config, choice)
  useEffect(() => {
    const original = document.title
    document.title = '系统设置 · JobPilot'
    return () => {
      document.title = original
      pending.current?.abort()
    }
  }, [])

  function refresh() {
    if (pending.current || read.loading) return
    if (changed && !error && !window.confirm('刷新会放弃未保存的更改，继续刷新吗？')) return
    setSaved(undefined)
    setDraft(undefined)
    setError('')
    read.refresh()
  }

  async function save() {
    if (pending.current || !config || !choice || !changed || invalidRetrieval || error || read.failed || read.loading) return
    const controller = new AbortController()
    pending.current = controller
    setSaving(true)
    try {
      const result = await saveSettings(choice, config.revision,
        AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]))
      if (controller.signal.aborted) return
      setSaved(result)
      setDraft(undefined)
      onSaved(result.revision)
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : '保存结果未知，请刷新核对。')
    } finally {
      pending.current = null
      if (!controller.signal.aborted) setSaving(false)
    }
  }

  return <main className="model-settings" aria-label="系统设置">
    <div className="summary">
      <div>
        <h1>系统设置</h1>
        <p>保存后对新请求生效，不影响正在运行的任务和历史记录。</p>
      </div>
      <button className="outline" disabled={read.loading || saving} onClick={refresh}>
        <RefreshCw size={15} />刷新设置
      </button>
    </div>
    <div className="panel" aria-busy={read.loading || saving}>
      {read.loading ? <div className="settings-message" role="status"><LoaderCircle size={18} />正在读取模型设置…</div>
        : read.failed || !config || !choice ? <div className="settings-message danger-text" role="alert">
          <CircleAlert size={18} />{read.error instanceof Error ? read.error.message : '读取失败，请刷新设置。'}
        </div>
        : <>
          <ModelOptions config={config} choice={choice} disabled={saving || !!error} onChange={setDraft} />
          <div className="settings-actions">
            {error ? <span className="danger-text" role="alert"><CircleAlert size={16} />{error}</span>
              : <span role="status">
                {saving ? '正在保存…' : changed ? '有未保存的更改' : saved && <><CircleCheckBig size={16} />设置已保存</>}
              </span>}
            {error ? <button className="outline" onClick={refresh}>重新读取</button> : <>
              {changed && <button className="outline" disabled={saving} onClick={() => setDraft(undefined)}>撤销更改</button>}
              <button className="settings-save" disabled={!changed || saving || invalidRetrieval} onClick={save}>
                <Save size={15} />{saving ? '保存中…' : '保存设置'}
              </button>
            </>}
          </div>
        </>}
    </div>
  </main>
}
