import {
  createContext, useContext, useEffect, useRef, useState,
  type CSSProperties, type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent, type ReactNode,
} from 'react'
import { GripVertical } from 'lucide-react'
import { clearMonitorPreference, readMonitorPreference, writeMonitorPreference } from './monitor-storage'
import { isObject } from './workflow'
import './monitor-dock.css'

type PanelName = 'history' | 'flow' | 'detail' | 'logs'
type Slot = 'left' | 'center' | 'right' | 'bottom'
type Divider = Exclude<Slot, 'center'>
type Positions = Record<PanelName, Slot>
type Sizes = Record<Divider, number>
type DockLayout = { positions: Positions; sizes: Sizes }
type Drag = { panel: PanelName; id: number; x: number; y: number; moved: boolean }
type Resize = { slot: Divider; id: number; origin: number; size: number }

const defaultPositions: Positions = { history: 'left', flow: 'center', detail: 'right', logs: 'bottom' }
const defaultSizes: Sizes = { left: 232, right: 306, bottom: 224 }
const defaultLayout: DockLayout = { positions: defaultPositions, sizes: defaultSizes }
const minimum: Sizes = { left: 170, right: 210, bottom: 140 }
const maximumSize = 16384
const storageKey = 'jobpilot.monitor.dock.v1'
const panels: Record<PanelName, string> = { history: '请求历史', flow: '执行流程', detail: '详情', logs: '事件日志' }
const slots: Record<Slot, string> = { left: '左侧', center: '中央', right: '右侧', bottom: '底部' }
const dividerLabels: Record<Divider, string> = { left: '调整左侧宽度', right: '调整右侧宽度', bottom: '调整底部高度' }
const dividers = ['left', 'right', 'bottom'] as const
const slotNames = ['left', 'center', 'right', 'bottom'] as const
const panelNames = ['history', 'flow', 'detail', 'logs'] as const
const headingSelector = '.panel-bar, .history-head h2, .dock-detail-bar, .dock-grip'
const controlSelector = 'button:not(.dock-grip), input, select, textarea, a, summary'
const inBox = (box: DOMRect, x: number, y: number) => x >= box.left && x <= box.right
  && y >= box.top && y <= box.bottom

function validPositions(value: unknown): value is Positions {
  if (!isObject(value) || Object.keys(value).length !== panelNames.length) return false
  const positions = panelNames.map(panel => value[panel])
  return slotNames.every(slot => positions.includes(slot))
}

function validSizes(value: unknown): value is Sizes {
  if (!isObject(value)) return false
  return dividers.every(slot => {
    const size = value[slot]
    return typeof size === 'number' && Number.isFinite(size) && size >= minimum[slot] && size <= maximumSize
  })
}

function readLayout(): DockLayout {
  const saved = readMonitorPreference(storageKey)
  if (!isObject(saved) || !validPositions(saved.positions) || !validSizes(saved.sizes)) return defaultLayout
  const { left, right, bottom } = saved.sizes
  return { positions: saved.positions, sizes: { left, right, bottom } }
}

const DockContext = createContext<{
  enabled: boolean
  positions: Positions
  dock: (panel: PanelName, slot: Slot) => void
  reset: () => void
}>({ enabled: false, positions: defaultPositions, dock: () => {}, reset: () => {} })

