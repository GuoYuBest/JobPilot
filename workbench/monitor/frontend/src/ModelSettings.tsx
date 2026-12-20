import { useEffect, useRef, useState } from 'react'
import {
  Circle, CircleAlert, CircleCheck, CircleCheckBig, Cpu, LoaderCircle, RefreshCw, Save, Terminal,
} from 'lucide-react'
import {
  isGemmaModel, readSettings, sameStages, saveSettings, stageKeys,
  type ModelChoice, type Settings, type StageKey,
} from './model-settings'
import { useTaskRead } from './use-task-read'
import './model-settings.css'

function gemmaUnavailable(config: Settings, name: string | null) {
  if (!isGemmaModel(name)) return '未配置 Gemma 模型'
  if (!config.ollama_available) return 'Ollama 未连接'
  return config.models.includes(name) ? '' : '未找到本机模型'
}

const stages: Record<StageKey, [string, string]> = {
  a: ['需求语义检索', '从需求中提取并扩展检索词'],
  b: ['代码精准定位', '定位目标函数、类或接口'],
  c: ['搜索结果精简', '筛选较长的多文件搜索结果'],
  d: ['关联代码选取', '选取调用方、依赖和相关测试'],
  e: ['多角色选材', '按各角色的职责选择代码证据'],
  f: ['交接补全', '从候选中补选交接遗漏的证据'],
  g: ['工具结果精简', '精简补读、差异和成功测试回执'],
  h: ['角色交接压缩', '精简角色间传递的技术说明'],
  i: ['历史上下文压缩', '为可追溯的历史对话生成摘要'],
}

function canEnable(config: Settings, choice: ModelChoice, key: StageKey) {
  const override = key === 'i' ? config.summary_override : config.retrieval_override
  const model = override ?? choice.assistant_model
  if (config.gemma_stages[key] && model === (override ?? config.assistant_model)) return true
  return !gemmaUnavailable(config, model)
}

type OptionsProps = {
  config: Settings
  choice: ModelChoice
  disabled: boolean
  onChange: (choice: ModelChoice) => void
}

function StageOptions({ config, choice, disabled, onChange }: OptionsProps) {
  const selected = choice.gemma_stages
  const count = stageKeys.filter(key => selected[key]).length
  const canSelectAll = stageKeys.every(key => canEnable(config, choice, key))
  const retrieval = config.retrieval_override ?? choice.assistant_model
  const summary = config.summary_override ?? choice.assistant_model
  const groups = retrieval === summary ? [['A–I', retrieval]] : [['A–H', retrieval], ['I', summary]]

  function setAll(checked: boolean) {
    const next = { ...selected }
    for (const key of stageKeys) next[key] = checked
    onChange({ ...choice, gemma_stages: next })
  }

  return <section aria-labelledby="stage-label">
    <div className="summary">
      <h2 id="stage-label">Gemma 辅助环节</h2>
      <div className="stage-actions">
        <span aria-live="polite">已选 {count} / {stageKeys.length}</span>
        <button type="button" disabled={disabled || !canSelectAll || count === stageKeys.length}
          onClick={() => setAll(true)}>全选</button>
        <button type="button" disabled={disabled || !count} onClick={() => setAll(false)}>全不选</button>
      </div>
    </div>
    <p>Codex 工作台按需使用本机 Gemma 处理勾选的环节，未勾选的环节沿用默认流程。</p>
    <div className="stage-grid">
      {stageKeys.map(key => {
        const [title, description] = stages[key]
        return <label key={key}>
          <input type="checkbox" checked={selected[key]} name={key}
            aria-label={key.toUpperCase() + ' ' + title} aria-describedby={'stage-' + key}
            disabled={disabled || (!selected[key] && !canEnable(config, choice, key))}
            onChange={event => onChange({ ...choice, gemma_stages: { ...selected, [key]: event.currentTarget.checked } })} />
          <span>
            <strong><b>{key.toUpperCase()}</b>{title}</strong>
            <small id={'stage-' + key}>{description}</small>
          </span>
        </label>
      })}
    </div>
    <div className="stage-models">
      {groups.map(([range, model]) => {
        const warning = gemmaUnavailable(config, model)
        return <span key={range}>{range} · <code>{model ?? '未设置'}</code>
          {warning && <span className="model-warning">（{warning}）</span>}
        </span>
      })}
      <span>G–I 调用失败时停止处理。</span>
    </div>
    {!canSelectAll && <p className="model-warning">如需启用不可用的环节，请检查本机 Gemma 型号和 Ollama 连接。也可取消勾选。</p>}
  </section>
}

function ModelOptions({ config, choice, disabled, onChange }: OptionsProps) {
  const unavailable = gemmaUnavailable(config, config.gemma_model)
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
    </section>
    <StageOptions config={config} choice={choice} disabled={disabled} onChange={onChange} />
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
    || (config && choice && !sameStages(choice.gemma_stages, config.gemma_stages))
  const invalidStages = config && choice && stageKeys.some(key => choice.gemma_stages[key] && !canEnable(config, choice, key))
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
    if (pending.current || !config || !choice || !changed || invalidStages || error || read.failed || read.loading) return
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
              <button className="settings-save" disabled={!changed || saving || invalidStages} onClick={save}>
                <Save size={15} />{saving ? '保存中…' : '保存设置'}
              </button>
            </>}
          </div>
        </>}
    </div>
  </main>
}
