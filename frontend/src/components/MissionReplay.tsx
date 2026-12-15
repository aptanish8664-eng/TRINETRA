import { useCallback, useEffect, useMemo, useRef, useState, memo, type CSSProperties } from 'react'
import { Maximize2, Pause, Play, RotateCcw } from 'lucide-react'
import { api, ApiError, type ReplayFlight, type ReplayLevel } from '../services/api'
import { ReplayPicker, flightKey, runLabel } from './ReplayPicker'
import './mission-replay.css'
import { CesiumLiveMap } from './CesiumLiveMap'
import { readLiveBasemap, storeLiveBasemap, type StoredBasemap } from './basemapPreference'
import { LEVEL_COLORS, countUntil, recordedSegments, replayMarkers, replayOverlay, replayVehicle, runtimeRoutesAt } from './replayMapModel'

/**
 * Mission replay: a finished (or running) flight played back from STORED data only (GET /api/replay/flights/{id}).
 * Flown paths come from the recorded 1 Hz track; planned routes (the approved plan, and routes assigned at run time by a hand-over) are drawn
 * dashed and labelled "planned". Nothing is interpolated beyond the recorded samples and nothing is invented when a record is missing:
 * the server's notes say what is missing and are shown as they are.
 */

const SPEEDS = [1, 4, 10, 30]
const TICK_MS = 100
/** The CesiumJS map needs WebGL; without it the plain drawing below is used (same data, no imagery). */
export const hasWebGL = () => typeof window !== 'undefined' && typeof window.WebGLRenderingContext !== 'undefined'
const COLORS = ['#55d9ff', '#ffb35c', '#9b8cff', '#4fcf9a', '#ff7eb6', '#e8e36b']
const LEVEL_LABEL: Record<ReplayLevel, string> = { clear: 'Clear', watch: 'Watch', suspected: 'Suspected', confirmed: 'Confirmed' }
const ACTION_LABEL: Record<string, string> = {
  handover: 'Hand-over', handover_result: 'Hand-over result', reallocation: 'Reallocation', reallocation_result: 'Reallocation result', return: 'Return to launch', land: 'Land', restart: 'Restart', pause: 'Hold', resume: 'Resume',
  resume_on_track: 'Resume on track', continue_monitoring: 'Keep monitoring', start: 'Start', disarm: 'Disarm', switch_primary: 'Switch primary', acknowledge: 'Acknowledge', response: 'Response',
}

const ms = (iso: string) => Date.parse(iso)
export function clockLabel(offsetMs: number): string {
  const total = Math.max(0, Math.round(offsetMs / 1000))
  const minutes = Math.floor(total / 60)
  return `T+${String(minutes).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`
}

type Point = { t: number; lat: number; lon: number; alt: number | null }

/** The recorded position at time t: between two samples linearly, never before the first or after the last one (no extrapolation). */
export function positionAt(track: Point[], t: number): Point | null {
  if (!track.length || t < track[0].t) return null
  if (t >= track[track.length - 1].t) return track[track.length - 1]
  let lo = 0, hi = track.length - 1
  while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (track[mid].t <= t) lo = mid; else hi = mid }
  const a = track[lo], b = track[hi]
  if (b.t - a.t > 5000) return a                         // a gap in the recording: hold the last recorded position, do not draw a line through the gap
  const f = (t - a.t) / (b.t - a.t || 1)
  return { t, lat: a.lat + (b.lat - a.lat) * f, lon: a.lon + (b.lon - a.lon) * f, alt: a.alt }
}

/** The threat level of one aircraft at time t (Clear before its first recorded change). */
export function levelAt(levels: ReplayFlight['levels'], aircraftId: string, t: number): ReplayLevel {
  let current: ReplayLevel = 'clear'
  for (const item of levels) {
    if (item.aircraft_id !== aircraftId) continue
    if (ms(item.at) > t) break
    current = item.level
  }
  return current
}

type TimelineEvent = { at: number; aircraftId: string | null; kind: 'level' | 'action' | 'attack_start' | 'attack_end' | 'flight'; label: string; detail: string; tone: string }

