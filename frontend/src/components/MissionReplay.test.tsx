/** Mission replay: stored data only, planned data labelled as planned, a scrubbable timeline with play/pause, level lanes and markers. */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MissionReplay, clockLabel, levelAt, positionAt } from './MissionReplay'
import { api, type ReplayFlight } from '../services/api'

vi.mock('../services/api', async importOriginal => ({ ...(await importOriginal<typeof import('../services/api')>()), api: { replayFlights: vi.fn(), replayFlight: vi.fn() } }))
const apiMock = vi.mocked(api)

const T0 = Date.parse('2026-12-12T10:00:00Z')
const at = (s: number) => new Date(T0 + s * 1000).toISOString()
const track = (aircraft: string, from: number, to: number, lat0: number): ReplayFlight['aircraft'][number]['track'] =>
  Array.from({ length: to - from + 1 }, (_, i) => [at(from + i), lat0 + i * 1e-4, 74.03, 40, `run-${aircraft}`])
const route = [{ latitude: 34.08, longitude: 74.03, altitude_m: 40, action: 'takeoff' }, { latitude: 34.09, longitude: 74.04, altitude_m: 40, action: 'waypoint' }, { latitude: 34.1, longitude: 74.03, altitude_m: 40, action: 'land' }]

const flight = (overrides: Partial<ReplayFlight> = {}): ReplayFlight => ({
  deployment_id: 'dep-1', flight: 1, flights_of_mission: 1, title: 'Uri test', version: 1, start_at: at(0), end_at: at(120),
  aircraft: [
    { aircraft_id: 'px4-1', planned_role: 'primary', in_plan: true, planned_route: route, planned_route_source: 'planned', runs: [], track: track('px4-1', 0, 100, 34.08), track_source: 'flown' },
    { aircraft_id: 'px4-2', planned_role: 'standby', in_plan: true, planned_route: [], planned_route_source: 'planned', runs: [], track: track('px4-2', 70, 120, 34.081), track_source: 'flown' },
  ],
  runtime_routes: [{ aircraft_id: 'px4-2', run_id: 'run-px4-2', covering: 'px4-1', source: 'planned_at_runtime', waypoints: route }],
  levels: [{ at: at(50), aircraft_id: 'px4-1', level: 'watch', probability: 0.4, tier: 'Medium', text: 'rose to 40 %' },
    { at: at(60), aircraft_id: 'px4-1', level: 'suspected', probability: 0.7, tier: 'High', text: 'rose to 70 %' }],
  actions: [{ at: at(65), kind: 'handover', event_type: 'reassign', aircraft_id: 'px4-1', outcome: 'success', by: 'Test General', text: 'px4-2 took over px4-1\'s route', taker: 'px4-2' },
    { at: at(66), kind: 'return', event_type: 'mission_execution_abort', aircraft_id: 'px4-1', outcome: 'success', by: 'Test General', text: 'aborted', taker: null },
    { at: at(5), kind: 'restart', event_type: 'simulation_restart', aircraft_id: null, outcome: 'success', by: 'Test General', text: 'restarted', taker: null }],
  attacks: [{ aircraft_id: 'px4-1', type: 'offset', start_at: at(45), end_at: at(95), source: 'attack_lab_record', how: 'scheduled on the attack clock' }],
  flight_events: [], notes: [], ...overrides,
})

afterEach(() => { cleanup(); vi.clearAllMocks(); vi.useRealTimers(); window.sessionStorage.clear() })

const open = async (value: ReplayFlight) => {
  apiMock.replayFlights.mockResolvedValue({ flights: [{ deployment_id: 'dep-1', flight: 1, flights_of_mission: 1, title: 'Uri test', version: 1, deployed_at: at(-60), first_run_at: at(0), last_finished_at: at(120), runs: 3, aircraft: ['px4-1', 'px4-2'], active: false, track_samples: 152, status: 'completed' }], total: 1, offset: 0, limit: 30, has_more: false })
  apiMock.replayFlight.mockResolvedValue(value)
  render(<MissionReplay/>)
  await screen.findByRole('img', { name: /Map of the flight/ })
}

