import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { Icon } from '../ds'

export const COST_NOTE =
  "OpenRouter models: what OpenRouter billed. Other models: estimated from tokens × honest-agent's prices. A mixed run is partly each."
export const COST_DOCS = 'https://thehonestagent.dev/docs/running-evals/#what-a-run-costs'

const GAP = 8 // the least room kept between the note and the screen's edge

/** A cost's words with an (i) that opens a note on click, saying where costs come from, with a link to the
 * docs. It opens on click rather than hover, and stays open until a click elsewhere or Escape, so the link
 * can be followed; that also makes it work with a tap on a phone. */
export function CostInfo({ children, side = 'top' }: { children: ReactNode; side?: 'top' | 'bottom' }) {
  const [open, setOpen] = useState(false)
  const [shift, setShift] = useState(0)
  const ref = useRef<HTMLSpanElement>(null)
  const note = useRef<HTMLSpanElement>(null)

  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) setOpen(false)
    }
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', close)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('mousedown', close)
      document.removeEventListener('keydown', escape)
    }
  }, [open])

  // Opened by a label near the screen's right edge (a phone, the last stat card), the note moves left to fit.
  useLayoutEffect(() => {
    if (!open || !note.current) return setShift(0)
    const box = note.current.getBoundingClientRect()
    const over = box.right - (document.documentElement.clientWidth - GAP)
    setShift(over > 0 ? -Math.min(over, box.left - GAP) : 0)
  }, [open])

  const pos = side === 'bottom' ? { top: 'calc(100% + 6px)' } : { bottom: 'calc(100% + 6px)' }
  return (
    <span ref={ref} style={{ position: 'relative', display: 'inline-flex' }}>
      <button
        type="button"
        aria-expanded={open}
        aria-haspopup="dialog"
        onClick={() => setOpen(!open)}
        style={{ all: 'unset', display: 'inline-flex', alignItems: 'center', gap: 4, whiteSpace: 'nowrap', cursor: 'pointer' }}
      >
        {children}
        <span style={{ display: 'inline-flex', color: open ? 'var(--accent)' : 'var(--fg-3)' }}>
          <Icon name="info" size={14} />
        </span>
      </button>
      {open ? (
        <span
          ref={note}
          role="dialog"
          aria-label="How costs are counted"
          style={{
            position: 'absolute', left: 0, ...pos, zIndex: 30, transform: `translateX(${shift}px)`,
            display: 'flex', flexDirection: 'column', gap: 8, width: 240, maxWidth: `calc(100vw - ${2 * GAP}px)`,
            padding: '8px 10px', borderRadius: 'var(--radius-xs)', background: 'var(--bg-inverse)', color: 'var(--fg-inverse)',
            font: '400 12px/1.4 var(--font-sans)', boxShadow: 'var(--shadow-2)', whiteSpace: 'normal', textAlign: 'left',
          }}
        >
          <span>{COST_NOTE}</span>
          <span style={{ font: 'var(--type-label)' }}>
            Further info:{' '}
            <a href={COST_DOCS} target="_blank" rel="noreferrer" style={{ color: 'inherit', textDecoration: 'underline', textUnderlineOffset: 2 }}>
              What a run costs
            </a>
          </span>
        </span>
      ) : null}
    </span>
  )
}