export function DockWorkspace({ enabled, hidden, children }: { enabled: boolean; hidden?: boolean; children: ReactNode }) {
  const root = useRef<HTMLDivElement>(null)
  const drag = useRef<Drag | null>(null)
  const resize = useRef<Resize | null>(null)
  const suppressClick = useRef(false)
  const [layout, setLayout] = useState(readLayout)
  const { positions, sizes } = layout
  const savedLayout = useRef(layout)
  const [source, setSource] = useState<PanelName>()
  const [target, setTarget] = useState<Slot>()
  const [guides, setGuides] = useState(false)
  const [resizing, setResizing] = useState<Divider>()
  const [bounds, setBounds] = useState({ actual: defaultSizes, limits: defaultSizes })

  useEffect(() => {
    if (resizing || savedLayout.current === layout) return
    if (layout === defaultLayout) clearMonitorPreference(storageKey)
    else writeMonitorPreference(storageKey, layout)
    savedLayout.current = layout
  }, [layout, resizing])

  function dock(panel: PanelName, slot: Slot) {
    setLayout(current => {
      const occupant = panelNames.find(key => current.positions[key] === slot)
      if (!occupant || occupant === panel) return current
      return {
        ...current,
        positions: { ...current.positions, [panel]: slot, [occupant]: current.positions[panel] },
      }
    })
  }

  function reset() {
    if (layout === defaultLayout) clearMonitorPreference(storageKey)
    else setLayout(defaultLayout)
  }

  function slotElement(slot: Slot) {
    return root.current?.querySelector<HTMLElement>(`[data-dock-slot="${slot}"]`)
  }

  useEffect(() => {
    const element = root.current
    if (!enabled || !element || typeof ResizeObserver === 'undefined') return
    const sync = () => {
      const actual = {
        left: slotElement('left')?.offsetWidth ?? defaultSizes.left,
        right: slotElement('right')?.offsetWidth ?? defaultSizes.right,
        bottom: slotElement('bottom')?.offsetHeight ?? defaultSizes.bottom,
      }
      if (dividers.some(slot => actual[slot] === 0)) return
      const center = slotElement('center')
      const extraWidth = Math.max(0, (center?.offsetWidth ?? 0) - 350)
      const extraHeight = Math.max(0, (center?.offsetHeight ?? 0) - 295)
      const limits = {
        left: actual.left + extraWidth,
        right: actual.right + extraWidth,
        bottom: actual.bottom + extraHeight,
      }
      setBounds(previous => dividers.every(slot =>
        previous.actual[slot] === actual[slot] && previous.limits[slot] === limits[slot])
        ? previous : { actual, limits })
    }
    const observer = new ResizeObserver(sync)
    observer.observe(element)
    for (const slot of dividers) {
      const panel = slotElement(slot)
      if (panel) observer.observe(panel)
    }
    return () => observer.disconnect()
  }, [enabled, positions])

  function setSize(slot: Divider, value: number) {
    const center = slotElement('center')
    const panel = slotElement(slot)
    if (!center || !panel) return
    const max = slot === 'bottom'
      ? panel.offsetHeight + Math.max(0, center.offsetHeight - 295)
      : panel.offsetWidth + Math.max(0, center.offsetWidth - 350)
    const size = Math.round(Math.max(minimum[slot], Math.min(maximumSize, max, value)))
    setLayout(current => current.sizes[slot] === size ? current : {
      ...current, sizes: { ...current.sizes, [slot]: size },
    })
  }

  function findDestination(panel: PanelName, x: number, y: number) {
    const center = slotElement('center')?.getBoundingClientRect()
    const inCenter = !!center && inBox(center, x, y)
    let slot: Slot | undefined
    if (center && inCenter) {
      const side = Math.min(120, center.width * 0.23)
      const bottom = Math.min(87, center.height * 0.25)
      if (x - center.left <= side) slot = 'left'
      else if (center.right - x <= side) slot = 'right'
      else if (center.bottom - y <= bottom) slot = 'bottom'
      else slot = 'center'
    } else {
      slot = slotNames.find(candidate => {
        const box = slotElement(candidate)?.getBoundingClientRect()
        return box && inBox(box, x, y)
      })
    }
    return { slot: slot && slot !== positions[panel] ? slot : undefined, inCenter }
  }

  function start(event: ReactPointerEvent<HTMLDivElement>) {
    if (!enabled || event.button !== 0 || !event.isPrimary || drag.current || resize.current) return
    if (!window.matchMedia('(min-width: 1131px)').matches
      || typeof Element === 'undefined' || !(event.target instanceof Element)) return
    suppressClick.current = false
    const separator = event.target.closest<HTMLElement>('[data-dock-divider]')
    if (separator) {
      const slot = separator.dataset.dockDivider as Divider
      const panel = slotElement(slot)
      if (!panel) return
      const vertical = slot === 'bottom'
      resize.current = {
        id: event.pointerId, slot,
        origin: vertical ? event.clientY : event.clientX,
        size: vertical ? panel.offsetHeight : panel.offsetWidth,
      }
      event.currentTarget.setPointerCapture(event.pointerId)
      setResizing(slot)
      return
    }
    const heading = event.target.closest(headingSelector)
    const panel = heading?.closest<HTMLElement>('[data-dock-panel]')?.dataset.dockPanel as PanelName | undefined
    if (panel && !event.target.closest(controlSelector)) {
      drag.current = { panel, id: event.pointerId, x: event.clientX, y: event.clientY, moved: false }
    }
  }

  function move(event: ReactPointerEvent<HTMLDivElement>) {
    const adjustment = resize.current
    if (adjustment?.id === event.pointerId) {
      const point = adjustment.slot === 'bottom' ? event.clientY : event.clientX
      const direction = adjustment.slot === 'left' ? 1 : -1
      setSize(adjustment.slot, adjustment.size + direction * (point - adjustment.origin))
      return
    }
    const gesture = drag.current
    if (gesture?.id !== event.pointerId) return
    if (!gesture.moved) {
      if (Math.hypot(event.clientX - gesture.x, event.clientY - gesture.y) < 5) return
      event.currentTarget.setPointerCapture(event.pointerId)
      gesture.moved = true
      suppressClick.current = true
      setSource(gesture.panel)
    }
    const destination = findDestination(gesture.panel, event.clientX, event.clientY)
    setTarget(destination.slot)
    setGuides(destination.inCenter)
  }

  function finish(id?: number, drop?: { x: number; y: number }) {
    const activeResize = resize.current
    if (activeResize && (id === undefined || activeResize.id === id)) {
      resize.current = null
      setResizing(undefined)
      if (root.current?.hasPointerCapture(activeResize.id)) root.current.releasePointerCapture(activeResize.id)
    }
    const gesture = drag.current
    if (!gesture || (id !== undefined && gesture.id !== id)) return
    drag.current = null
    setSource(undefined)
    setTarget(undefined)
    setGuides(false)
    if (root.current?.hasPointerCapture(gesture.id)) root.current.releasePointerCapture(gesture.id)
    if (drop && gesture.moved) {
      const destination = findDestination(gesture.panel, drop.x, drop.y)
      if (destination.slot) dock(gesture.panel, destination.slot)
    }
  }

  useEffect(() => {
    if (!enabled) {
      finish()
      return
    }
    const media = window.matchMedia('(min-width: 1131px)')
    const onWidthChange = () => { if (!media.matches) finish() }
    const onBlur = () => finish()
    const onEscape = (event: KeyboardEvent) => { if (event.key === 'Escape') finish() }
    // Small movement may leave the layout before pointer capture starts.
    const onRelease = (event: PointerEvent) => finish(event.pointerId)
    media.addEventListener('change', onWidthChange)
    window.addEventListener('blur', onBlur)
    window.addEventListener('keydown', onEscape)
    window.addEventListener('pointerup', onRelease)
    window.addEventListener('pointercancel', onRelease)
    return () => {
      media.removeEventListener('change', onWidthChange)
      window.removeEventListener('blur', onBlur)
      window.removeEventListener('keydown', onEscape)
      window.removeEventListener('pointerup', onRelease)
      window.removeEventListener('pointercancel', onRelease)
    }
  // Listeners only use the cancellation path, which reads live gesture refs.
  }, [enabled])

  function resizeWithKey(slot: Divider, event: ReactKeyboardEvent<HTMLDivElement>) {
    const step = slot === 'bottom'
      ? { ArrowUp: 24, ArrowDown: -24 }[event.key]
      : ({ ArrowLeft: -24, ArrowRight: 24 }[event.key] ?? 0) * (slot === 'right' ? -1 : 1)
    if (!step) return
    event.preventDefault()
    setSize(slot, bounds.actual[slot] + step)
  }

  return <DockContext.Provider value={{ enabled, positions, dock, reset }}>
    <div ref={root} className="monitor-dock" hidden={hidden} data-enabled={enabled} data-drag-panel={source} data-resize={resizing}
      style={{
        '--dock-left': sizes.left + 'px', '--dock-right': sizes.right + 'px', '--dock-bottom': sizes.bottom + 'px',
      } as CSSProperties}
      onPointerDown={start} onPointerMove={move}
      onPointerUp={event => finish(event.pointerId, { x: event.clientX, y: event.clientY })}
      onPointerCancel={event => finish(event.pointerId)}
      onLostPointerCapture={event => {
        if (event.target === event.currentTarget) finish(event.pointerId)
      }}
      onClickCapture={event => {
        if (suppressClick.current && event.detail) {
          suppressClick.current = false
          event.stopPropagation()
        }
      }}>
      {children}
      {enabled && dividers.map(slot => <div key={slot} className="dock-divider" data-dock-divider={slot}
        role="separator" tabIndex={0} aria-label={dividerLabels[slot]}
        aria-orientation={slot === 'bottom' ? 'horizontal' : 'vertical'}
        aria-valuemin={minimum[slot]} aria-valuemax={bounds.limits[slot]} aria-valuenow={bounds.actual[slot]}
        aria-valuetext={bounds.actual[slot] + ' 像素'} onKeyDown={event => resizeWithKey(slot, event)} />)}
      {target && <div className="dock-preview" data-dock-preview={target} aria-hidden="true">
        <span>停靠到工作区{slots[target]}</span>
      </div>}
      {guides && <div className="dock-guides" aria-hidden="true">
        {dividers.map((edge, index) => <span key={edge} data-edge={edge}
          data-active={target === edge}>{['←', '→', '↓'][index]}</span>)}
      </div>}
    </div>
  </DockContext.Provider>
}