describe('MissionReplay', () => {
  it('draws flown paths solid and planned / runtime routes as labelled planned data', async () => {
    await open(flight())
    expect(apiMock.replayFlight).toHaveBeenCalledWith('dep-1', 1)
    expect(document.querySelectorAll('[data-kind="planned"]').length).toBe(1)          // px4-2 has no planned route of its own (standby)
    expect(document.querySelectorAll('[data-kind="runtime"]').length).toBe(1)
    expect(screen.getByText(/Planned route \(approved plan, not flown data\)/)).toBeTruthy()
    expect(screen.getByText(/Runtime route \(assigned at hand-over: planned, not flown data\)/)).toBeTruthy()
    expect(document.querySelectorAll('[data-kind="flown"]').length).toBe(0)             // at T+00:00 nothing has been flown yet
  })

  it('scrubbing moves the aircraft, the flown path, the level ring and the event list', async () => {
    await open(flight())
    fireEvent.change(screen.getByLabelText('Replay time'), { target: { value: String(62_000) } })
    expect(screen.getByText(/T\+01:02 \/ T\+02:00/)).toBeTruthy()
    const craft = document.querySelector('[data-aircraft="px4-1"]')!
    expect(craft.getAttribute('class')).toContain('level-suspected')
    expect(craft.textContent).toContain('Suspected')
    expect(document.querySelectorAll('[data-kind="flown"]').length).toBe(1)
    expect(document.querySelector('[data-aircraft="px4-2"]')).toBeNull()                 // its recording starts at T+01:10
    const past = Array.from(document.querySelectorAll('.replay-events li.past')).map(item => item.textContent)
    expect(past.some(text => text?.includes('Attack starts (offset)'))).toBe(true)
    expect(past.some(text => text?.includes('Hand-over'))).toBe(false)                    // at 65 s, still in the future
  })

  it('shows lanes with level segments and markers for attacks and operator actions; a marker seeks', async () => {
    await open(flight())
    const lane = document.querySelector('[data-lane="px4-1"]')!
    expect(lane.querySelectorAll('.replay-level.level-watch').length).toBe(1)
    expect(lane.querySelectorAll('.replay-level.level-suspected').length).toBe(1)
    fireEvent.click(screen.getByRole('button', { name: 'Hand-over on px4-1 at T+01:05' }))
    expect(screen.getByText(/T\+01:05 \/ T\+02:00/)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Attack starts (offset) on px4-1 at T+00:45' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Attack ends on px4-1 at T+01:35' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Return to launch on px4-1 at T+01:06' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Restart at T+00:05' })).toBeTruthy()      // the mission-wide lane
  })

  it('plays and pauses at the chosen speed', async () => {
    await open(flight())
    vi.useFakeTimers()
    fireEvent.change(screen.getByLabelText('Speed'), { target: { value: '10' } })
    fireEvent.click(screen.getByRole('button', { name: 'Play' }))
    await act(async () => { vi.advanceTimersByTime(1000) })                              // 1 s at 10x = 10 s of flight
    expect(screen.getByText(/T\+00:10 \/ T\+02:00/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
    await act(async () => { vi.advanceTimersByTime(2000) })
    expect(screen.getByText(/T\+00:10 \/ T\+02:00/)).toBeTruthy()
  })

  it('shows the server notes and warns when no flown track was recorded', async () => {
    const empty = flight({ notes: ['No flown positions were recorded for this flight (positions are recorded only for flights flown since the flight recorder was added). The map shows the PLANNED routes only.'] })
    empty.aircraft = empty.aircraft.map(item => ({ ...item, track: [] }))
    await open(empty)
    expect(screen.getByRole('list', { name: 'What is missing or approximate' }).textContent).toContain('PLANNED routes only')
    expect(screen.getByText('No flown track recorded: only planned routes are shown.')).toBeTruthy()
  })
})

describe('replay helpers', () => {
  it('lists each flight of a mission separately and loads the one picked', async () => {
    const summary = { deployment_id: 'dep-1', flights_of_mission: 2, title: 'Uri test', version: 1, deployed_at: at(-60), last_finished_at: at(120), runs: 1, aircraft: ['px4-1'], active: false, track_samples: 5, status: 'completed' as const }
    apiMock.replayFlights.mockResolvedValue({ flights: [{ ...summary, flight: 2, first_run_at: at(600) }, { ...summary, flight: 1, first_run_at: at(0) }], total: 2, offset: 0, limit: 30, has_more: false })
    apiMock.replayFlight.mockResolvedValue(flight())
    render(<MissionReplay/>)
    await screen.findByRole('img', { name: /Map of the flight/ })
    expect(apiMock.replayFlight).toHaveBeenLastCalledWith('dep-1', 2)
    fireEvent.click(screen.getByRole('combobox', { name: 'Run to replay' }))
    const rows = within(screen.getByRole('listbox')).getAllByRole('option')
    expect(rows.map(option => /flight [12] of 2/.exec(option.textContent ?? '')?.[0])).toEqual(['flight 2 of 2', 'flight 1 of 2'])
    fireEvent.click(rows[1])
    await waitFor(() => expect(apiMock.replayFlight).toHaveBeenLastCalledWith('dep-1', 1))
  })

  it('never extrapolates a position and holds across a recording gap', () => {
    const pts = [{ t: 0, lat: 0, lon: 0, alt: 0 }, { t: 1000, lat: 1, lon: 1, alt: 0 }, { t: 20_000, lat: 5, lon: 5, alt: 0 }]
    expect(positionAt(pts, -1)).toBeNull()
    expect(positionAt(pts, 500)!.lat).toBeCloseTo(0.5)
    expect(positionAt(pts, 10_000)!.lat).toBe(1)
    expect(positionAt(pts, 99_000)!.lat).toBe(5)
  })
  it('reads the level at a time and formats the clock', () => {
    const levels = flight().levels
    expect(levelAt(levels, 'px4-1', T0 + 10_000)).toBe('clear')
    expect(levelAt(levels, 'px4-1', T0 + 55_000)).toBe('watch')
    expect(levelAt(levels, 'px4-2', T0 + 90_000)).toBe('clear')
    expect(clockLabel(125_400)).toBe('T+02:05')
  })
})
