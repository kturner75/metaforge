import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { StatusCount } from '@/lib/status'
import type { FieldMetadata } from '@/lib/types'
import { Badge } from './fields/Badge'
import { StatusFilter } from './StatusFilter'

const counts: StatusCount[] = [
  { key: 'lead', label: 'lead', tone: 'info', count: 3, closed: false },
  { key: 'active', label: 'active', tone: 'success', count: 8, closed: false },
]

describe('StatusFilter', () => {
  it('renders All first, then one pressable button per state with a tone dot', () => {
    const html = renderToStaticMarkup(
      <StatusFilter label="contacts" total={11} counts={counts} value={null} onChange={() => {}} />,
    )
    expect(html).toContain('aria-label="Filter contacts by status"')
    expect(html).toMatch(/aria-pressed="true"[^>]*>All 11</)
    expect(html).toContain('tone-dot tone-info')
    expect(html).toContain('3 lead')
    expect(html.indexOf('3 lead')).toBeLessThan(html.indexOf('8 active'))
  })

  it('marks the picked state as pressed and All as not', () => {
    const html = renderToStaticMarkup(
      <StatusFilter label="contacts" total={11} counts={counts} value="active" onChange={() => {}} />,
    )
    expect(html).toMatch(/aria-pressed="false"[^>]*>All 11</)
    expect(html).toContain('title="Show all contacts"')
    expect(html).toContain('title="Show only lead contacts"')
  })

  it('renders nothing when no state has records', () => {
    const html = renderToStaticMarkup(
      <StatusFilter label="contacts" total={0} counts={[]} value={null} onChange={() => {}} />,
    )
    expect(html).toBe('')
  })
})

describe('Badge', () => {
  const ui = { component: '' }
  const field: FieldMetadata = {
    name: 'status',
    displayName: 'Status',
    type: 'picklist',
    status: { listFilter: true },
    options: [
      { value: 'lead', label: 'Lead', tone: 'info' },
      { value: 'other', label: 'Other', tone: 'neutral' },
    ],
    ui: { display: ui, edit: ui, filter: ui, grid: ui },
  }

  it('shows a status as its label with a dot in its tone', () => {
    const html = renderToStaticMarkup(<Badge field={field} value="lead" />)
    expect(html).toContain('field-badge-tone')
    expect(html).toContain('tone-dot tone-info')
    expect(html).toContain('Lead')
  })

  it('keeps the per-value class for a plain picklist without tones', () => {
    const plain = { ...field, status: null, options: [{ value: 'x', label: 'X', tone: 'neutral' as const }] }
    expect(renderToStaticMarkup(<Badge field={plain} value="x" />)).toContain('field-badge-x')
  })
})
