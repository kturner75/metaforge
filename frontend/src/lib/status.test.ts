import { describe, expect, it } from 'vitest'
import appCss from '../App.css?raw'
import type { EntityMetadata, FieldMetadata } from './types'
import {
  TONES,
  actionOrderedOptions,
  activeStatus,
  needsActionSort,
  resolveStatusFilter,
  statusCondition,
  statusCounts,
  withCondition,
} from './status'

const ui = { component: '' }
const statusField: FieldMetadata = {
  name: 'status',
  displayName: 'Status',
  type: 'picklist',
  status: { listFilter: true },
  options: [
    { value: 'active', label: 'Active', tone: 'success', actionOrder: 2 },
    { value: 'inactive', label: 'Inactive', tone: 'neutral', closed: true },
    { value: 'lead', label: 'Lead', tone: 'info', actionOrder: 1 },
  ],
  ui: { display: ui, edit: ui, filter: ui, grid: ui },
}
const stageField: FieldMetadata = {
  ...statusField,
  name: 'stage',
  status: { listFilter: false },
  options: [{ value: 'open', label: 'Open', tone: 'warning' }],
}
const nameField: FieldMetadata = { ...statusField, name: 'name', type: 'name', status: null, options: undefined }

function entity(fields: FieldMetadata[] = [statusField, stageField, nameField]): EntityMetadata {
  return {
    entity: 'Contact',
    displayName: 'Contact',
    pluralName: 'Contacts',
    primaryKey: 'id',
    labelField: 'name',
    statusField: fields.find((f) => f.status)?.name ?? null,
    fields,
  }
}

describe('actionOrderedOptions', () => {
  it('puts open before closed, then actionOrder, then declared order', () => {
    const ordered = actionOrderedOptions([
      { value: 'new', label: '', actionOrder: 2 },
      { value: 'done', label: '', closed: true, actionOrder: 0 },
      { value: 'waiting', label: '' },
      { value: 'blocked', label: '', actionOrder: 1 },
      { value: 'archived', label: '', closed: true },
    ])
    // Same order as the backend's action_ordered_values (test_status_fields.py).
    expect(ordered.map((o) => o.value)).toEqual(['blocked', 'new', 'waiting', 'done', 'archived'])
  })
})

describe('resolveStatusFilter', () => {
  it('is on by default for grid, card list and search list', () => {
    for (const style of ['grid', 'card-list', 'search-list']) {
      expect(resolveStatusFilter(style, undefined, entity())?.field.name).toBe('status')
    }
  })

  it('is off by default for kanban and calendar, which can opt in', () => {
    expect(resolveStatusFilter('kanban', undefined, entity())).toBeNull()
    expect(resolveStatusFilter('calendar', true, entity())?.field.name).toBe('status')
    expect(resolveStatusFilter('kanban', { hideClosed: true }, entity())?.hideClosed).toBe(true)
  })

  it('never shows on tree or non-list styles', () => {
    expect(resolveStatusFilter('tree', true, entity())).toBeNull()
    expect(resolveStatusFilter('bar-chart', true, entity())).toBeNull()
  })

  it('lets the view turn it off or point it at another status field', () => {
    expect(resolveStatusFilter('grid', false, entity())).toBeNull()
    expect(resolveStatusFilter('grid', { field: 'stage' }, entity())?.field.name).toBe('stage')
    expect(resolveStatusFilter('grid', { field: 'name' }, entity())).toBeNull()
  })

  it("follows the field's listFilter by default, and the view wins over it", () => {
    const stageFirst = entity([stageField, statusField])
    expect(resolveStatusFilter('grid', undefined, stageFirst)).toBeNull()
    expect(resolveStatusFilter('grid', true, stageFirst)?.field.name).toBe('stage')
  })

  it('needs a status field the user can read', () => {
    expect(resolveStatusFilter('grid', undefined, entity([nameField]))).toBeNull()
    const hidden = { ...statusField, access: { read: false, write: false } }
    expect(resolveStatusFilter('grid', undefined, entity([hidden]))).toBeNull()
    expect(resolveStatusFilter('grid', undefined, undefined)).toBeNull()
  })
})

