/** The Replay tab's run picker: name and date in every option, search, paging, keyboard, the remembered run, and the empty and old-server states. */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MissionReplay } from './MissionReplay'
import { flownAt } from './ReplayPicker'
import { api, ApiError, type ReplayFlight, type ReplayFlightPage, type ReplayFlightSummary } from '../services/api'

vi.mock('../services/api', async importOriginal => ({ ...(await importOriginal<typeof import('../services/api')>()), api: { replayFlights: vi.fn(), replayFlight: vi.fn() } }))
vi.mock('./CesiumLiveMap', () => ({ CesiumLiveMap: () => <div data-testid="cesium-map"/> }))
const apiMock = vi.mocked(api)

const flownWhen = (day: number, hour: number) => new Date(2026, 11, day, hour, 30).toISOString()      // local time: the label reads the same anywhere
const summary = (id: string, title: string, day: number, hour = 18, extra: Partial<ReplayFlightSummary> = {}): ReplayFlightSummary => ({
  deployment_id: id, flight: 1, flights_of_mission: 1, title, version: 1, deployed_at: flownWhen(day, 9), first_run_at: flownWhen(day, hour), last_finished_at: flownWhen(day, hour + 1),
  runs: 2, aircraft: ['px4-1', 'px4-2'], active: false, track_samples: 40, status: 'completed', ...extra,
})
const loaded = (item: ReplayFlightSummary): ReplayFlight => ({
  deployment_id: item.deployment_id, flight: item.flight, flights_of_mission: item.flights_of_mission, title: item.title, version: 1, start_at: item.first_run_at, end_at: item.last_finished_at!,
  aircraft: [{ aircraft_id: 'px4-1', planned_role: 'primary', in_plan: true, planned_route: [], planned_route_source: 'planned', runs: [], track: [], track_source: 'flown' }],
  runtime_routes: [], levels: [], actions: [], attacks: [], flight_events: [], notes: [],
})

const all = [
  summary('kup-new', 'Kupwara patrol', 15, 7, { status: 'failed', track_samples: 0 }),
  summary('kup-old', 'Kupwara patrol', 14),
  summary('uri', 'Uri survey', 2, 10, { flight: 2, flights_of_mission: 3, status: 'aborted', aircraft: ['px4-1'] }),
]
/** A stand-in for the server: newest first, search on the name, `size` rows per page. */
const serve = (rows: ReplayFlightSummary[], size = 30) => apiMock.replayFlights.mockImplementation(async (query = {}): Promise<ReplayFlightPage> => {
  const found = rows.filter(row => !query.q || (row.title ?? '').toLowerCase().includes(query.q.toLowerCase()))
  const offset = query.offset ?? 0
  return { flights: found.slice(offset, offset + size), total: found.length, offset, limit: size, has_more: offset + size < found.length }
})
const answer = (rows: ReplayFlightSummary[] = all) => apiMock.replayFlight.mockImplementation(async (id: string) => loaded(rows.find(row => row.deployment_id === id)!))

const box = () => screen.getByRole('combobox', { name: 'Run to replay' }) as HTMLInputElement
// The picker's own rows (the playback-speed and basemap selects have options too).
const rows = () => { const list = screen.queryByRole('listbox'); return list ? within(list).queryAllByRole('option') : [] }
const options = () => rows().map(option => option.textContent ?? '')
const ready = async () => { await waitFor(() => expect(box().value).not.toBe('')) }

afterEach(() => { cleanup(); vi.clearAllMocks(); window.sessionStorage.clear() })