function buildEvents(flight: ReplayFlight): TimelineEvent[] {
  const events: TimelineEvent[] = []
  for (const item of flight.levels) events.push({ at: ms(item.at), aircraftId: item.aircraft_id, kind: 'level', label: `${LEVEL_LABEL[item.level]}`, detail: item.text, tone: item.level })
  for (const item of flight.actions) events.push({ at: ms(item.at), aircraftId: item.aircraft_id, kind: 'action', label: ACTION_LABEL[item.kind] ?? item.kind,
    detail: `${item.text}${item.by ? ` (by ${item.by})` : ''}${item.outcome !== 'success' ? ` [${item.outcome}]` : ''}`, tone: item.outcome === 'success' ? 'action' : 'refused' })
  for (const item of flight.attacks) {
    events.push({ at: ms(item.start_at), aircraftId: item.aircraft_id, kind: 'attack_start', label: `Attack starts${item.type ? ` (${item.type})` : ''}`, detail: item.how, tone: 'attack' })
    if (item.end_at) events.push({ at: ms(item.end_at), aircraftId: item.aircraft_id, kind: 'attack_end', label: 'Attack ends', detail: item.how, tone: 'attack' })
  }
  const FLIGHT = new Set(['armed', 'takeoff_complete', 'return_to_launch', 'landed', 'completed', 'aborted', 'failed', 'failsafe', 'link_lost'])
  for (const item of flight.flight_events) if (FLIGHT.has(item.type)) events.push({ at: ms(item.at), aircraftId: item.aircraft_id, kind: 'flight', label: item.type.replace(/_/g, ' '), detail: item.message, tone: 'flight' })
  return events.sort((a, b) => a.at - b.at)
}

/** The run last looked at, kept while the app is open in this tab. */
const REMEMBERED = 'trinetra.replay.selected'
const readRemembered = () => { try { return window.sessionStorage.getItem(REMEMBERED) } catch { return null } }
const remember = (key: string | null) => { try { if (key) window.sessionStorage.setItem(REMEMBERED, key); else window.sessionStorage.removeItem(REMEMBERED) } catch { /* no storage: nothing is remembered */ } }

/** The picker's value: a mission and one of its flights ("dep#2"); a bare id means the latest flight. */
function parseFlightKey(key: string): [string, number | undefined] {
  const at = key.lastIndexOf('#')
  if (at < 0) return [key, undefined]
  const number = Number(key.slice(at + 1))
  return [key.slice(0, at), Number.isInteger(number) && number > 0 ? number : undefined]
}

const percent = (at: number, start: number, duration: number) => `${Math.min(100, Math.max(0, ((at - start) / duration) * 100)).toFixed(3)}%`   // an action after the flight ended sits at the end

const ReplayEvents = memo(function ReplayEvents({ events, start, reached, onSeek }: { events: ReturnType<typeof buildEvents>; start: number; reached: number; onSeek: (at: number) => void }) {
  return <ol className="replay-events" aria-label="Events">
    {events.map((item, index) => <li key={index} className={`tone-${item.tone} ${item.at <= reached ? 'past' : 'future'}`}>
      <button type="button" onClick={() => onSeek(item.at)}><time>{clockLabel(item.at - start)}</time><b>{item.aircraftId ?? 'Mission'}</b> {item.label}</button>
      <small>{item.detail}</small>
    </li>)}
    {!events.length && <li className="replay-note">No levels, actions or attacks were recorded for this flight.</li>}
  </ol>
})