export function DockPanel({ panel, children }: { panel: PanelName; children: ReactNode }) {
  const { enabled, positions, dock } = useContext(DockContext)
  const trigger = useRef<HTMLButtonElement>(null)
  const [open, setOpen] = useState(false)
  return <div className="dock-panel" data-dock-panel={panel} data-dock-slot={positions[panel]}
    onBlur={event => {
      if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(false)
    }}
    onKeyDown={event => {
      if (event.key === 'Escape' && open) {
        setOpen(false)
        trigger.current?.focus()
      }
    }}>
    {enabled && <button ref={trigger} type="button" className="dock-grip" aria-label={`移动${panels[panel]}`}
      title="拖动标题栏，或点击选择停靠位置" aria-expanded={open} onClick={() => setOpen(!open)}>
      <GripVertical size={16} aria-hidden="true" />
    </button>}
    {enabled && open && <div className="dock-menu" role="group" aria-label={`停靠${panels[panel]}`}>
      {slotNames.map(slot => <button key={slot} type="button" disabled={positions[panel] === slot} onClick={() => {
        dock(panel, slot)
        setOpen(false)
        trigger.current?.focus()
      }}>{slots[slot]}</button>)}
    </div>}
    {children}
  </div>
}

export function DockReset() {
  const { enabled, reset } = useContext(DockContext)
  return enabled && <button type="button" className="dock-reset outline" onClick={reset}>恢复默认布局</button>
}
