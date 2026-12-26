import { useEffect } from 'react'
import { request } from './json-request'
import { useTaskRead } from './use-task-read'
import { isObject } from './workflow'
import './role-management.css'

type AgentRole = {
  id: string
  name: string
  description: string
  can_execute: boolean
}

function isAgentRole(data: unknown): data is AgentRole {
  return isObject(data) && typeof data.can_execute === 'boolean'
    && [data.id, data.name, data.description].every(value => typeof value === 'string' && !!value.trim())
}

function isRoleList(data: unknown): data is AgentRole[] {
  return Array.isArray(data) && data.every(isAgentRole) && new Set(data.map(role => role.id)).size === data.length
}

const readRoles = (signal: AbortSignal) => request('/api/roles', isRoleList, signal)

export function RoleManagement() {
  const { data, failed, loading, refresh } = useTaskRead(readRoles, 0, 'roles')
  useEffect(() => {
    const original = document.title
    document.title = '角色管理 · JobPilot'
    return () => { document.title = original }
  }, [])

  return <main className="role-management" aria-labelledby="role-management-title">
    <h1 id="role-management-title">角色管理</h1>
    <section className="panel role-list" aria-label="Agent 角色列表" aria-busy={loading}>
      {loading ? <p className="role-message" role="status">正在读取角色列表…</p>
        : failed ? <div className="role-message">
          <p role="alert">角色列表读取失败，请检查工作台服务后重试。</p>
          <button className="outline" type="button" onClick={refresh}>重试</button>
        </div>
        : !data?.length ? <p className="role-message" role="status">暂无已注册的 Agent 角色。</p>
        : <table aria-label="Agent 角色">
          <thead><tr><th scope="col">角色</th><th scope="col">职责</th><th scope="col">执行权限</th></tr></thead>
          <tbody>{data.map(role => <tr key={role.id}>
            <th scope="row">{role.name}</th>
            <td>{role.description}</td>
            <td>{role.can_execute ? '授权后可执行' : '只读'}</td>
          </tr>)}</tbody>
        </table>}
    </section>
  </main>
}
