import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'
import { registerHooks } from 'node:module'
import type { TestContext } from 'node:test'
import { act, createElement } from 'react'
import ts from 'typescript'
import type { Workflow } from './workflow.ts'

// 组件可能在切换页签后才加载。仅在本次测试期间补齐 TSX、无扩展名引用和静态资源。
async function loadMonitor(t: TestContext) {
  const source = new URL('.', import.meta.url).href
  // 在 Node 中保留真实节点组件，画布布局和缩放由浏览器验证。
  const flowFixture = 'data:text/javascript,' + encodeURIComponent(`
    import { createElement } from ${JSON.stringify(import.meta.resolve('react'))}
    export const MarkerType = { ArrowClosed: 'arrowclosed' }
    export const Position = { Left: 'left', Right: 'right', Top: 'top', Bottom: 'bottom' }
    export const Background = () => null
    export const Handle = () => null
    export const Panel = () => null
    export const useReactFlow = () => ({})
    export const useViewport = () => ({ zoom: 1 })
    export const useStore = () => 0
    export function ReactFlow({ nodes, nodeTypes }) {
      return createElement('div', null, nodes.map(({ id, type, data }) =>
        createElement(nodeTypes[type], { key: id, data })))
    }
  `)
  const hooks = registerHooks({
    resolve(name, context, next) {
      if (name === '@xyflow/react' && context.parentURL === source + 'FlowPanel.tsx') {
        return next(flowFixture)
      }
      if (name.startsWith('./') && context.parentURL?.startsWith(source)) {
        for (const suffix of ['.ts', '.tsx']) {
          if (existsSync(new URL(name + suffix, context.parentURL))) return next(name + suffix)
        }
      }
      return next(name)
    },
    load(url, context, next) {
      if (/\.(css|svg)$/.test(url)) {
        return { shortCircuit: true, format: 'module', source: 'export default "/fixture.svg"' }
      }
      if (!url.endsWith('.tsx')) return next(url, context)
      const { outputText } = ts.transpileModule(readFileSync(new URL(url), 'utf8'), {
        compilerOptions: {
          jsx: ts.JsxEmit.ReactJSX,
          module: ts.ModuleKind.ESNext,
          target: ts.ScriptTarget.ES2022,
        },
      })
      return { shortCircuit: true, format: 'module', source: outputText }
    },
  })
  t.after(() => hooks.deregister())
  return import('./Monitor.tsx')
}

// 只模拟 React DOM 所需的节点、属性及事件目标。状态、事件处理、请求与重渲染使用真实组件。
class TestNode extends EventTarget {
  nodeName: string
  tagName: string
  nodeType: number
  nodeValue = ''
  value = ''
  checked = false
  style = {
    setProperty(name: string, value: string) {
      Reflect.set(this, name, value)
    },
  }
  children: TestNode[] = []
  attributes = new Map<string, string>()
  constructor(tag: string) {
    super()
    this.nodeName = this.tagName = tag.toUpperCase()
    this.nodeType = tag === '#text' ? 3 : 1
  }
  get ownerDocument() {
    return document
  }
  get options() {
    return this.children
  }
  get textContent(): string {
    return this.nodeValue + this.children.map((node) => node.textContent).join('')
  }
  set textContent(text: string) {
    this.children = []
    this.nodeValue = text
  }
  setAttribute(name: string, value: string) {
    this.attributes.set(name, String(value))
  }
  removeAttribute(name: string) {
    this.attributes.delete(name)
  }
  appendChild(node: TestNode) {
    // React 调整同一列表的顺序时，DOM 会移动已有节点。
    if (this.children.includes(node)) this.removeChild(node)
    this.children.push(node)
  }
  insertBefore(node: TestNode, sibling: TestNode) {
    if (node === sibling) return
    if (this.children.includes(node)) this.removeChild(node)
    this.children.splice(this.children.indexOf(sibling), 0, node)
  }
  removeChild(node: TestNode) {
    const index = this.children.indexOf(node)
    assert.notEqual(index, -1)
    this.children.splice(index, 1)
  }
  scrollIntoView() {}
  focus() {}
  all(tag: string): TestNode[] {
    return this.children.flatMap((child) => [
      ...(child.tagName === tag.toUpperCase() ? [child] : []),
      ...child.all(tag),
    ])
  }
  one(tag: string, text?: string) {
    const matches = this.all(tag).filter((node) => text === undefined || node.textContent === text)
    assert.equal(matches.length, 1, `应有一个 ${tag} ${text ?? ''}`)
    return matches[0]
  }
}

