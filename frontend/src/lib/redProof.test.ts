import { describe, expect, it } from 'vitest'

describe('MF-049 red proof', () => {
  it('fails deliberately to verify CI frontend check turns red', () => {
    expect(1).toBe(2)
  })
})
