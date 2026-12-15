/** Run records keep every stored score; only the chart is thinned, and a short spike must survive the thinning. */
import { describe, expect, it } from 'vitest'
import { thinnedForDrawing } from './RunRecords'
import type { RunTimelinePoint } from './attackLabTypes'

const series = (count: number): RunTimelinePoint[] => Array.from({ length: count }, (_, i) => ({ t: i, score: 10, tier: 'Low', attacked: false }))

describe('drawing a long run record', () => {
  it('leaves a short series as it is', () => {
    const points = series(900)
    expect(thinnedForDrawing(points)).toBe(points)
  })

  it('draws a long one with far fewer points and keeps the ends, a one-second spike, a one-second dip and the time order', () => {
    const points = series(30_000)
    points[12_345] = { ...points[12_345], score: 97, tier: 'Critical' }
    points[20_001] = { ...points[20_001], score: 0 }
    const drawn = thinnedForDrawing(points)
    expect(drawn.length).toBeLessThanOrEqual(1_402)
    expect(drawn[0]).toBe(points[0])
    expect(drawn[drawn.length - 1]).toBe(points[points.length - 1])
    expect(drawn).toContain(points[12_345])
    expect(drawn).toContain(points[20_001])
    expect(drawn.every((point, i) => i === 0 || point.t > drawn[i - 1].t)).toBe(true)
    expect(points).toHaveLength(30_000)                       // the stored series is untouched
  })
})
