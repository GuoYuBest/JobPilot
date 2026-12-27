import { Minus, Plus, Scan } from 'lucide-react'
import {
  useCallback, useLayoutEffect, useRef, useState, type CSSProperties, type FocusEvent, type PointerEvent, type ReactNode,
} from 'react'
import { clearMonitorPreference, readMonitorPreference, writeMonitorPreference } from './monitor-storage'
import { isRequestId } from './request-link'

type View = { x: number; y: number; scale: number }
type Drag = { id: number; x: number; y: number; origin: View }

const minScale = 0.2
const maxScale = 2
const zoomStep = 1.25
const dragThreshold = 4
const fitPadding = 14
const maxOffset = 100_000
const initialView: View = { x: 0, y: 0, scale: 1 }

function readView(key?: string): View {
  const value = key ? readMonitorPreference(key) : undefined
  if (!value || typeof value !== 'object' || !('x' in value) || !('y' in value) || !('scale' in value)) {
    return initialView
  }
  const { x, y, scale } = value
  if (typeof x !== 'number' || !Number.isFinite(x) || Math.abs(x) > maxOffset ||
      typeof y !== 'number' || !Number.isFinite(y) || Math.abs(y) > maxOffset ||
      typeof scale !== 'number' || !Number.isFinite(scale) || scale < minScale || scale > maxScale) {
    return initialView
  }
  return { x, y, scale }
}