/** The timeline's lanes. The moving playhead is a CSS variable on the parent, so nothing here renders again while the replay plays. */
const ReplayLanes = memo(function ReplayLanes({ flight, events, colors, start, duration, onSeek }: { flight: ReplayFlight; events: ReturnType<typeof buildEvents>; colors: Map<string, string>; start: number; duration: number; onSeek: (at: number) => void }) {
  const mark = (item: ReturnType<typeof buildEvents>[number], index: number, where: string) =>
    <button key={index} type="button" className={`replay-mark kind-${item.kind}`} style={{ left: percent(item.at, start, duration) }} onClick={() => onSeek(item.at)} aria-label={`${item.label}${where} at ${clockLabel(item.at - start)}`} title={`${item.label}: ${item.detail}`}/>
  return <>
    {flight.aircraft.map(({ aircraft_id: aircraftId }) => {
      const changes = flight.levels.filter(item => item.aircraft_id === aircraftId)
      return <div key={aircraftId} className="replay-lane" data-lane={aircraftId}>
        <span className="replay-lane-name" style={{ borderColor: colors.get(aircraftId) }}>{aircraftId}</span>
        <div className="replay-lane-track">
          {changes.map((item, index) => {
            const from = ms(item.at), to = index + 1 < changes.length ? ms(changes[index + 1].at) : start + duration
            return item.level === 'clear' ? null : <span key={index} className={`replay-level level-${item.level}`} style={{ left: percent(from, start, duration), width: `${(((to - from) / duration) * 100).toFixed(3)}%` }} title={`${LEVEL_LABEL[item.level]} from ${clockLabel(from - start)}`}/>
          })}
          {events.filter(item => item.aircraftId === aircraftId && item.kind !== 'level' && item.kind !== 'flight').map((item, index) => mark(item, index, ` on ${aircraftId}`))}
          <span className="replay-playhead" aria-hidden="true"/>
        </div>
      </div>
    })}
    {events.some(item => item.aircraftId === null) && <div className="replay-lane" data-lane="mission"><span className="replay-lane-name">Mission</span><div className="replay-lane-track">
      {events.filter(item => item.aircraftId === null).map((item, index) => mark(item, index, ''))}
      <span className="replay-playhead" aria-hidden="true"/></div></div>}
  </>
})