describe('the replay run picker', () => {
  it('writes the date the way a person reads it', () => {
    expect(flownAt(new Date(2026, 11, 14, 18, 30).toISOString())).toBe('14 Dec 2026, 18:30')
    expect(flownAt(new Date(2026, 8, 2, 9, 5).toISOString())).toBe('2 Sep 2026, 09:05')
  })

  it('opens the newest run and lists every run with name, date, status, aircraft count and whether a track was recorded', async () => {
    serve(all); answer()
    render(<MissionReplay/>)
    await ready()
    expect(box().value).toBe('Kupwara patrol, 15 Dec 2026, 07:30')
    expect(apiMock.replayFlight).toHaveBeenCalledWith('kup-new', 1)
    fireEvent.click(box())
    expect(options()).toEqual([
      'Kupwara patrol, 15 Dec 2026, 07:30Failed · 2 aircraft · no recorded track',
      'Kupwara patrol, 14 Dec 2026, 18:30Completed · 2 aircraft',                       // the same name: the date and time tell them apart
      'Uri survey, 2 Dec 2026, 10:30Aborted · 1 aircraft · flight 2 of 3',
    ])
    expect(rows()[0].getAttribute('aria-selected')).toBe('true')
    expect(screen.getByText('3 of 3 runs')).toBeTruthy()
  })

  it('filters as the user types, says when nothing matches, and Escape closes without changing the run', async () => {
    serve(all); answer()
    render(<MissionReplay/>)
    await ready()
    fireEvent.click(box())
    fireEvent.change(box(), { target: { value: 'uri' } })
    await waitFor(() => expect(options()).toHaveLength(1))
    expect(apiMock.replayFlights).toHaveBeenLastCalledWith(expect.objectContaining({ q: 'uri', offset: 0, tz: expect.any(String) }))
    fireEvent.change(box(), { target: { value: 'leh' } })
    expect(await screen.findByText('No run matches “leh”.')).toBeTruthy()
    fireEvent.keyDown(box(), { key: 'Escape' })
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(box().value).toBe('Kupwara patrol, 15 Dec 2026, 07:30')
  })

  it('is worked from the keyboard: the arrows move, Enter opens the run', async () => {
    serve(all); answer()
    render(<MissionReplay/>)
    await ready()
    fireEvent.keyDown(box(), { key: 'ArrowDown' })
    expect(box().getAttribute('aria-expanded')).toBe('true')
    fireEvent.keyDown(box(), { key: 'ArrowDown' })
    fireEvent.keyDown(box(), { key: 'ArrowDown' })
    fireEvent.keyDown(box(), { key: 'ArrowUp' })
    const activeId = box().getAttribute('aria-activedescendant')!
    expect(document.getElementById(activeId)!.textContent).toContain('14 Dec 2026')
    fireEvent.keyDown(box(), { key: 'Enter' })
    await waitFor(() => expect(apiMock.replayFlight).toHaveBeenLastCalledWith('kup-old', 1))
    expect(screen.queryByRole('listbox')).toBeNull()
    await waitFor(() => expect(box().value).toBe('Kupwara patrol, 14 Dec 2026, 18:30'))
  })

  it('loads more with the button and on scrolling to the end, until every run is reached', async () => {
    const many = Array.from({ length: 70 }, (_, i) => summary(`run-${i}`, `Patrol ${i}`, 20))
    serve(many); answer(many)
    render(<MissionReplay/>)
    await ready()
    fireEvent.click(box())
    expect(options()).toHaveLength(30)
    expect(screen.getByText('30 of 70 runs')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }))
    await waitFor(() => expect(options()).toHaveLength(60))
    fireEvent.scroll(screen.getByRole('listbox'))                                          // jsdom has no layout: the end is "reached"
    await waitFor(() => expect(options()).toHaveLength(70))
    expect(apiMock.replayFlights).toHaveBeenLastCalledWith(expect.objectContaining({ offset: 60 }))
    expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull()
  })

  it('remembers the last run looked at while the app is open, and falls back to the newest if it no longer exists', async () => {
    serve(all); answer()
    const first = render(<MissionReplay/>)
    await ready()
    fireEvent.click(box())
    fireEvent.click(rows()[2])
    await waitFor(() => expect(box().value).toContain('Uri survey'))
    first.unmount()                                                                       // another tab, then back
    apiMock.replayFlight.mockClear()
    const second = render(<MissionReplay/>)
    await waitFor(() => expect(box().value).toContain('Uri survey'))
    expect(apiMock.replayFlight).toHaveBeenCalledWith('uri', 2)
    second.unmount()
    window.sessionStorage.setItem('trinetra.replay.selected', 'gone#1')
    apiMock.replayFlight.mockImplementation(async (id: string) => { if (id === 'gone') throw new ApiError('The deployment does not exist.', 404); return loaded(all[0]) })
    render(<MissionReplay/>)
    await waitFor(() => expect(box().value).toContain('15 Dec 2026'))
    expect(screen.queryByText('The deployment does not exist.')).toBeNull()
  })

  it('says plainly when nothing has been flown', async () => {
    serve([])
    render(<MissionReplay/>)
    expect(await screen.findByText(/No mission has been flown yet/)).toBeTruthy()
    expect(box().disabled).toBe(true)
    expect(apiMock.replayFlight).not.toHaveBeenCalled()
  })

  it('does not call a server too old to list runs "nothing flown": it says to restart it', async () => {
    apiMock.replayFlights.mockRejectedValue(new ApiError('Recorded run not found', 404))
    render(<MissionReplay/>)
    expect((await screen.findByRole('alert')).textContent).toContain('Restart the backend')
    expect(screen.queryByText(/No mission has been flown yet/)).toBeNull()
  })
})