export default function WorkflowViewport({ children, diagramClassName, diagramStyle, requestId, viewKind }: {
  children: ReactNode
  diagramClassName: string
  diagramStyle?: CSSProperties
  requestId: string
  viewKind: 'pilot' | 'overview'
}) {
  const storageKey = isRequestId(requestId) ? `jobpilot.monitor.viewport.v1.${viewKind}.${requestId}` : undefined
  const viewport = useRef<HTMLDivElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const gesture = useRef<Drag | null>(null)
  const dragged = useRef(false)
  const [isDragging, setIsDragging] = useState(false)
  const [view, setView] = useState(() => readView(storageKey))
  const currentView = useRef(view)
  const hasManualView = useRef(view !== initialView)

  const changeView = useCallback((nextView: View) => {
    currentView.current = nextView
    setView(nextView)
  }, [])

  const saveView = useCallback(() => {
    if (storageKey) writeMonitorPreference(storageKey, currentView.current)
  }, [storageKey])

  const fit = useCallback(() => {
    const bounds = viewport.current
    const diagram = content.current
    if (!bounds || !diagram || !bounds.clientWidth || !bounds.clientHeight) return
    const { offsetWidth, offsetHeight } = diagram
    if (!offsetWidth || !offsetHeight) return
    const scale = Math.max(minScale, Math.min(1,
      (bounds.clientWidth - 2 * fitPadding) / offsetWidth,
      (bounds.clientHeight - 2 * fitPadding) / offsetHeight))
    changeView({
      scale,
      x: (bounds.clientWidth - offsetWidth * scale) / 2,
      y: (bounds.clientHeight - offsetHeight * scale) / 2,
    })
  }, [changeView])

  function resetToFit() {
    hasManualView.current = false
    if (storageKey) clearMonitorPreference(storageKey)
    fit()
  }

  const zoomAt = useCallback((x: number, y: number, factor: number) => {
    const current = currentView.current
    const scale = Math.max(minScale, Math.min(maxScale, current.scale * factor))
    if (scale === current.scale) return
    hasManualView.current = true
    const ratio = scale / current.scale
    changeView({ scale, x: x - (x - current.x) * ratio, y: y - (y - current.y) * ratio })
    saveView()
  }, [changeView, saveView])

  useLayoutEffect(() => {
    const bounds = viewport.current
    const diagram = content.current
    if (!bounds || !diagram) return

    const scroll = (event: WheelEvent) => {
      if (!event.deltaY) return
      event.preventDefault()
      if (gesture.current) return
      const rect = bounds.getBoundingClientRect()
      const pixels = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? rect.height : 1)
      zoomAt(event.clientX - rect.left, event.clientY - rect.top, Math.exp(-pixels * 0.002))
    }

    const moveDrag = (event: globalThis.PointerEvent) => {
      const drag = gesture.current
      if (!drag || drag.id !== event.pointerId) return
      const dx = event.clientX - drag.x
      const dy = event.clientY - drag.y
      if (!dragged.current) {
        if (Math.hypot(dx, dy) < dragThreshold) return
        // Keep capture on the viewport because live events can replace a role card mid-gesture.
        bounds.setPointerCapture(event.pointerId)
        dragged.current = true
        hasManualView.current = true
        setIsDragging(true)
      }
      changeView({ ...drag.origin, x: drag.origin.x + dx, y: drag.origin.y + dy })
    }

    const endDrag = (event: globalThis.PointerEvent) => {
      if (gesture.current?.id === event.pointerId) resetDrag()
    }
    const endCapturedDrag = (event: globalThis.PointerEvent) => {
      if (event.target === bounds) endDrag(event)
    }
    const resetDrag = () => {
      if (gesture.current && dragged.current) saveView()
      gesture.current = null
      setIsDragging(false)
    }

    if (!hasManualView.current) fit()
    const observer = typeof ResizeObserver === 'undefined' ? undefined : new ResizeObserver(() => {
      if (!hasManualView.current) fit()
    })
    observer?.observe(bounds)
    observer?.observe(diagram)
    bounds.addEventListener('wheel', scroll, { passive: false })
    bounds.addEventListener('lostpointercapture', endCapturedDrag)
    window.addEventListener('pointermove', moveDrag, true)
    window.addEventListener('pointerup', endDrag, true)
    window.addEventListener('pointercancel', endDrag, true)
    window.addEventListener('blur', resetDrag)
    return () => {
      observer?.disconnect()
      bounds.removeEventListener('wheel', scroll)
      bounds.removeEventListener('lostpointercapture', endCapturedDrag)
      window.removeEventListener('pointermove', moveDrag, true)
      window.removeEventListener('pointerup', endDrag, true)
      window.removeEventListener('pointercancel', endDrag, true)
      window.removeEventListener('blur', resetDrag)
      gesture.current = null
    }
  }, [changeView, fit, saveView, zoomAt])

  function beginDrag(event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0 || !event.isPrimary || gesture.current) return
    dragged.current = false
    gesture.current = { id: event.pointerId, x: event.clientX, y: event.clientY, origin: currentView.current }
  }

  function zoomCenter(factor: number) {
    const bounds = viewport.current
    if (bounds) zoomAt(bounds.clientWidth / 2, bounds.clientHeight / 2, factor)
  }

  function revealFocus(event: FocusEvent<HTMLDivElement>) {
    if (!event.target.matches(':focus-visible')) return
    const bounds = event.currentTarget.getBoundingClientRect()
    const item = event.target.getBoundingClientRect()
    const x = item.left < bounds.left || item.right > bounds.right
      ? (bounds.left + bounds.right - item.left - item.right) / 2 : 0
    const y = item.top < bounds.top || item.bottom > bounds.bottom
      ? (bounds.top + bounds.bottom - item.top - item.bottom) / 2 : 0
    if (!x && !y) return
    hasManualView.current = true
    const current = currentView.current
    changeView({ ...current, x: current.x + x, y: current.y + y })
  }

  return <div className="workflow-viewport-frame">
    <div className={`workflow-viewport${isDragging ? ' dragging' : ''}`} ref={viewport}
      onPointerDown={beginDrag} onFocusCapture={revealFocus}
      onClickCapture={event => {
        if (event.detail > 0 && dragged.current) {
          event.stopPropagation()
          dragged.current = false
        }
      }}>
      <div className="workflow-viewport-content" ref={content}
        style={{ transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})` }}>
        <div className={diagramClassName} style={diagramStyle}>{children}</div>
      </div>
    </div>
    <div className="workflow-viewport-controls zoom" role="group" aria-label="画布缩放">
      <button type="button" title="缩小" aria-label="缩小" onClick={() => zoomCenter(1 / zoomStep)}>
        <Minus size={15} aria-hidden="true" />
      </button>
      <span>{Math.round(view.scale * 100)}%</span>
      <button type="button" title="放大" aria-label="放大" onClick={() => zoomCenter(zoomStep)}>
        <Plus size={15} aria-hidden="true" />
      </button>
      <button type="button" title="适应画布" aria-label="适应画布" onClick={resetToFit}>
        <Scan size={16} aria-hidden="true" />
      </button>
    </div>
  </div>
}
