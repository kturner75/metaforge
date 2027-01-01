import { describe, expect, it } from 'vitest'
import { andFilters, type FilterInput } from './filters'
import type { FilterCondition, FilterGroup } from './types'

const a: FilterCondition = { field: 'name', operator: 'eq', value: 'a' }
const b: FilterCondition = { field: 'name', operator: 'eq', value: 'b' }
const c: FilterCondition = { field: 'city', operator: 'eq', value: 'X' }
const d: FilterCondition = { field: 'status', operator: 'eq', value: 'lead' }

const andA: FilterGroup = { operator: 'and', conditions: [a] }
const andAB: FilterGroup = { operator: 'and', conditions: [a, b] }
const andC: FilterGroup = { operator: 'and', conditions: [c] }
const noOpAB: FilterInput = { conditions: [a, b] }
const noOpC: FilterInput = { conditions: [c] }
const orAB: FilterGroup = { operator: 'or', conditions: [a, b] }
const orCD: FilterGroup = { operator: 'or', conditions: [c, d] }
const orSingle: FilterGroup = { operator: 'or', conditions: [a] }
const emptyAnd: FilterGroup = { operator: 'and', conditions: [] }
const emptyOr: FilterGroup = { operator: 'or', conditions: [] }
const emptyObj: FilterInput = {}

describe('andFilters', () => {
  const cases: { name: string; left: FilterInput; right: FilterInput; expected: FilterGroup | undefined }[] = [
    // Rule 2: an "or" group is kept whole inside the outer "and"
    {
      name: '"or" on the left with "and" on the right',
      left: orAB,
      right: andC,
      expected: { operator: 'and', conditions: [orAB, c] },
    },
    {
      name: '"and" on the left with "or" on the right',
      left: andC,
      right: orAB,
      expected: { operator: 'and', conditions: [c, orAB] },
    },
    {
      name: '"or" on both sides',
      left: orAB,
      right: orCD,
      expected: { operator: 'and', conditions: [orAB, orCD] },
    },
    {
      name: 'single-condition "or" is still kept whole',
      left: orSingle,
      right: andC,
      expected: { operator: 'and', conditions: [orSingle, c] },
    },
    {
      name: 'existing "and" containing a nested "or" stays one level deep',
      left: { operator: 'and', conditions: [orAB, c] },
      right: { operator: 'and', conditions: [d] },
      expected: { operator: 'and', conditions: [orAB, c, d] },
    },

    // Rule 3: "and" (or omitted operator) lists conditions directly, left first
    {
      name: 'two "and" groups list left conditions first then right',
      left: andAB,
      right: andC,
      expected: { operator: 'and', conditions: [a, b, c] },
    },
    {
      name: 'omitted operator on the left is treated as "and"',
      left: noOpAB,
      right: andC,
      expected: { operator: 'and', conditions: [a, b, c] },
    },
    {
      name: 'omitted operator on the right is treated as "and"',
      left: andA,
      right: noOpC,
      expected: { operator: 'and', conditions: [a, c] },
    },

    // Rule 4: missing, {}, or empty group means no condition
    {
      name: 'undefined on the left returns right',
      left: undefined,
      right: andC,
      expected: andC,
    },
    {
      name: 'null on the right returns left',
      left: orAB,
      right: null,
      expected: orAB,
    },
    {
      name: '{} on the left returns right',
      left: emptyObj,
      right: andC,
      expected: andC,
    },
    {
      name: '{} on the right returns left',
      left: orAB,
      right: emptyObj,
      expected: orAB,
    },
    {
      name: 'empty "and" group on the left returns right',
      left: emptyAnd,
      right: orAB,
      expected: orAB,
    },
    {
      name: 'empty "or" group on the right returns left',
      left: andA,
      right: emptyOr,
      expected: andA,
    },
    {
      name: 'both undefined returns undefined',
      left: undefined,
      right: undefined,
      expected: undefined,
    },
    {
      name: '{} and empty group returns undefined',
      left: emptyObj,
      right: emptyAnd,
      expected: undefined,
    },
  ]

  it.each(cases)('$name', ({ left, right, expected }) => {
    expect(andFilters(left, right)).toEqual(expected)
  })

  it('does not mutate inputs and keeps an "or" group unchanged inside the result', () => {
    const left: FilterGroup = Object.freeze({
      operator: 'or',
      conditions: Object.freeze([Object.freeze({ ...a }), Object.freeze({ ...b })]) as FilterCondition[],
    })
    const right: FilterGroup = Object.freeze({
      operator: 'and',
      conditions: Object.freeze([Object.freeze({ ...c })]) as FilterCondition[],
    })

    const combined = andFilters(left, right)
    expect(combined).toEqual({ operator: 'and', conditions: [left, c] })
    expect(combined?.conditions[0]).toBe(left)
    expect(andFilters(left, undefined)).toBe(left)
    expect(andFilters({}, right)).toBe(right)
  })
})