describe('statusCounts', () => {
  const rows = [
    { status: 'active', count: 8 },
    { status: 'inactive', count: 1 },
    { status: 'lead', count: 3 },
    { status: 'legacy', count: 2 },
    { status: null, count: 4 },
  ]

  it('orders by needs action, drops empty states and adds unknown values last', () => {
    const { total, counts } = statusCounts(statusField, rows, false)
    expect(total).toBe(18)
    expect(counts.map((c) => [c.key, c.label, c.tone, c.count])).toEqual([
      ['lead', 'lead', 'info', 3],
      ['active', 'active', 'success', 8],
      ['inactive', 'inactive', 'neutral', 1],
      ['legacy', 'legacy', 'neutral', 2],
    ])
  })

  it('with hideClosed, All counts open states and no status, and closed states keep buttons', () => {
    const { total, counts } = statusCounts(statusField, rows, true)
    expect(total).toBe(17)
    expect(counts.some((c) => c.key === 'inactive')).toBe(true)
  })

  it('leaves out states with no records', () => {
    const { counts } = statusCounts(statusField, [{ status: 'lead', count: 2 }], false)
    expect(counts.map((c) => c.key)).toEqual(['lead'])
  })
})

describe('activeStatus', () => {
  const { counts } = statusCounts(statusField, [{ status: 'lead', count: 2 }], false)

  it('keeps a pick that still has records and falls back to All when it empties', () => {
    expect(activeStatus('lead', counts)).toBe('lead')
    expect(activeStatus('active', counts)).toBeNull()
    expect(activeStatus(null, counts)).toBeNull()
  })
})

describe('filter and sort', () => {
  it('adds eq for a pick, notIn closed for hideClosed, nothing otherwise', () => {
    const plain = { field: statusField, hideClosed: false }
    const hide = { field: statusField, hideClosed: true }
    expect(statusCondition(plain, 'lead')).toEqual({ field: 'status', operator: 'eq', value: 'lead' })
    expect(statusCondition(plain, null)).toBeNull()
    expect(statusCondition(hide, null)).toEqual({
      field: 'status',
      operator: 'notIn',
      value: ['inactive'],
    })
    expect(statusCondition(hide, 'inactive')?.operator).toBe('eq')
  })

  it("ands the condition onto the view's own filter", () => {
    const cond = { field: 'status', operator: 'eq', value: 'lead' }
    expect(withCondition(undefined, cond)).toEqual({ operator: 'and', conditions: [cond] })
    const base = { operator: 'and' as const, conditions: [{ field: 'companyId', operator: 'eq', value: 'C1' }] }
    expect(withCondition(base, cond)?.conditions).toHaveLength(2)
    expect(withCondition(base, null)).toBe(base)
  })

  it('keeps an "or" view filter nested when narrowing by a picked status', () => {
    const plain = { field: statusField, hideClosed: false }
    const orBase = {
      operator: 'or' as const,
      conditions: [
        { field: 'name', operator: 'eq', value: 'a' },
        { field: 'name', operator: 'eq', value: 'b' },
      ],
    }
    expect(withCondition(orBase, statusCondition(plain, 'lead'))).toEqual({
      operator: 'and',
      conditions: [orBase, { field: 'status', operator: 'eq', value: 'lead' }],
    })
  })

  it('sorts by needs action when the view declares no sort', () => {
    expect(needsActionSort(statusField)).toEqual([{ field: 'status', direction: 'asc', by: 'actionOrder' }])
  })
})

// --- Theme: each tone's dot needs 3:1 against the panel (non-text contrast) ---

function luminance(hex: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
  const lin = (c: number) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4)
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x)
  return (hi + 0.05) / (lo + 0.05)
}

describe('tone colors', () => {
  const css = appCss
  const token = (name: string) => css.match(new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`))?.[1]

  // The panel, the pressed filter button and the status badge's pill.
  it.each(TONES)('%s has 3:1 against every background its dot sits on', (tone) => {
    const color = token(`tone-${tone}`)
    expect(color).toBeDefined()
    for (const background of [token('panel')!, '#e9edf3', '#f1f3f5']) {
      expect(contrast(color!, background)).toBeGreaterThanOrEqual(3)
    }
  })

  it('keeps the ink readable on the pressed button and the badge (4.5:1)', () => {
    for (const background of ['#e9edf3', '#f1f3f5']) {
      expect(contrast(token('ink')!, background)).toBeGreaterThanOrEqual(4.5)
    }
  })
})