export async function mountMonitor(t: TestContext, id: string) {
  const doc = Object.assign(new EventTarget(), {
    oninput: null,
    getElementById: () => null,
    createElement: (tag: string) => new TestNode(tag),
    createElementNS: (_: string, tag: string) => new TestNode(tag),
    createTextNode: (nodeValue: string) => Object.assign(new TestNode('#text'), { nodeValue }),
  })
  const browser = Object.assign(new EventTarget(), {
    document: doc,
    location: new URL('http://localhost/#request=' + id),
    HTMLIFrameElement: class {},
    confirm: (): boolean => true,
    matchMedia: () => Object.assign(new EventTarget(), { matches: true }),
    setTimeout,
    clearTimeout,
  })
  let stream: EventTarget
  const streams: { readyState: number }[] = []
  const globals = {
    IS_REACT_ACT_ENVIRONMENT: true,
    document: doc,
    window: browser,
    localStorage: { getItem: () => null },
    // 日志轮转后的空快照。任务只能从原链接和任务接口恢复。
    EventSource: class extends EventTarget {
      static CLOSED = 2
      readyState = 1
      constructor() {
        super()
        stream = this
        streams.push(this)
        const data = JSON.stringify({ events: [], skipped: 0, truncated: false, source: 'empty' })
        queueMicrotask(() => this.dispatchEvent(new MessageEvent('snapshot', { data })))
      }
      close() {
        this.readyState = 2
      }
    },
  }
  const originals = Object.keys(globals).map(
    (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const,
  )
  let root: import('react-dom/client').Root | undefined
  t.after(async () => {
    try {
      await act(() => root?.unmount())
    } finally {
      for (const [key, descriptor] of originals) {
        if (descriptor) Object.defineProperty(globalThis, key, descriptor)
        else Reflect.deleteProperty(globalThis, key)
      }
    }
  })
  for (const [key, value] of Object.entries(globals)) {
    Object.defineProperty(globalThis, key, { configurable: true, value })
  }
  const { createRoot } = await import('react-dom/client')
  const { Monitor } = await loadMonitor(t)
  const page = new TestNode('div')
  const mounted = createRoot(page as unknown as HTMLElement)
  root = mounted
  const render = async () => mounted.render(createElement(Monitor))
  await act(render)
  return {
    page,
    browser,
    streams,
    async pushEvents(events: unknown[], append = false) {
      const data = JSON.stringify({ events, skipped: 0, truncated: false, source: 'ready' })
      await act(async () => {
        stream.dispatchEvent(new MessageEvent(append ? 'append' : 'snapshot', { data }))
      })
    },
    async pushWorkflow(workflow: Workflow, initialize = false) {
      const event = {
        request_id: workflow.request_id, timestamp: new Date().toISOString(),
        event: initialize ? 'request.started' : 'request.workflow',
        message: '模拟进度', level: 'INFO', intent: 'execution',
      }
      const data = JSON.stringify({
        events: [event], workflows: [workflow], skipped: 0, truncated: false, source: 'ready',
      })
      await act(async () => {
        stream.dispatchEvent(new MessageEvent(initialize ? 'snapshot' : 'append', { data }))
      })
    },
    async refresh() {
      await act(() => mounted.render(null))
      await act(render)
    },
    async fire(target: TestNode, type = 'click', count = 1) {
      await act(async () => {
        for (let i = 0; i < count; i++) {
          const event = new Event(type, { bubbles: true })
          page.dispatchEvent(Object.defineProperty(event, 'target', { value: target }))
        }
      })
    },
  }
}
