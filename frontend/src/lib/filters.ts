/**
 * Pure filter combination helper for query and aggregate requests.
 *
 * The query API accepts nested filter groups (backend/src/metaforge/persistence/filters.py)
 * and treats a missing group operator as "and".
 */

import type { FilterCondition, FilterGroup } from './types'

export type FilterInput = Partial<FilterGroup> | null | undefined

function hasConditions(filter: FilterInput): filter is FilterGroup {
  return Boolean(filter && Array.isArray(filter.conditions) && filter.conditions.length > 0)
}

function terms(filter: FilterGroup): (FilterCondition | FilterGroup)[] {
  return filter.operator?.toLowerCase() === 'or' ? [filter] : filter.conditions
}

/**
 * Combine two filters with "and" so a record must match both.
 *
 * - An "or" group is kept whole as one nested entry inside the outer "and".
 * - An "and" group (or a group with no operator) has its conditions listed directly,
 *   the first filter's conditions before the second's.
 * - A missing filter, `{}`, or a group with no conditions contributes nothing:
 *   the other filter is returned unchanged (or `undefined` when both are empty).
 * - Neither input is mutated.
 */
export function andFilters(a: FilterInput, b: FilterInput): FilterGroup | undefined {
  if (!hasConditions(a)) return hasConditions(b) ? b : undefined
  if (!hasConditions(b)) return a
  return {
    operator: 'and',
    conditions: [...terms(a), ...terms(b)],
  }
}
