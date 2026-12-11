/**
 * StatusFilter — a row of small outlined buttons above a list (ADR-0021):
 *
 *   [All 12] [● 3 lead] [● 8 active] [● 1 inactive]
 *
 * One button per state that has records, in needs-action order, each with a dot in its tone.
 * Pressing one shows only those records and fills it; pressing it again, or All, clears it.
 * Buttons, not badges, because a badge shows a state and can't be pressed; the text stays in
 * the ink color so it reads in every state, and only the dot carries the tone. Follows Engram's
 * StatusFilter pattern so both apps behave the same.
 */

import type { StatusCount } from '@/lib/status'

interface StatusFilterProps {
  /** What the list holds, for screen readers and titles: "contacts". */
  label: string
  total: number
  counts: StatusCount[]
  /** The pick in force, from activeStatus. */
  value: string | null
  onChange: (next: string | null) => void
}

export function StatusFilter({ label, total, counts, value, onChange }: StatusFilterProps) {
  if (counts.length === 0) return null
  return (
    <div role="group" aria-label={`Filter ${label} by status`} className="status-filter">
      <button
        type="button"
        className={`status-filter-button${value ? '' : ' pressed'}`}
        aria-pressed={!value}
        onClick={() => onChange(null)}
      >
        All {total}
      </button>
      {counts.map((c) => {
        const pressed = value === c.key
        return (
          <button
            key={c.key}
            type="button"
            className={`status-filter-button${pressed ? ' pressed' : ''}`}
            aria-pressed={pressed}
            title={pressed ? `Show all ${label}` : `Show only ${c.label} ${label}`}
            onClick={() => onChange(pressed ? null : c.key)}
          >
            <span aria-hidden className={`tone-dot tone-${c.tone}`} />
            {c.count} {c.label}
          </button>
        )
      })}
    </div>
  )
}
