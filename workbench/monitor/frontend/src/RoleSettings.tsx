import { useEffect, useRef, useState } from 'react'
import { request, validText } from './json-request'
import { useTaskRead } from './use-task-read'
import { isObject } from './workflow'

const settingsPath = '/api/agent-settings'
const labels = { low: '低', medium: '中', high: '高' }
const roleIds = ['pilot', 'pilot_manager', 'pilot_developer', 'pilot_tester', 'pilot_reviewer'] as const
type Effort = keyof typeof labels
type RoleId = typeof roleIds[number]
type RoleSetting = { effort: Effort | null; model: string | null }
type Capabilities = { model: string | null; efforts: Effort[] }
type Settings = {
  revision: number; capabilities: Record<RoleId, Capabilities>; roles: Record<RoleId, RoleSetting>
}

export function isConfigurableRole(value: string): value is RoleId {
  return roleIds.some(role => role === value)
}

function isEffort(value: unknown): value is Effort {
  return value === 'low' || value === 'medium' || value === 'high'
}

function isRoleSetting(value: unknown): value is RoleSetting {
  return isObject(value) && (value.effort === null
    ? value.model === null : isEffort(value.effort) && validText(value.model, 128))
}

function isCapabilities(value: unknown): value is Capabilities {
  return isObject(value) && (value.model === null || validText(value.model, 128))
    && Array.isArray(value.efforts) && value.efforts.every(isEffort)
    && (value.model !== null || value.efforts.length === 0)
    && new Set(value.efforts).size === value.efforts.length
}

function isSettings(value: unknown): value is Settings {
  if (!isObject(value) || typeof value.revision !== 'number' || !Number.isSafeInteger(value.revision)
    || value.revision < 0 || !isObject(value.roles) || !isObject(value.capabilities)) return false
  const { roles, capabilities } = value
  return roleIds.every(role => isRoleSetting(roles[role]) && isCapabilities(capabilities[role]))
}

const readSettings = (signal: AbortSignal) => request(settingsPath, isSettings, signal)

type RoleSettingsProps = {
  role: RoleId
  name: string
  saving: boolean
  onSavingChange: (value: boolean) => void
  onClose: () => void
}

export function RoleSettings({ role, name, saving, onSavingChange, onClose }: RoleSettingsProps) {
  const read = useTaskRead(readSettings, 0, role)
  const [saved, setSaved] = useState<Settings>()
  const [draft, setDraft] = useState<Effort | null>()
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const pending = useRef<AbortController | null>(null)
  const config = saved ?? read.data
  const current = config?.roles[role]
  const capability = config?.capabilities[role]
  const choice = draft === undefined ? current?.effort ?? null : draft
  const available = choice === null || (capability?.model != null && capability.efforts.includes(choice))
  const needsBinding = !!current?.model && !!capability?.model && current.model !== capability.model
  const changed = current !== undefined && (choice !== current.effort || needsBinding)

  useEffect(() => () => pending.current?.abort(), [])

  function refresh() {
    if (pending.current) return
    setSaved(undefined)
    setDraft(undefined)
    setMessage('')
    setError('')
    read.refresh()
  }

  function choose(effort: Effort | null) {
    setDraft(effort)
    setMessage('')
  }

  async function save() {
    if (!config || !changed || pending.current || !available || error) return
    const controller = new AbortController()
    pending.current = controller
    onSavingChange(true)
    setMessage('')
    try {
      const expectedModel = choice === null ? null : capability?.model
      const result = await request(settingsPath, isSettings,
        AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]),
        { role, revision: config.revision, effort: choice, expected_model: expectedModel })
      if (controller.signal.aborted) return
      if (result.revision <= config.revision || result.roles[role].effort !== choice
        || result.roles[role].model !== expectedModel) throw new Error('无法确认保存结果，请重新读取。')
      setSaved(result)
      setDraft(undefined)
      setMessage('已保存，对新任务生效。')
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : '保存结果未知，请重新读取。')
    } finally {
      pending.current = null
      if (!controller.signal.aborted) onSavingChange(false)
    }
  }

  return <section className="panel role-configuration" id="role-settings" aria-labelledby="role-configuration-title">
    <div className="role-configuration-header">
      <h2 id="role-configuration-title">{name}的推理强度</h2>
      <button className="outline" type="button" disabled={saving} onClick={onClose}>关闭</button>
    </div>
    <p className="role-configuration-hint">设置在新建工作台任务时生效。</p>
    {read.loading ? <p role="status">正在读取角色配置…</p>
      : read.failed || !config ? <>
        <p role="alert">{read.error instanceof Error ? read.error.message : '无法读取角色配置。'}</p>
        <button className="outline" type="button" onClick={refresh}>重试</button>
      </> : <form onSubmit={event => { event.preventDefault(); void save() }}>
        <label htmlFor="role-effort">推理强度</label>
        <select id="role-effort" value={choice ?? ''} disabled={saving || !!error}
          aria-describedby="role-effort-hint" onChange={event => {
            const value = event.currentTarget.value
            if (value === '') choose(null)
            else if (isEffort(value) && capability?.efforts.includes(value)) choose(value)
          }}>
          <option value="">使用运行默认值</option>
          {!available && choice !== null && <option value={choice} disabled>{labels[choice]}（当前不可用）</option>}
          {capability?.efforts.map(effort => <option key={effort} value={effort}>{labels[effort]}</option>)}
        </select>
        <small id="role-effort-hint">{capability?.model && capability.efforts.length
          ? `当前模型：${capability.model}` : '暂无法确认模型支持的档位，可恢复运行默认值。'}</small>
        {needsBinding && <small>已保存的档位关联旧模型。请按当前模型重新保存，或恢复默认。</small>}
        {error && <p role="alert">{error}</p>}
        {message && <p role="status">{message}</p>}
        <div className="role-configuration-actions">
          <button className="outline" type="button" disabled={saving || !!error || choice === null}
            onClick={() => choose(null)}>恢复默认</button>
          {error && <button className="outline" type="button" onClick={refresh}>重新读取</button>}
          <button className="outline" type="submit" disabled={saving || !!error || !changed || !available}>
            {saving ? '保存中…' : '保存'}
          </button>
        </div>
      </form>}
  </section>
}
