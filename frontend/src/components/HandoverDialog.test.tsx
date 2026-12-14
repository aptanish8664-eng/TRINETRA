/** The Reassign dialog runs the hand-over as a job and shows the server's steps as they change; nothing is inferred in the browser. */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { ReassignDialog, HANDOVER_POLL_MS } from './MissionControlRedesign'
import { runtimeRouteLabel } from './CesiumLiveMap'
import { api, type HandoverJob, type HandoverStep } from '../services/api'

vi.mock('../services/api', () => ({ api: { reassignOptions: vi.fn(), startHandover: vi.fn(), handoverJob: vi.fn(), reassign: vi.fn() } }))
vi.mock('./Toasts', () => ({ toast: vi.fn() }))

const apiMock = vi.mocked(api)
const rejoin = { index: 2, waypoint_number: 3, of: 6, latitude: 34, longitude: 74, altitude_m: 60, distance_m: 40, why: 'its own next waypoint', is_landing: false, remaining_waypoints: 4 }
const candidate = (id: string, role: string, ready = true) => ({ aircraft_id: id, role, state: 'on the ground', has_active_run: false, run_state: null, battery_percent: 95, link: 'connected', distance_from_task_m: 300, monitor_state: null, ready, not_ready_reasons: ready ? [] : ['its battery is 20%, below the 40% minimum'], verified: ready })
const KEYS: [string, string][] = [['checks', 'Checks before any command'], ['release_taker', "Release the taker's own run"], ['start_taker', 'Start the taker on the remaining route'], ['taker_flying', 'Taker flying the route'],
  ['command_original', 'Command the original aircraft'], ['roles', 'Swap roles and record the hand-over'], ['original_safe', 'Original aircraft confirmed safe'], ['land_fallback', 'Land fallback (only if Return / Land is not confirmed)']]
const job = (state: HandoverJob['state'], statuses: Record<string, HandoverStep['status']>, details: Record<string, string> = {}): HandoverJob => ({
  id: 'job-1', deployment_id: 'dep', aircraft_id: 'px4-1', taker: 'px4-3', original: 'return_to_launch', state, outcome: state === 'running' ? '' : 'px4-3 took over px4-1\'s route.', created_at: '2026-12-12T10:00:00Z',
  finished_at: null, by: 'Test General', rejoin, result: null, error: null,
  steps: KEYS.map(([key, label]) => ({ key, label, status: statuses[key] ?? 'pending', detail: details[key] ?? '', started_at: null, finished_at: null })),
})

afterEach(() => { cleanup(); vi.clearAllMocks(); vi.useRealTimers() })

describe('ReassignDialog as a hand-over job', () => {
  it('starts the job, then shows each step the server reports, including the Land fallback', async () => {
    apiMock.reassignOptions.mockResolvedValue({ aircraft_id: 'px4-1', role: 'primary', run_state: 'executing', rejoin, candidates: [candidate('px4-3', 'standby'), candidate('px4-2', 'decoy')],
      original_choices: [{ value: 'hold', label: 'Hold (pause the mission)', meaning: 'holds' }, { value: 'return_to_launch', label: 'Return to launch', meaning: 'flies back' }], what_happens: '' })
    apiMock.startHandover.mockResolvedValue({ job: job('running', { checks: 'ok' }) })
    apiMock.handoverJob.mockResolvedValue({ job: job('handed_over', { checks: 'ok', release_taker: 'skipped', start_taker: 'ok', taker_flying: 'ok', command_original: 'ok', roles: 'ok', original_safe: 'running', land_fallback: 'ok' },
      { land_fallback: 'Land sent: px4-1 did not show Return to launch within 30 s.' }) })
    const onDone = vi.fn()
    render(<ReassignDialog aircraftId="px4-1" deploymentId="dep" onClose={vi.fn()} onDone={onDone}/>)
    await screen.findByText(/Standby aircraft are listed first/)
    const radios = screen.getAllByRole('radio')
    expect((radios[0] as HTMLInputElement).value).toBe('px4-3')                 // the server's order is kept: standby first
    fireEvent.click(radios[0])
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'return_to_launch' } })
    expect(screen.getByText(/\(and only px4-1\) is told to land where it is/)).toBeTruthy()
    vi.useFakeTimers({ shouldAdvanceTime: true })
    fireEvent.click(screen.getByRole('button', { name: 'CONFIRM REASSIGN' }))
    await waitFor(() => expect(apiMock.startHandover).toHaveBeenCalledWith('px4-1', 'dep', 'px4-3', 'return_to_launch'))
    expect(await screen.findByText('Handing over…')).toBeTruthy()
    expect(apiMock.reassign).not.toHaveBeenCalled()
    await act(async () => { vi.advanceTimersByTime(HANDOVER_POLL_MS + 10) })
    await waitFor(() => expect(screen.getByText(/being brought to safety/)).toBeTruthy())
    const fallback = document.querySelector('[data-step="land_fallback"]')!
    expect(fallback.getAttribute('data-status')).toBe('ok')
    expect(fallback.textContent).toContain('did not show Return to launch')
    expect(document.querySelector('[data-step="original_safe"]')!.getAttribute('data-status')).toBe('running')
    expect(onDone).toHaveBeenCalled()
  })

  it('shows a refusal and keeps the dialog open with nothing started', async () => {
    apiMock.reassignOptions.mockResolvedValue({ aircraft_id: 'px4-1', role: 'primary', run_state: 'executing', rejoin, candidates: [candidate('px4-2', 'standby')],
      original_choices: [{ value: 'hold', label: 'Hold', meaning: 'holds' }], what_happens: '' })
    apiMock.startHandover.mockRejectedValue(new Error('px4-2 cannot be part of a new hand-over: it is taking over px4-4\'s route right now.'))
    render(<ReassignDialog aircraftId="px4-1" deploymentId="dep" onClose={vi.fn()} onDone={vi.fn()}/>)
    fireEvent.click(await screen.findByRole('radio'))
    fireEvent.click(screen.getByRole('button', { name: 'CONFIRM REASSIGN' }))
    expect((await screen.findByRole('alert')).textContent).toContain('taking over px4-4')
    expect(screen.queryByLabelText('Hand-over steps')).toBeNull()
  })
})

describe('runtime route label', () => {
  it('says plainly that the route is not the approved plan', () => {
    expect(runtimeRouteLabel({ aircraft_id: 'px4-3', run_id: 'r', covering: 'px4-1', kind: 'handover', waypoints: [] })).toBe('RUNTIME ROUTE px4-3 (covering px4-1)')
    expect(runtimeRouteLabel({ aircraft_id: 'px4-1', run_id: 'r', covering: null, kind: 'resume', waypoints: [] })).toBe('RUNTIME ROUTE px4-1 (resumed)')
  })
})
