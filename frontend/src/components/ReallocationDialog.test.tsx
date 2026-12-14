/** The reallocation PROPOSAL: shown with a preview and summary, sent only on approval, and the cross-check panel says its ranging is simulated. */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ReallocationDialog, proposalRoutes } from './ReallocationDialog'
import { HANDOVER_POLL_MS } from './HandoverSteps'
import { proposalRouteLabel, runtimeRouteLabel } from './CesiumLiveMap'
import { CrossCheckPanel } from './ThreatMonitor'
import { api, ApiError, type HandoverJob, type ReallocationProposal } from '../services/api'
import type { CrossCheckBlock } from './attackLabTypes'

vi.mock('../services/api', () => {
  class ApiError extends Error { constructor(message: string, readonly status: number, readonly detail?: Record<string, unknown>) { super(message) } }
  return { ApiError, api: { reallocationProposal: vi.fn(), approveReallocation: vi.fn(), handoverJob: vi.fn() } }
})
vi.mock('./Toasts', () => ({ toast: vi.fn() }))

const apiMock = vi.mocked(api)
const rejoin = { index: 2, waypoint_number: 3, of: 6, latitude: 34, longitude: 74, altitude_m: 60, distance_m: 40, why: 'its own next waypoint', is_landing: false, remaining_waypoints: 4 }
const wp = (latitude: number, longitude: number, action = 'waypoint', from?: number) => ({ latitude, longitude, altitude_m: 30, action, inserted: from !== undefined, from_waypoint: from })
const proposal = (fingerprint: string, takers: string[] = ['px4-2']): ReallocationProposal => ({
  aircraft_id: 'px4-1', deployment_id: 'dep', lost_role: 'primary', run_state: 'executing', rejoin, tasks: [{ waypoint_number: 3, action: 'waypoint', hover_s: 0 }, { waypoint_number: 4, action: 'waypoint', hover_s: 0 }],
  fingerprint, assignments: takers.map(taker => ({ taker, role: 'standby', new_role: 'primary', state: 'on the ground', battery_percent: 95, has_own_route: false, waypoints_taken: [3, 4],
    runs: [{ from_waypoint: 3, to_waypoint: 4, inserted_after: 'its current position', extra_m: 420 }], altitude_m: 30, speed_mps: 8, extra_distance_m: 420, extra_time_s: 53, route_length_m: 420, route_time_s: 53,
    endurance_estimate_s: 17000, endurance_note: 'estimate', route: [wp(34, 74, 'takeoff'), wp(34.001, 74.001, 'waypoint', 3), wp(34.002, 74.001, 'waypoint', 4), wp(34, 74, 'land')] })),
  not_covered: [{ waypoint_number: 5, why: 'a payload release point is never reassigned (the payload is on the lost aircraft)' }], excluded: [{ aircraft_id: 'px4-3', why: ['its battery is 10%, below the 40% minimum'] }],
  considered: takers, warnings: [], totals: { extra_distance_m: 420, waypoints_assigned: 2, waypoints_total: 3, finish_estimate_s: 53 }, rules: ['Standby first.'], status: 'proposal', approved: false, note: '',
  original_choices: [{ value: 'hold', label: 'Hold (pause the mission)' }, { value: 'as_is', label: 'Leave it as it is' }],
})
const job = (state: HandoverJob['state']): HandoverJob => ({
  id: 'job-9', kind: 'reallocation', takers: ['px4-2'], deployment_id: 'dep', aircraft_id: 'px4-1', taker: 'px4-2', original: 'hold', state, outcome: state === 'running' ? '' : "px4-1's remaining waypoints were shared.", created_at: '2026-12-12T10:00:00Z',
  finished_at: null, by: 'Test General', rejoin, result: null, error: null,
  steps: [{ key: 'checks', label: 'Checks before any command', status: 'ok', detail: '', started_at: null, finished_at: null }, { key: 'start_px4-2', label: 'Start px4-2 on its merged route', status: state === 'running' ? 'running' : 'ok', detail: '', started_at: null, finished_at: null }],
})

afterEach(() => { cleanup(); vi.clearAllMocks(); vi.useRealTimers() })