export function MissionReplay({ initialDeploymentId = null }: { initialDeploymentId?: string | null }) {
  const [selected, setSelected] = useState<string | null>(() => initialDeploymentId ?? readRemembered())
  const [selectedLabel, setSelectedLabel] = useState('')
  const [newest, setNewest] = useState<{ key: string; label: string } | null>(null)
  const [missing, setMissing] = useState<string | null>(null)        // a remembered run that no longer exists (or is another user's)
  const [reload, setReload] = useState(0)
  const [flight, setFlight] = useState<ReplayFlight | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [offset, setOffset] = useState(0)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(10)
  const [basemap, setBasemap] = useState<StoredBasemap>(readLiveBasemap)
  const [fitSignal, setFitSignal] = useState(1)
  const [picked, setPicked] = useState<string | null>(null)
  const webgl = hasWebGL()
  const newestRef = useRef(newest)
  newestRef.current = newest
  const shownKey = useRef<string | null>(null)

  const onSelect = useCallback((key: string, label: string) => { setSelected(key); setSelectedLabel(label); setMissing(null) }, [])
  const onNewest = useCallback((key: string, label: string) => setNewest({ key, label }), [])
  // Nothing chosen (first visit, or the remembered run is gone): the newest run.
  useEffect(() => { if (!selected && newest && newest.key !== missing) onSelect(newest.key, newest.label) }, [selected, newest, missing, onSelect])

  useEffect(() => {
    if (!selected) { setFlight(null); shownKey.current = null; return }
    let stopped = false
    const another = shownKey.current !== selected                     // a refresh of the run on screen keeps the playhead
    setLoading(true); setError('')
    if (another) { setPlaying(false); setOffset(0) }
    const [deploymentId, number] = parseFlightKey(selected)
    void api.replayFlight(deploymentId, number).then(value => {
      if (stopped) return
      shownKey.current = selected
      setFlight(value)
      setSelectedLabel(runLabel(value.title, value.start_at))
      remember(flightKey(value))
    }).catch(cause => {
      if (stopped) return
      setFlight(null)
      shownKey.current = null
      if (cause instanceof ApiError && cause.status === 404 && selected !== newestRef.current?.key) { remember(null); setMissing(selected); setSelected(null); setSelectedLabel('') }
      else setError(cause instanceof Error ? cause.message : String(cause))
    }).finally(() => { if (!stopped) setLoading(false) })
    return () => { stopped = true }
  }, [selected, reload])

  const start = flight ? ms(flight.start_at) : 0
  const duration = flight ? Math.max(1000, ms(flight.end_at) - start) : 1000
  const now = start + offset
  const durationRef = useRef(duration)
  durationRef.current = duration
  useEffect(() => {
    if (!playing) return
    const timer = window.setInterval(() => {
      setOffset(current => {
        const next = current + TICK_MS * speed
        if (next >= durationRef.current) { setPlaying(false); return durationRef.current }
        return next
      })
    }, TICK_MS)
    return () => window.clearInterval(timer)
  }, [playing, speed])

  const tracks = useMemo(() => new Map((flight?.aircraft ?? []).map(item => [item.aircraft_id, item.track.map(([at, lat, lon, alt]) => ({ t: ms(at), lat, lon, alt }))])), [flight])
  const colors = useMemo(() => new Map((flight?.aircraft ?? []).map((item, index) => [item.aircraft_id, COLORS[index % COLORS.length]])), [flight])
  const events = useMemo(() => (flight ? buildEvents(flight) : []), [flight])
  const hasTrack = (flight?.aircraft ?? []).some(item => item.track.length > 0)

  // ---- CesiumJS map inputs. Per flight (built once): planned routes and recorded paths. Per moment: positions, levels, markers, runtime routes.
  const overlay = useMemo(() => (flight ? replayOverlay(flight, colors) : undefined), [flight, colors])
  const recorded = useMemo(() => [...tracks].map(([id, track]) => ({ id, color: colors.get(id) ?? '#55d9ff', segments: recordedSegments(track) })), [tracks, colors])
  const roles = useMemo(() => Object.fromEntries((flight?.aircraft ?? []).flatMap(item => (item.planned_role ? [[item.aircraft_id, item.planned_role]] : []))), [flight])
  const vehicles = useMemo(() => [...tracks].flatMap(([id, track]) => {
    const here = positionAt(track, now)
    return here ? [replayVehicle(id, here, positionAt(track, now - 2000))] : []
  }), [tracks, now])
  const levelNow = (flight?.aircraft ?? []).map(item => `${item.aircraft_id}:${levelAt(flight!.levels, item.aircraft_id, now)}`).join(',')
  const tones = useMemo(() => Object.fromEntries(levelNow.split(',').flatMap(entry => {
    const [id, level] = [entry.slice(0, entry.lastIndexOf(':')), entry.slice(entry.lastIndexOf(':') + 1) as ReplayLevel]
    return level === 'clear' || !LEVEL_LABEL[level] ? [] : [[id, { color: LEVEL_COLORS[level], word: LEVEL_LABEL[level] }]]
  })), [levelNow])
  const markers = flight ? replayMarkers(flight, (id, t) => positionAt(tracks.get(id) ?? [], t), now, kind => ACTION_LABEL[kind] ?? kind) : []
  const runtimeRoutes = flight ? runtimeRoutesAt(flight, now) : []
  useEffect(() => { if (flight) setFitSignal(value => value + 1) }, [flight])

  // the map frame: every planned, runtime and flown point
  const frame = useMemo(() => {
    const points: { lat: number; lon: number }[] = []
    for (const item of flight?.aircraft ?? []) {
      for (const w of item.planned_route) points.push({ lat: w.latitude, lon: w.longitude })
      for (const p of tracks.get(item.aircraft_id) ?? []) points.push(p)
    }
    for (const route of flight?.runtime_routes ?? []) for (const w of route.waypoints) points.push({ lat: w.latitude, lon: w.longitude })
    if (!points.length) return null
    const lat0 = points.reduce((sum, p) => sum + p.lat, 0) / points.length
    const k = Math.cos((lat0 * Math.PI) / 180)
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity        // a loop: a long flight has too many points to spread into Math.min
    for (const p of points) { const x = p.lon * k; if (x < minX) minX = x; if (x > maxX) maxX = x; if (p.lat < minY) minY = p.lat; if (p.lat > maxY) maxY = p.lat }
    const W = 1000, H = 600, pad = 40
    const scale = Math.min((W - 2 * pad) / Math.max(maxX - minX, 1e-6), (H - 2 * pad) / Math.max(maxY - minY, 1e-6))
    const ox = (W - (maxX - minX) * scale) / 2, oy = (H - (maxY - minY) * scale) / 2
    const metresPerUnit = 111_320                         // one degree of latitude (and of longitude times cos(lat0)) in metres
    return { W, H, project: (lat: number, lon: number) => [ox + (lon * k - minX) * scale, H - (oy + (lat - minY) * scale)] as const, pxPerMetre: scale / metresPerUnit }
  }, [flight, tracks])
  const line = (pts: { lat: number; lon: number }[]) => (frame ? pts.map(p => frame.project(p.lat, p.lon).map(v => v.toFixed(1)).join(',')).join(' ') : '')
  const scaleBar = frame ? [100, 250, 500, 1000, 2000, 5000].find(m => m * frame.pxPerMetre >= 80) ?? 5000 : 0

  const startRef = useRef(start)
  startRef.current = start
  const seek = useCallback((at: number) => { setPlaying(false); setOffset(Math.min(durationRef.current, Math.max(0, at - startRef.current))) }, [])
  const reached = events.reduce((latest, item) => (item.at <= now && item.at > latest ? item.at : latest), -Infinity)     // the newest event passed
  const pct = (at: number) => percent(at, start, duration)

  return <section className="panel replay-page" aria-label="Mission replay">
    <div className="panel-heading"><div><span className="eyebrow">STORED FLIGHT DATA · SIMULATION ONLY</span><h3>Mission replay</h3></div>
      <button type="button" className="button-secondary" onClick={() => { setMissing(null); setReload(value => value + 1) }}><RotateCcw size={14}/> REFRESH</button></div>
    <ReplayPicker selected={flight ? flightKey(flight) : selected} selectedLabel={selectedLabel} onSelect={onSelect} onNewest={onNewest} reload={reload}/>
    {error && <p className="replay-note error" role="alert">{error}</p>}
    {loading && <p className="replay-note" role="status">Loading the flight…</p>}
    {flight && <>
      {flight.notes.length > 0 && <ul className="replay-notes" aria-label="What is missing or approximate">{flight.notes.map(note => <li key={note}>{note}</li>)}</ul>}
      <div className="replay-grid">
        <figure className="replay-map">
          {frame && webgl ? <div className="replay-cesium" role="img" aria-label={`Map of the flight at ${clockLabel(offset)}`}>
            <div className="replay-map-tools">
              <label>Basemap<select aria-label="Replay basemap" value={basemap} onChange={event => { const value = event.target.value as StoredBasemap; setBasemap(value); storeLiveBasemap(value) }}>
                <option value="street">Street</option><option value="satellite">Satellite</option><option value="offline">Offline</option></select></label>
              <button type="button" className="button-secondary" onClick={() => setFitSignal(value => value + 1)}><Maximize2 size={14}/> FIT TO FLIGHT</button>
            </div>
            <CesiumLiveMap vehicles={vehicles} selected={picked} onSelect={setPicked} overlay={overlay} basemap={basemap} roles={roles} fitSignal={fitSignal}
              runtimeRoutes={runtimeRoutes} recorded={recorded} until={now} markers={markers} tones={tones} exactPositions
              emptyNotice={hasTrack ? 'No aircraft had a recorded position yet at this moment' : 'No recorded track for this flight: planned routes only'}/>
          </div> : frame ? <svg viewBox={`0 0 ${frame.W} ${frame.H}`} role="img" aria-label={`Map of the flight at ${clockLabel(offset)}`}>
            {flight.aircraft.map(item => item.planned_route.length > 1 && <polyline key={`plan-${item.aircraft_id}`} className="replay-planned" points={line(item.planned_route.map(w => ({ lat: w.latitude, lon: w.longitude })))} stroke={colors.get(item.aircraft_id)} data-kind="planned"/>)}
            {flight.runtime_routes.map(route => <polyline key={`rt-${route.run_id}`} className="replay-runtime" points={line(route.waypoints.map(w => ({ lat: w.latitude, lon: w.longitude })))} data-kind="runtime"/>)}
            {flight.aircraft.map(item => {
              const here = positionAt(tracks.get(item.aircraft_id) ?? [], now)
              const level = levelAt(flight.levels, item.aircraft_id, now)
              const flown = (recorded.find(path => path.id === item.aircraft_id)?.segments ?? []).map(segment => {
                const passed = countUntil(segment, now)
                const shown = segment.slice(0, passed).map(p => ({ lat: p.latitude, lon: p.longitude }))
                if (here && passed > 0 && passed < segment.length && here.t > segment[passed - 1].t) shown.push(here)              // up to the aircraft
                return shown
              }).filter(shown => shown.length > 1)
              return <g key={item.aircraft_id}>
                {flown.map((shown, index) => <polyline key={index} className="replay-flown" points={line(shown)} stroke={colors.get(item.aircraft_id)} data-kind="flown"/>)}
                {here && <g className={`replay-craft level-${level}`} transform={`translate(${frame.project(here.lat, here.lon).join(',')})`} data-aircraft={item.aircraft_id}>
                  <circle r="9" fill={colors.get(item.aircraft_id)}/><text x="13" y="-10">{item.aircraft_id}{level !== 'clear' ? ` · ${LEVEL_LABEL[level]}` : ''}</text></g>}
              </g>
            })}
            {flight.attacks.map(item => {
              const here = positionAt(tracks.get(item.aircraft_id) ?? [], ms(item.start_at))
              return here && ms(item.start_at) <= now ? <g key={`atk-${item.aircraft_id}-${item.start_at}`} transform={`translate(${frame.project(here.lat, here.lon).join(',')})`} className="replay-attack-mark">
                <path d="M0,-11 L10,8 L-10,8 Z"/><title>{`Attack on ${item.aircraft_id} started here (${item.how})`}</title></g> : null
            })}
            <g className="replay-scale" transform={`translate(${frame.W - 30 - scaleBar * frame.pxPerMetre},${frame.H - 24})`}><line x1="0" x2={scaleBar * frame.pxPerMetre} y1="0" y2="0"/><text x="0" y="-6">{scaleBar >= 1000 ? `${scaleBar / 1000} km` : `${scaleBar} m`}</text></g>
          </svg> : <p className="replay-note">Nothing to draw: this flight has neither a recorded track nor a planned route.</p>}
          <figcaption className="replay-legend">
            <span><i className="swatch flown"/> Flown path (recorded, 1 sample/s)</span>
            <span><i className="swatch planned"/> Planned route (approved plan, not flown data)</span>
            {flight.runtime_routes.length > 0 && <span><i className="swatch runtime"/> Runtime route (assigned at {flight.actions.some(a => a.kind === 'reallocation') ? 'reallocation' : 'hand-over'}: planned, not flown data)</span>}
            <span><i className="swatch attack"/> Attack start</span>
            {!hasTrack && <span className="replay-warn">No flown track recorded: only planned routes are shown.</span>}
          </figcaption>
        </figure>
        <ReplayEvents events={events} start={start} reached={reached} onSeek={seek}/>
      </div>
      <div className="replay-controls">
        <button type="button" className="button-primary" onClick={() => { if (offset >= duration) setOffset(0); setPlaying(value => !value) }} aria-label={playing ? 'Pause' : 'Play'}>
          {playing ? <Pause size={16}/> : <Play size={16}/>}{playing ? 'PAUSE' : 'PLAY'}</button>
        <label className="replay-speed">Speed<select value={speed} onChange={event => setSpeed(Number(event.target.value))}>{SPEEDS.map(item => <option key={item} value={item}>{item}×</option>)}</select></label>
        <output className="replay-clock" aria-live="off">{clockLabel(offset)} / {clockLabel(duration)} · {new Date(now).toLocaleTimeString()}</output>
      </div>
      <div className="replay-timeline" style={{ '--playhead': pct(now) } as CSSProperties}>
        <input type="range" aria-label="Replay time" min={0} max={duration} step={1000} value={Math.min(offset, duration)} onChange={event => seek(start + Number(event.target.value))}/>
        <ReplayLanes flight={flight} events={events} colors={colors} start={start} duration={duration} onSeek={seek}/>
        <p className="replay-key"><span className="replay-level level-watch"/> Watch <span className="replay-level level-suspected"/> Suspected <span className="replay-level level-confirmed"/> Confirmed
          <span className="replay-mark kind-attack_start"/> Attack start <span className="replay-mark kind-attack_end"/> Attack end <span className="replay-mark kind-action"/> Operator action</p>
      </div>
    </>}
  </section>
}
