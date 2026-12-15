/** The Replay tab's CesiumJS map: what MissionReplay hands to the shared live map at each moment of the timeline. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MissionReplay } from './MissionReplay'
import { MAX_DRAWN_POINTS, countUntil, recordedSegments } from './replayMapModel'
import { api, type ReplayFlight } from '../services/api'

vi.mock('../services/api', async importOriginal => ({ ...(await importOriginal<typeof import('../services/api')>()), api: { replayFlights: vi.fn(), replayFlight: vi.fn() } }))
const seen = vi.hoisted(() => ({ props: null as null | Record<string, any>, unmounted: 0 }))
vi.mock('./CesiumLiveMap', async () => {
  const { useEffect } = await import('react')
  return { CesiumLiveMap: (props: Record<string, unknown>) => { seen.props = props; useEffect(() => () => { seen.unmounted += 1 }, []); return <div data-testid="cesium-map"/> } }
})
const apiMock = vi.mocked(api)

const T0 = Date.parse('2026-12-12T10:00:00Z')
const at = (s: number) => new Date(T0 + s * 1000).toISOString()
type Aircraft = ReplayFlight['aircraft'][number]
const track = (id: string, from: number, to: number): Aircraft['track'] => Array.from({ length: to - from + 1 }, (_, i) => [at(from + i), 34.08 + i * 1e-4, 74.03, 40, `run-${id}`])
const route = [{ latitude: 34.08, longitude: 74.03, altitude_m: 40, action: 'takeoff' }, { latitude: 34.09, longitude: 74.04, altitude_m: 40, action: 'land' }]
const craft = (id: string, role: string, planned: typeof route, points: Aircraft['track'], started = 0): Aircraft =>
  ({ aircraft_id: id, planned_role: role, in_plan: true, planned_route: planned, planned_route_source: 'planned', runs: [{ id: `run-${id}`, state: 'completed', reason: '', started_at: at(started), finished_at: at(120) }], track: points, track_source: 'flown' })
const flight = (overrides: Partial<ReplayFlight> = {}): ReplayFlight => ({
  deployment_id: 'dep-1', flight: 1, flights_of_mission: 1, title: 'Uri test', version: 1, start_at: at(0), end_at: at(120),
  aircraft: [craft('px4-1', 'primary', route, track('px4-1', 0, 100)), craft('px4-2', 'standby', [], track('px4-2', 70, 120), 65)],
  runtime_routes: [{ aircraft_id: 'px4-2', run_id: 'run-px4-2', covering: 'px4-1', source: 'planned_at_runtime', waypoints: route }],
  levels: [{ at: at(50), aircraft_id: 'px4-1', level: 'watch', probability: 0.4, tier: 'Medium', text: '' }, { at: at(60), aircraft_id: 'px4-1', level: 'confirmed', probability: 0.9, tier: 'High', text: '' }],
  actions: [{ at: at(65), kind: 'handover', event_type: 'reassign', aircraft_id: 'px4-1', outcome: 'success', by: 'General', text: '', taker: 'px4-2' }],
  attacks: [{ aircraft_id: 'px4-1', type: 'offset', start_at: at(45), end_at: at(95), source: 'attack_lab_record', how: '' }],
  flight_events: [], notes: [], ...overrides,
})

const open = async (value: ReplayFlight) => {
  apiMock.replayFlights.mockResolvedValue({ flights: [{ deployment_id: 'dep-1', flight: 1, flights_of_mission: 1, title: 'Uri test', version: 1, deployed_at: at(-60), first_run_at: at(0), last_finished_at: at(120), runs: 2, aircraft: ['px4-1'], active: false, track_samples: 10, status: 'completed' }], total: 1, offset: 0, limit: 30, has_more: false })
  apiMock.replayFlight.mockResolvedValue(value)
  const view = render(<MissionReplay/>)
  await screen.findByTestId('cesium-map')
  return view
}
const seek = (seconds: number) => fireEvent.change(screen.getByLabelText('Replay time'), { target: { value: String(seconds * 1000) } })
const vehicleIds = () => (seen.props!.vehicles as { id: string }[]).map(item => item.id)
const markerLabels = () => (seen.props!.markers as { label: string }[]).map(item => item.label)

beforeEach(() => { seen.props = null; seen.unmounted = 0; vi.stubGlobal('WebGLRenderingContext', function WebGLRenderingContext() {}) })
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); window.sessionStorage.clear() })

describe('Replay on the CesiumJS map', () => {
  it('gives the map the planned route, the recorded paths and exact (not extrapolated) positions', async () => {
    await open(flight())
    expect(seen.props!.overlay.routes.map((r: { uavId: string }) => r.uavId)).toEqual(['px4-1'])
    expect(seen.props!.recorded.map((r: { id: string; segments: unknown[] }) => [r.id, r.segments.length])).toEqual([['px4-1', 1], ['px4-2', 1]])
    expect(seen.props!.exactPositions).toBe(true)
    expect(seen.props!.until).toBe(T0)
    expect(vehicleIds()).toEqual(['px4-1'])
    expect(markerLabels()).toEqual([])
    expect(seen.props!.runtimeRoutes).toEqual([])
  })

  it('moves with the timeline: positions, level colour, markers and the hand-over route appear at their own moment', async () => {
    await open(flight())
    seek(55)
    expect(seen.props!.until).toBe(T0 + 55_000)
    expect(seen.props!.tones['px4-1'].word).toBe('Watch')
    expect(markerLabels()).toEqual(['px4-1: Watch', 'px4-1: attack starts'])
    seek(75)
    expect(vehicleIds()).toEqual(['px4-1', 'px4-2'])
    expect(seen.props!.vehicles[0].position.latitude).toBeCloseTo(34.08 + 75e-4, 6)
    expect(seen.props!.tones['px4-1'].word).toBe('Confirmed')
    expect(markerLabels()).toContain('px4-1: Hand-over')
    expect(seen.props!.runtimeRoutes).toMatchObject([{ aircraft_id: 'px4-2', kind: 'handover', covering: 'px4-1' }])
    seek(10)
    expect(markerLabels()).toEqual([])
    expect(seen.props!.tones).toEqual({})
  })

  it('handles one aircraft, and a flight with no recorded track (planned routes only, said plainly)', async () => {
    await open(flight({ aircraft: [craft('px4-1', 'primary', route, [])], runtime_routes: [], levels: [], actions: [], attacks: [] }))
    seek(60)
    expect(vehicleIds()).toEqual([])
    expect(seen.props!.recorded).toEqual([{ id: 'px4-1', color: expect.any(String), segments: [] }])
    expect(seen.props!.overlay.routes).toHaveLength(1)
    expect(seen.props!.emptyNotice).toMatch(/No recorded track/)
  })

  it('offers the offline basemap and removes the map when the tab is left', async () => {
    const view = await open(flight())
    fireEvent.change(screen.getByLabelText('Replay basemap'), { target: { value: 'offline' } })
    expect(seen.props!.basemap).toBe('offline')
    view.unmount()
    expect(seen.unmounted).toBe(1)
  })

  it('falls back to the plain drawing when the browser has no WebGL', async () => {
    vi.unstubAllGlobals()
    apiMock.replayFlights.mockResolvedValue({ flights: [{ deployment_id: 'dep-1', flight: 1, flights_of_mission: 1, title: 'Uri test', version: 1, deployed_at: at(-60), first_run_at: at(0), last_finished_at: at(120), runs: 2, aircraft: ['px4-1'], active: false, track_samples: 10, status: 'completed' }], total: 1, offset: 0, limit: 30, has_more: false })
    apiMock.replayFlight.mockResolvedValue(flight())
    render(<MissionReplay/>)
    const map = await screen.findByRole('img', { name: /Map of the flight/ })
    expect(map.tagName.toLowerCase()).toBe('svg')
    expect(screen.queryByTestId('cesium-map')).toBeNull()
  })
})

describe('long flights stay light', () => {
  it('a flight of over an hour with six aircraft loads, and the plain drawing thins it instead of building a huge line', async () => {
    vi.unstubAllGlobals()
    const long = Array.from({ length: 6 }, (_, n) => craft(`px4-${n + 1}`, 'primary', route,
      Array.from({ length: 30_000 }, (_, i) => [at(i), 34 + i * 1e-6, 74 + n * 1e-3, 40, `run-${n}`] as Aircraft['track'][number])))       // 180 000 samples in all
    apiMock.replayFlights.mockResolvedValue({ flights: [{ deployment_id: 'dep-1', flight: 1, flights_of_mission: 1, title: 'Uri test', version: 1, deployed_at: at(-60), first_run_at: at(0), last_finished_at: at(30_000), runs: 6, aircraft: ['px4-1'], active: false, track_samples: 180_000, status: 'completed' }], total: 1, offset: 0, limit: 30, has_more: false })
    apiMock.replayFlight.mockResolvedValue(flight({ aircraft: long, end_at: at(30_000), runtime_routes: [], levels: [], actions: [], attacks: [] }))
    render(<MissionReplay/>)
    await screen.findByRole('img', { name: /Map of the flight/ })
    fireEvent.change(screen.getByLabelText('Replay time'), { target: { value: String(29_999_000) } })
    const lines = [...document.querySelectorAll('[data-kind="flown"]')]
    expect(lines).toHaveLength(6)
    for (const line of lines) expect(line.getAttribute('points')!.split(' ').length).toBeLessThanOrEqual(MAX_DRAWN_POINTS + 2)
  })

  const points = (count: number) => Array.from({ length: count }, (_, i) => ({ t: i * 1000, lat: 34 + i * 1e-6, lon: 74, alt: 40 }))
  it('thins a long track for drawing, keeps both ends, and never joins across a gap', () => {
    const [long] = recordedSegments(points(36_000))
    expect(long.length).toBeLessThanOrEqual(MAX_DRAWN_POINTS + 1)
    expect([long[0].t, long[long.length - 1].t]).toEqual([0, 35_999_000])
    const gappy = [...points(10), ...points(10).map(p => ({ ...p, t: p.t + 60_000 }))]
    expect(recordedSegments(gappy).map(segment => segment.length)).toEqual([10, 10])
  })
  it('counts the points recorded up to a moment', () => {
    const segment = points(5)
    expect([countUntil(segment, -1), countUntil(segment, 0), countUntil(segment, 2500), countUntil(segment, 99_000)]).toEqual([0, 1, 3, 5])
  })
})