describe('ReallocationDialog', () => {
  it('shows a proposal with preview and summary and sends nothing until it is approved', async () => {
    apiMock.reallocationProposal.mockResolvedValue({ proposal: proposal('abc0000000000000') })
    apiMock.approveReallocation.mockResolvedValue({ job: job('running') })
    apiMock.handoverJob.mockResolvedValue({ job: job('completed') })
    const routes: number[] = []
    render(<ReallocationDialog aircraftId="px4-1" deploymentId="dep" onClose={vi.fn()} onDone={vi.fn()} onProposalRoutes={value => routes.push(value.length)}/>)
    await screen.findByText('A PROPOSAL.')
    expect(screen.getByRole('img', { name: 'Preview of the proposed routes' })).toBeTruthy()
    expect(screen.getByText('3, 4')).toBeTruthy()
    expect(screen.getByText(/2 of 3 remaining waypoints covered/)).toBeTruthy()
    expect(screen.getByText(/Waypoint 5 is NOT covered: a payload release point/)).toBeTruthy()
    expect(screen.getByText(/Not considered: px4-3 \(its battery is 10%/)).toBeTruthy()
    expect(routes[routes.length - 1]).toBe(1)                                        // the preview layer is on
    expect(apiMock.approveReallocation).not.toHaveBeenCalled()
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'as_is' } })
    vi.useFakeTimers({ shouldAdvanceTime: true })
    fireEvent.click(screen.getByRole('button', { name: 'APPROVE AND REALLOCATE' }))
    await waitFor(() => expect(apiMock.approveReallocation).toHaveBeenCalledWith('px4-1', 'dep', 'abc0000000000000', 'as_is'))
    expect(await screen.findByText('Reallocating…')).toBeTruthy()
    expect(routes[routes.length - 1]).toBe(0)                                        // approved: no longer a proposal
    await act(async () => { vi.advanceTimersByTime(HANDOVER_POLL_MS + 10) })
    await waitFor(() => expect(screen.getByText('Reallocation complete.')).toBeTruthy())
  })

  it('shows the fresh proposal and does nothing more when the situation changed', async () => {
    apiMock.reallocationProposal.mockResolvedValue({ proposal: proposal('abc0000000000000') })
    apiMock.approveReallocation.mockRejectedValue(new ApiError('changed', 409, { code: 'proposal_changed', message: 'changed', proposal: proposal('def0000000000000', ['px4-3']) }))
    render(<ReallocationDialog aircraftId="px4-1" deploymentId="dep" onClose={vi.fn()} onDone={vi.fn()}/>)
    await screen.findByText('A PROPOSAL.')
    fireEvent.click(screen.getByRole('button', { name: 'APPROVE AND REALLOCATE' }))
    expect(await screen.findByText(/The situation changed, so nothing was done/)).toBeTruthy()
    expect(document.querySelector('[data-taker="px4-3"]')).toBeTruthy()
    expect(apiMock.handoverJob).not.toHaveBeenCalled()
  })

  it('shows why there is no proposal', async () => {
    apiMock.reallocationProposal.mockRejectedValue(new ApiError("No aircraft is ready to take over px4-1's waypoints.", 409, { code: 'no_takers', message: 'x' }))
    render(<ReallocationDialog aircraftId="px4-1" deploymentId="dep" onClose={vi.fn()} onDone={vi.fn()}/>)
    expect((await screen.findByRole('alert')).textContent).toContain('No aircraft is ready')
    expect((screen.getByRole('button', { name: 'APPROVE AND REALLOCATE' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('labels proposal routes as not approved, and runtime routes of a reallocation plainly', () => {
    const [route] = proposalRoutes(proposal('abc0000000000000'))
    expect(proposalRouteLabel(route)).toBe("PROPOSAL px4-2 (part of px4-1's route, not approved)")
    expect(runtimeRouteLabel({ ...route, kind: 'reallocation' })).toContain('own route + part of px4-1')
  })
})

describe('CrossCheckPanel', () => {
  const block: CrossCheckBlock = { state: 'active', mode: 'on', simulated_ranging: true, note: '', fleet_size: 3, attributable: true, score: 9.1, probability: 0.8,
    reason: 'distance to px4-2 differs by 38 m from its GPS-implied value', pairs: [{ peer: 'px4-2', measured_m: 40, gps_implied_m: 78, difference_m: -38, z: 9.1 }] }
  it('says the ranging is simulated and shows the differing distance', () => {
    render(<CrossCheckPanel block={block}/>)
    expect(screen.getByText('SIMULATED ranging')).toBeTruthy()
    expect(screen.getByText(/distance to px4-2 differs by 38 m/)).toBeTruthy()
    expect(screen.getByText('-38 m')).toBeTruthy()
  })
  it('says why it is inactive, and that evidence-only mode does not change the level', () => {
    const { rerender } = render(<CrossCheckPanel block={{ ...block, state: 'inactive', inactive_reason: 'needs at least two aircraft with a live link and a fresh pose', pairs: [], reason: null }}/>)
    expect(screen.getByLabelText('Cross-check (simulated ranging)').textContent).toContain('inactive: needs at least two aircraft')
    rerender(<CrossCheckPanel block={{ ...block, mode: 'evidence' }}/>)
    expect(screen.getByLabelText('Cross-check (simulated ranging)').textContent).toContain('evidence only, it does not change the level')
    rerender(<CrossCheckPanel block={null}/>)
    expect(screen.queryByLabelText('Cross-check (simulated ranging)')).toBeNull()
  })
})
