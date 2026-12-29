/**
 * Status fields, tones and the status filter (ADR-0021, MF-033).
 *
 * The rules here are pure functions so the list views and their tests share
 * one copy: which view shows the filter, the needs-action order, the counts
 * shown on the buttons and the filter condition a pick adds to the list query.
 * The backend mirrors the needs-action order in metadata/status.py.
 */

import type {
  EntityMetadata,
  FieldMetadata,
  FilterCondition,
  FilterGroup,
  PicklistOption,
  SortField,
  Tone,
} from './types'

export const TONES: Tone[] = ['neutral', 'info', 'warning', 'success', 'danger']

/** Query styles that show the filter unless the view turns it off. */
export const DEFAULT_FILTER_STYLES = ['grid', 'card-list', 'search-list']
/** Query styles that show it only when the view asks (tree never does, for now). */
export const OPT_IN_FILTER_STYLES = ['kanban', 'calendar']

/** The view's `styleConfig.statusFilter` override. */
export type StatusFilterSetting = boolean | { field?: string; hideClosed?: boolean } | undefined

export interface ResolvedStatusFilter {
  field: FieldMetadata
  hideClosed: boolean
}

export interface StatusCount {
  key: string
  /** Lower-cased so a button reads "2 lead". */
  label: string
  tone: Tone
  count: number
  closed: boolean
}

export function optionTone(option: PicklistOption | undefined): Tone {
  const tone = option?.tone
  return tone && TONES.includes(tone) ? tone : 'neutral'
}

/** Options in needs-action order: open before closed, then actionOrder, then declared order. */
export function actionOrderedOptions(options: PicklistOption[] | undefined): PicklistOption[] {
  if (!options) return []
  return options
    .map((option, index) => ({ option, index }))
    .sort((a, b) => {
      const closed = Number(!!a.option.closed) - Number(!!b.option.closed)
      if (closed) return closed
      const aOrder = a.option.actionOrder
      const bOrder = b.option.actionOrder
      const hasOrder = Number(aOrder === undefined) - Number(bOrder === undefined)
      if (hasOrder) return hasOrder
      if (aOrder !== undefined && bOrder !== undefined && aOrder !== bOrder) return aOrder - bOrder
      return a.index - b.index
    })
    .map(({ option }) => option)
}

/**
 * Whether this view shows the status filter, and on which field.
 *
 * Grid, card list and search list show it for the entity's primary status unless the field says
 * `listFilter: false` or the view says `statusFilter: false`; kanban and calendar show it only
 * when the view turns it on. The view's setting wins over the field's.
 */
export function resolveStatusFilter(
  style: string,
  setting: StatusFilterSetting,
  metadata: EntityMetadata | undefined,
): ResolvedStatusFilter | null {
  if (!metadata || setting === false) return null
  const isDefault = DEFAULT_FILTER_STYLES.includes(style)
  if (!isDefault && !OPT_IN_FILTER_STYLES.includes(style)) return null

  const explicit = setting === true || typeof setting === 'object'
  if (!explicit && !isDefault) return null

  const options = typeof setting === 'object' ? setting : {}
  const fieldName = options.field ?? metadata.statusField
  const field = metadata.fields.find((f) => f.name === fieldName)
  if (!field?.status || !field.options?.length) return null
  if (!explicit && !field.status.listFilter) return null
  if (field.access?.read === false) return null

  return { field, hideClosed: !!options.hideClosed }
}

/**
 * The buttons' counts from the aggregate endpoint's rows ({[field]: value, count: n}), in
 * needs-action order, leaving out states with no records. Values the field doesn't list come
 * last, as neutral. Records with no status count only in All. With hideClosed, All leaves out the
 * closed states and still counts those records, as the list does: notIn matches an empty value.
 */
export function statusCounts(
  field: FieldMetadata,
  rows: Record<string, unknown>[],
  hideClosed: boolean,
): { total: number; counts: StatusCount[] } {
  const byValue = new Map<string, number>()
  let unset = 0
  for (const row of rows) {
    const value = row[field.name]
    const count = Number(row.count ?? 0)
    if (value === null || value === undefined || value === '') unset += count
    else byValue.set(String(value), (byValue.get(String(value)) ?? 0) + count)
  }

  const ordered = actionOrderedOptions(field.options)
  const counts: StatusCount[] = ordered
    .filter((o) => (byValue.get(o.value) ?? 0) > 0)
    .map((o) => ({
      key: o.value,
      label: (o.label || o.value).toLowerCase(),
      tone: optionTone(o),
      count: byValue.get(o.value) ?? 0,
      closed: !!o.closed,
    }))
  const known = new Set(ordered.map((o) => o.value))
  for (const [value, count] of byValue) {
    if (!known.has(value) && count > 0) {
      counts.push({ key: value, label: value.toLowerCase(), tone: 'neutral', count, closed: false })
    }
  }

  const shown = hideClosed ? counts.filter((c) => !c.closed) : counts
  const total = shown.reduce((sum, c) => sum + c.count, 0) + unset
  return { total, counts }
}

/** The pick in force: none when nothing is picked or no record is in that state any more. */
export function activeStatus(picked: string | null, counts: StatusCount[]): string | null {
  return picked && counts.some((c) => c.key === picked) ? picked : null
}

/** The condition the filter adds to the list query, or null for none. */
export function statusCondition(
  filter: ResolvedStatusFilter,
  active: string | null,
): FilterCondition | null {
  if (active) return { field: filter.field.name, operator: 'eq', value: active }
  if (!filter.hideClosed) return null
  const closed = (filter.field.options ?? []).filter((o) => o.closed).map((o) => o.value)
  return closed.length ? { field: filter.field.name, operator: 'notIn', value: closed } : null
}

/**
 * Add a condition to a filter. The query API takes one level of conditions, so a filter whose
 * top level is "or" can't take another "and" condition: such a view shows no status filter.
 */
export function canAddCondition(filter: FilterGroup | undefined): boolean {
  return !filter || filter.operator !== 'or' || filter.conditions.length <= 1
}

export function withCondition(
  filter: FilterGroup | undefined,
  condition: FilterCondition | null,
): FilterGroup | undefined {
  if (!condition) return filter
  if (!filter) return { operator: 'and', conditions: [condition] }
  return { operator: 'and', conditions: [...filter.conditions, condition] }
}

/** The needs-action sort a view gets when it declares no sort of its own. */
export function needsActionSort(field: FieldMetadata): SortField[] {
  return [{ field: field.name, direction: 'asc', by: 'actionOrder' }]
}
