import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { AlertTriangle, Home, Pause, Play, PlaneLanding, RotateCcw } from 'lucide-react'
import { api, type AircraftSummary, type ExecutionView, type HandoverJob, type OriginalChoice, type ReassignOptions, type ResumePreview, type RuntimeRoute } from '../services/api'
import { HANDOVER_POLL_MS, HandoverSteps } from './HandoverSteps'
import { ReallocationDialog } from './ReallocationDialog'
import { ConfirmDialog } from './ConfirmDialog'
import { DetailDrawer } from './MissionControlPanels'
import { ROLE_COLORS, batteryTone, landState, type AircraftRow } from './missionControlModel'
import { toast } from './Toasts'
import './handover.css'

export { HANDOVER_POLL_MS, HandoverSteps }

const NO_DATA = 'no data'
const message = (cause: unknown) => (cause instanceof Error ? cause.message : String(cause))

/** Polls while the page is visible, refreshes the moment the tab becomes visible again, and reports a failure (never an empty success). */
export function useVisiblePolling<T>(load: (() => Promise<T>) | null, intervalMs: number): { value: T | null; error: string; refresh: () => void } {
  const [value, setValue] = useState<T | null>(null)
  const [error, setError] = useState('')
  const loadRef = useRef(load)
  loadRef.current = load
  const active = load !== null
  const run = useCallback(() => {
    const fn = loadRef.current
    if (!fn || (typeof document !== 'undefined' && document.hidden)) return
    void fn().then(next => { setValue(next); setError('') }).catch(cause => setError(message(cause)))
  }, [])
  useEffect(() => {
    if (!active) return
    run()
    const timer = window.setInterval(run, intervalMs)
    const onVisible = () => { if (!document.hidden) run() }
    document.addEventListener('visibilitychange', onVisible)
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisible) }
  }, [active, intervalMs, run])
  return { value, error, refresh: run }
}

// ---------------------------------------------------------------------------------------------------- aircraft: compact cards in a grid
/**
 * One compact card per aircraft (name, role, link, state, battery, altitude, route progress). A click selects it; the details of the selected aircraft are shown below the cards,
 * in the same panel, so nothing opens on top of a neighbour and the panel is as tall as its content needs.
 */
export function AircraftGrid({ rows, selectedId, onSelect, threatTiers, summary }: { rows: AircraftRow[]; selectedId: string | null; onSelect: (id: string) => void; threatTiers: Record<string, string>; summary: AircraftSummary | null }) {
  const bySummary = new Map((summary?.aircraft ?? []).map(item => [item.aircraft_id, item]))
  const selected = rows.find(row => row.id === selectedId) ?? rows[0] ?? null
  return <section className="panel mc-panel mc-aircraft" aria-label="Active aircraft" data-mc-panel="aircraft">
    <div className="panel-heading"><div><span className="eyebrow">AIRCRAFT</span><h3>Aircraft <span className="count-tag">{rows.length}</span></h3></div></div>
    {rows.length === 0 ? <div className="mc-empty"><span>No aircraft reported or deployed.</span><small>Only systems decoded from the configured MAVLink source, or listed in a deployed mission, appear here.</small></div>
      : <>
        <ul className="mc-aircraft-grid">{rows.map(row => {
          const vehicle = row.vehicle
          const extra = bySummary.get(row.id)
          const role = extra?.role ?? row.plan?.role ?? 'none'
          const tone = batteryTone(vehicle?.battery?.remaining_percent)
          const link = !vehicle ? 'no telemetry' : row.stale ? (vehicle.status === 'connected' ? 'stale' : vehicle.status) : 'linked'
          const state = extra?.execution_state ?? (vehicle?.armed ? 'armed' : vehicle ? 'on ground' : '—')
          const threat = threatTiers[row.id]
          const route = extra && typeof extra.route_total === 'number' && extra.route_total > 0 ? `wp ${extra.route_reached ?? 0}/${extra.route_total}` : null
          return <li key={row.id} className={`mc-acard ${selected?.id === row.id ? 'selected' : ''} ${threat && threat !== 'Low' ? 'threat' : ''}`}>
            <button type="button" className="mc-acard-main" aria-pressed={selected?.id === row.id} aria-label={`Select aircraft ${row.id}`} onClick={() => onSelect(row.id)}>
              <span className="mc-acard-name"><i className="mc-role-dot" style={{ background: ROLE_COLORS[(role as 'primary') ?? 'none'] }} aria-hidden="true"/><b>{row.id}</b><span className="mc-acard-role">{role}</span>{threat && threat !== 'Low' && <small className="mc-threat-tag">THREAT {threat.toUpperCase()}</small>}</span>
              <span className="mc-acard-facts"><span className={`mc-link ${vehicle ? (row.stale ? 'stale' : 'ok') : 'none'}`}>{link.toUpperCase()}</span><span>{state}</span></span>
              <span className="mc-acard-facts"><span className={`tone-${tone}`}>{typeof vehicle?.battery?.remaining_percent === 'number' ? `${Math.round(vehicle.battery.remaining_percent)} %` : NO_DATA}</span>
                <span>{typeof vehicle?.position?.relative_altitude_m === 'number' ? `${vehicle.position.relative_altitude_m.toFixed(0)} m` : NO_DATA}</span>{route && <span>{route}</span>}</span>
            </button>
            {extra && !extra.verified && <small className="mc-acard-reason" title={`Not verified: ${extra.not_verified_reason}`}>Not verified: {extra.not_verified_reason}</small>}
          </li>
        })}</ul>
        <div className="mc-aircraft-detail"><DetailDrawer row={selected}/></div>
      </>}
  </section>
}

// ---------------------------------------------------------------------------------------------------- operator actions (any time, confirmed, never silent)
type Result = { kind: 'ok' | 'error'; text: string } | null

function ResultLine({ result }: { result: Result }) {
  if (!result) return null
  return <p className={`mc-action-result ${result.kind}`} role={result.kind === 'error' ? 'alert' : 'status'}>{result.text}</p>
}

export function ResumeDialog({ aircraftId, deploymentId, onClose, onDone }: { aircraftId: string; deploymentId: string; onClose: () => void; onDone: () => void }) {
  const [preview, setPreview] = useState<ResumePreview | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<Result>(null)
  useEffect(() => { let stopped = false; void api.resumePreview(aircraftId, deploymentId).then(value => { if (!stopped) setPreview(value) }).catch(cause => { if (!stopped) setError(message(cause)) }); return () => { stopped = true } }, [aircraftId, deploymentId])
  const confirm = async () => {
    setBusy(true); setResult(null)
    try { const done = await api.resumeOnTrack(aircraftId, deploymentId); setResult({ kind: 'ok', text: done.message }); toast('success', done.message); onDone() } catch (cause) { setResult({ kind: 'error', text: message(cause) }) } finally { setBusy(false) }
  }
  return <ConfirmDialog label={`Resume ${aircraftId} on track`} title={`Resume ${aircraftId} on track`} onCancel={onClose}>
    {error && <p className="mc-action-result error" role="alert">{error}</p>}
    {!preview && !error && <p>Working out where it would rejoin its route…</p>}
    {preview && <>
      <p>It would rejoin <b>waypoint {preview.rejoin.waypoint_number} of {preview.rejoin.of}</b>{preview.rejoin.distance_m !== null && <> ({Math.round(preview.rejoin.distance_m)} m from its present position)</>}: {preview.rejoin.why}. {preview.rejoin.remaining_waypoints} waypoints remain.</p>
      {preview.allowed ? <p>{preview.how}</p> : <p className="mc-action-result error" role="alert">{preview.reason}</p>}
    </>}
    <ResultLine result={result}/>
    <div className="mc-exec-confirm-actions"><button type="button" className="button-primary" disabled={!preview?.allowed || busy || result?.kind === 'ok'} onClick={() => void confirm()}>{busy ? 'SENDING…' : 'CONFIRM RESUME ON TRACK'}</button>
      <button type="button" className="button-quiet" onClick={onClose}>{result?.kind === 'ok' ? 'CLOSE' : 'CANCEL'}</button></div>
  </ConfirmDialog>
}

export function ReassignDialog({ aircraftId, deploymentId, preselect, onClose, onDone }: { aircraftId: string; deploymentId: string; preselect?: string; onClose: () => void; onDone: () => void }) {
  const [options, setOptions] = useState<ReassignOptions | null>(null)
  const [error, setError] = useState('')
  const [taker, setTaker] = useState<string>(preselect ?? '')
  const [original, setOriginal] = useState<OriginalChoice>('hold')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<Result>(null)
  const [job, setJob] = useState<HandoverJob | null>(null)
  useEffect(() => { let stopped = false; void api.reassignOptions(aircraftId, deploymentId).then(value => { if (!stopped) setOptions(value) }).catch(cause => { if (!stopped) setError(message(cause)) }); return () => { stopped = true } }, [aircraftId, deploymentId])
  // Follow the job until it is finished; a read error is shown, never treated as success.
  const jobId = job?.id ?? null
  const finished = job?.state === 'completed' || job?.state === 'failed'
  const announced = useRef('')
  useEffect(() => {
    if (!jobId || finished) return
    let stopped = false
    const timer = window.setInterval(() => {
      void api.handoverJob(jobId).then(value => { if (!stopped) { setJob(value.job); setResult(null) } }).catch(cause => { if (!stopped) setResult({ kind: 'error', text: `Could not read the hand-over progress: ${message(cause)}` }) })
    }, HANDOVER_POLL_MS)
    return () => { stopped = true; window.clearInterval(timer) }
  }, [jobId, finished])
  useEffect(() => {
    if (!job || announced.current === `${job.id}:${job.state}`) return
    announced.current = `${job.id}:${job.state}`
    if (job.state === 'handed_over') { toast('success', job.outcome); onDone() }
    else if (job.state === 'completed') { toast('success', `Hand-over of ${job.aircraft_id} complete.`); onDone() }
    else if (job.state === 'failed') { toast('error', job.error?.message ?? job.outcome); onDone() }
  }, [job, onDone])
  const chosen = options?.candidates.find(item => item.aircraft_id === taker)
  const choice = options?.original_choices.find(item => item.value === original)
  const confirm = async () => {
    setBusy(true); setResult(null)
    try { const started = await api.startHandover(aircraftId, deploymentId, taker, original); setJob(started.job) } catch (cause) { setResult({ kind: 'error', text: message(cause) }) } finally { setBusy(false) }
  }
  return <ConfirmDialog label={`Reassign ${aircraftId}'s task`} title={`Reassign ${aircraftId}'s task to another aircraft`} onCancel={onClose}>
    {error && <p className="mc-action-result error" role="alert">{error}</p>}
    {!options && !error && <p>Reading the other aircraft…</p>}
    {options && !job && <>
      <p>The chosen aircraft continues this route from <b>waypoint {options.rejoin.waypoint_number} of {options.rejoin.of}</b> ({options.rejoin.why}). Standby aircraft are listed first.</p>
      <fieldset className="mc-reassign-list"><legend>Which aircraft takes over?</legend>
        {options.candidates.length === 0 && <p>No other aircraft is part of this simulation.</p>}
        {options.candidates.map(item => <label key={item.aircraft_id} className={`mc-candidate ${item.ready ? '' : 'not-ready'}`}>
          <input type="radio" name="taker" value={item.aircraft_id} disabled={!item.ready} checked={taker === item.aircraft_id} onChange={() => setTaker(item.aircraft_id)}/>
          <span><b>{item.aircraft_id}</b> · {item.role ?? 'no role'} · {item.state}{item.has_active_run ? ` (run ${item.run_state})` : ''} · battery {item.battery_percent === null ? NO_DATA : `${Math.round(item.battery_percent)} %`} · link {item.link} · {item.distance_from_task_m === null ? 'distance unknown' : `${Math.round(item.distance_from_task_m)} m from the task`}</span>
          {!item.ready && <small>Not ready: {item.not_ready_reasons.join('; ')}.</small>}
        </label>)}
      </fieldset>
      <label className="mc-field">What should {aircraftId} do?<select value={original} onChange={event => setOriginal(event.target.value as OriginalChoice)}>
        {options.original_choices.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}</select></label>
      {taker && chosen && <div className="mc-reassign-summary" role="note"><b>What will happen</b>
        <ul><li>{taker}: {chosen.state === 'airborne' ? 'is already flying; it ends its current run and' : 'takes off and'} flies the remaining {options.rejoin.remaining_waypoints} waypoints, then lands. It becomes {options.role ?? 'the primary'}. Its new route is drawn on the map as a runtime route; the approved plan is not changed.</li>
          <li>{aircraftId}: {choice?.meaning}{original === 'decoy' ? '' : ' Its role becomes standby.'}{original === 'return_to_launch' || original === 'land' ? ` If PX4 does not confirm this, ${aircraftId} (and only ${aircraftId}) is told to land where it is.` : ''}</li></ul>
        <small>Every step is shown here and recorded in the audit log with your name and the time.</small></div>}
    </>}
    {job && <HandoverSteps job={job}/>}
    <ResultLine result={result}/>
    <div className="mc-exec-confirm-actions">{!job && <button type="button" className="button-primary" disabled={!taker || !chosen?.ready || busy} onClick={() => void confirm()}>{busy ? 'CHECKING…' : 'CONFIRM REASSIGN'}</button>}
      <button type="button" className="button-quiet" onClick={onClose}>{job ? 'CLOSE' : 'CANCEL'}</button></div>
  </ConfirmDialog>
}

export function SwitchDialog({ aircraftId, candidates, onClose, onDone }: { aircraftId: string; candidates: string[]; onClose: () => void; onDone: () => void }) {
  const [other, setOther] = useState(candidates[0] ?? '')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<Result>(null)
  const confirm = async () => {
    setBusy(true); setResult(null)
    try { const done = await api.switchPrimary(aircraftId, other); setResult({ kind: 'ok', text: done.message }); toast('success', done.message); onDone() } catch (cause) { setResult({ kind: 'error', text: message(cause) }) } finally { setBusy(false) }
  }
  return <ConfirmDialog label="Switch primary" title={`Make another aircraft the primary`} onCancel={onClose}>
    {candidates.length === 0 ? <p className="mc-action-result error" role="alert">No flying decoy is available to swap roles with.</p>
      : <><p>{aircraftId} is the primary. Choose the flying decoy that becomes the primary; {aircraftId} becomes a decoy. No command is sent to either aircraft: only the roles the threat monitor uses change.</p>
        <label className="mc-field">New primary<select value={other} onChange={event => setOther(event.target.value)}>{candidates.map(item => <option key={item} value={item}>{item}</option>)}</select></label></>}
    <ResultLine result={result}/>
    <div className="mc-exec-confirm-actions"><button type="button" className="button-primary" disabled={!other || busy || result?.kind === 'ok'} onClick={() => void confirm()}>{busy ? 'SWITCHING…' : 'CONFIRM SWITCH'}</button>
      <button type="button" className="button-quiet" onClick={onClose}>{result?.kind === 'ok' ? 'CLOSE' : 'CANCEL'}</button></div>
  </ConfirmDialog>
}

export function RespondDialog({ aircraftId, action, onClose, onDone }: { aircraftId: string; action: 'hold' | 'return_to_launch'; onClose: () => void; onDone: () => void }) {
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<Result>(null)
  const label = action === 'hold' ? 'Hold (pause the mission)' : 'Return to launch'
  const confirm = async () => {
    setBusy(true); setResult(null)
    try { const done = await api.respond(aircraftId, action); setResult({ kind: 'ok', text: done.message }); toast('success', done.message); onDone() } catch (cause) { setResult({ kind: 'error', text: message(cause) }) } finally { setBusy(false) }
  }
  return <ConfirmDialog label={label} title={`${label}: ${aircraftId}`} onCancel={onClose}>
    <p>{action === 'hold' ? 'The aircraft stops and holds its position (simulation only). You can resume it afterwards.' : 'The mission is aborted and the aircraft flies back to launch (simulation only). This ends the run.'}</p>
    <ResultLine result={result}/>
    <div className="mc-exec-confirm-actions"><button type="button" className={action === 'return_to_launch' ? 'button-primary mc-danger' : 'button-primary'} disabled={busy || result?.kind === 'ok'} onClick={() => void confirm()}>{busy ? 'SENDING…' : `CONFIRM ${label.toUpperCase()}`}</button>
      <button type="button" className="button-quiet" onClick={onClose}>{result?.kind === 'ok' ? 'CLOSE' : 'CANCEL'}</button></div>
  </ConfirmDialog>
}

/** Controls that are unavailable for the same reason share one line: [["Pause", "Resume"], "The run is already link_lost."] becomes ["Pause · Resume", "The run is already link_lost."]. */
export function mergeReasons(reasons: [string, string][]): [string, string][] {
  const merged = new Map<string, string[]>()
  for (const [name, reason] of reasons) merged.set(reason, [...(merged.get(reason) ?? []), name])
  return Array.from(merged, ([reason, names]) => [names.join(' · '), reason])
}

export type ControlDialog = { kind: 'resume' | 'reassign' | 'switch' | 'respond' | 'reallocate'; aircraftId: string; taker?: string; action?: 'hold' | 'return_to_launch' } | null

/**
 * Keep control: every action for the SELECTED aircraft in one separate panel. Flight (Pause, Resume), guidance (Resume on track, Reassign, Switch primary, Keep monitoring)
 * and, set apart in red, the ones that end the flight or reset the simulation (Return, Land here, Restart at mission start): each of those asks first.
 * Available at any time, with or without a threat. A control that cannot be used stays visible, disabled, with the reason beside it.
 */
export function OperatorActions({ deploymentId, selected, summary, run, dialog, onDialog, onChanged, onRestart, restartBlocked = '', onProposalRoutes }: {
  deploymentId: string | null; selected: AircraftRow | null; summary: AircraftSummary | null
  /** The newest run of the selected aircraft: null when it has none (a standby on the ground), undefined while the runs are still being read. */
  run: ExecutionView | null | undefined
  dialog: ControlDialog; onDialog: (value: ControlDialog) => void; onChanged: () => void
  /** Opens the page's restart dialog (the restart is confirmed there). */
  onRestart?: () => void
  /** Why Restart at mission start cannot be used (no mission, legacy mission); empty when it can. */
  restartBlocked?: string
  /** The routes of an open reallocation PROPOSAL, for the map's preview layer (empty once approved or closed). */
  onProposalRoutes?: (routes: RuntimeRoute[]) => void
}) {
  const [busy, setBusy] = useState('')
  const [result, setResult] = useState<Result>(null)
  const [confirm, setConfirm] = useState<'return' | 'land' | null>(null)
  if (!deploymentId || !selected) return <section className="panel mc-panel mc-operator" aria-label="More actions" data-mc-panel="keep-control"><span className="eyebrow">MORE ACTIONS</span><p className="mc-note">Select an aircraft to see its actions.</p></section>
  const id = selected.id
  const row = summary?.aircraft.find(item => item.aircraft_id === id)
  const flyingDecoys = (summary?.aircraft ?? []).filter(item => item.role === 'decoy' && item.armed && item.aircraft_id !== id).map(item => item.aircraft_id)
  const controls = run?.controls
  const land = landState(selected, run ?? null)
  const noRun = run === undefined ? 'Reading the runs of this mission…' : `No mission run is active on ${id}.`
  const send = async (name: string, call: () => Promise<unknown>, text: string) => {
    setBusy(name); setResult(null)
    try { await call(); setResult({ kind: 'ok', text }); toast('success', text); onChanged() } catch (cause) { setResult({ kind: 'error', text: message(cause) }) } finally { setBusy(''); setConfirm(null) }
  }
  const keep = async () => { setBusy('keep'); setResult(null); try { const done = await api.continueMonitoring(id, deploymentId); setResult({ kind: 'ok', text: done.message }); toast('success', done.message) } catch (cause) { setResult({ kind: 'error', text: message(cause) }) } finally { setBusy('') } }
  const reasons: [string, string][] = ([
    ['Pause', controls ? controls.pause.allowed ? '' : controls.pause.reason ?? '' : noRun],
    ['Resume', controls ? controls.resume.allowed ? '' : controls.resume.reason ?? '' : noRun],
    ['Return', controls ? controls.abort.allowed ? '' : controls.abort.reason ?? '' : noRun],
    ['Land here', land.allowed ? '' : land.reason],
    ['Restart', restartBlocked],
  ] as [string, string][]).filter(([, reason]) => reason)
  return <section className="panel mc-panel mc-operator" aria-label="More actions" data-mc-panel="keep-control">
    <div className="panel-heading"><div><span className="eyebrow">MORE ACTIONS · {id}</span><h3>Keep control</h3></div>
      {run && <span className={`mc-exec-state ${run.state}`} aria-label={`Run state of ${id}`}>{run.state.replace(/_/g, ' ')}</span>}</div>
    <p className="mc-note">These act on {id}. Each one shows what it will do and asks you to confirm.</p>
    <div className="mc-control-group" role="group" aria-label={`Controls of ${id}`}>
      <button type="button" className="button-secondary" aria-label={`Pause ${id}`} disabled={!controls?.pause.allowed || Boolean(busy)} onClick={() => run && void send('pause', () => api.pauseExecution(run.id), `${id} is holding its position (Hold).`)}><Pause size={13}/> PAUSE</button>
      <button type="button" className="button-secondary" aria-label={`Resume ${id}`} disabled={!controls?.resume.allowed || Boolean(busy)} onClick={() => run && void send('resume', () => api.resumeExecution(run.id), `${id} is flying its mission again.`)}><Play size={13}/> RESUME</button>
      <button type="button" className="button-secondary" onClick={() => onDialog({ kind: 'resume', aircraftId: id })}>RESUME ON TRACK…</button>
      <button type="button" className="button-secondary" onClick={() => onDialog({ kind: 'reassign', aircraftId: id })}>REASSIGN…</button>
      <button type="button" className="button-secondary" disabled={row?.role !== 'primary'} title={row?.role !== 'primary' ? `${id} is not the primary` : undefined} onClick={() => onDialog({ kind: 'switch', aircraftId: id })}>SWITCH PRIMARY…</button>
      <button type="button" className="button-secondary" disabled={Boolean(busy)} onClick={() => void keep()}>KEEP MONITORING</button>
    </div>
    <div className="mc-control-group mc-danger-zone" role="group" aria-label={`Ends the flight or resets the simulation: ${id}`}>
      <p className="mc-danger-note">These end the flight or reset the simulation. Each one asks you to confirm.</p>
      <button type="button" className="button-secondary mc-exec-abort" aria-label={`Return ${id} to launch`} disabled={!controls?.abort.allowed || Boolean(busy)} onClick={() => { setResult(null); setConfirm('return') }}><Home size={13}/> RETURN…</button>
      <button type="button" className="button-secondary mc-exec-land" aria-label={`Land here ${id}`} disabled={!land.allowed || Boolean(busy)} title={land.allowed ? 'Lands at the current position and disarms' : land.reason} onClick={() => { setResult(null); setConfirm('land') }}><PlaneLanding size={13}/> {land.landing ? 'LANDING…' : 'LAND HERE…'}</button>
      <button type="button" className="button-secondary mc-exec-restart" aria-label="Restart at mission start" disabled={Boolean(restartBlocked) || !onRestart || Boolean(busy)} title="Resets the simulation to the mission start (restarts PX4 and Gazebo); a flight in progress ends" onClick={() => { setResult(null); onRestart?.() }}><RotateCcw size={13}/> RESTART AT MISSION START…</button>
    </div>
    <ResultLine result={result}/>
    {reasons.length > 0 && <ul className="mc-why" aria-label={`Why some controls of ${id} are unavailable`}>{mergeReasons(reasons).map(([names, reason]) => <li key={names}><b>{names}</b>{reason}</li>)}</ul>}
    {row && !row.verified && <p className="mc-note"><AlertTriangle size={12}/> {id} is not verified: {row.not_verified_reason}</p>}
    {confirm === 'return' && <ConfirmDialog label={`Return ${id} to launch`} title={`Return ${id} to launch?`} onCancel={() => { if (!busy) setConfirm(null) }}>
      <p>The mission is aborted and the aircraft flies back to launch (simulation only). This ends the run.</p>
      <ResultLine result={result}/>
      <div className="mc-exec-confirm-actions"><button type="button" className="button-primary mc-danger" disabled={Boolean(busy) || !run} onClick={() => run && void send('return', () => api.abortExecution(run.id), `${id} was told to return to launch.`)}>{busy === 'return' ? 'SENDING…' : 'CONFIRM RETURN TO LAUNCH'}</button>
        <button type="button" className="button-quiet" disabled={Boolean(busy)} onClick={() => setConfirm(null)}>CANCEL</button></div>
    </ConfirmDialog>}
    {confirm === 'land' && <ConfirmDialog label={`Confirm land ${id} here`} title={`Land ${id} here?`} onCancel={() => { if (!busy) setConfirm(null) }}>
      <p>{land.phase === 'ground' ? 'This aircraft is armed on the ground: this sends a normal disarm (not forced) and the motors stop.' : 'This lands the aircraft where it is now and disarms it. It does not return to launch and it is not a motor kill.'} PX4 does the landing; the descent takes about a minute from 50 m. Simulation only.</p>
      <ResultLine result={result}/>
      <div className="mc-exec-confirm-actions"><button type="button" className="button-primary mc-danger" disabled={!land.allowed || Boolean(busy)} onClick={() => void send('land', async () => { await api.landHere(id) }, land.phase === 'ground' ? `${id} was armed on the ground: normal disarm sent.` : `${id} is landing at its current position.`)}>{busy === 'land' ? 'SENDING…' : 'CONFIRM LAND HERE'}</button>
        <button type="button" className="button-quiet" disabled={Boolean(busy)} onClick={() => setConfirm(null)}>CANCEL</button></div>
      {!land.allowed && <small role="status">{land.reason}</small>}
    </ConfirmDialog>}
    {dialog?.kind === 'resume' && <ResumeDialog aircraftId={dialog.aircraftId} deploymentId={deploymentId} onClose={() => onDialog(null)} onDone={onChanged}/>}
    {dialog?.kind === 'reassign' && <ReassignDialog aircraftId={dialog.aircraftId} deploymentId={deploymentId} preselect={dialog.taker} onClose={() => onDialog(null)} onDone={onChanged}/>}
    {dialog?.kind === 'reallocate' && <ReallocationDialog aircraftId={dialog.aircraftId} deploymentId={deploymentId} onClose={() => onDialog(null)} onDone={onChanged} onProposalRoutes={onProposalRoutes}/>}
    {dialog?.kind === 'switch' && <SwitchDialog aircraftId={dialog.aircraftId} candidates={flyingDecoys} onClose={() => onDialog(null)} onDone={onChanged}/>}
    {dialog?.kind === 'respond' && dialog.action && <RespondDialog aircraftId={dialog.aircraftId} action={dialog.action} onClose={() => onDialog(null)} onDone={onChanged}/>}
  </section>
}

// ---------------------------------------------------------------------------------------------------- diagnostics tabs
export type DiagnosticTab = 'log' | 'pose' | 'status' | 'batteries'
const TAB_TEXT: Record<DiagnosticTab, string> = { log: 'Flight log', pose: 'Pose verification', status: 'System status', batteries: 'Batteries' }

export function DiagnosticsTabs({ panels }: { panels: Record<DiagnosticTab, ReactNode> }) {
  const [tab, setTab] = useState<DiagnosticTab>('log')
  return <section className="mc-diagnostics" aria-label="Diagnostics" data-mc-panel="diagnostics">
    <div role="tablist" aria-label="Diagnostics" className="mc-tabs">{(Object.keys(TAB_TEXT) as DiagnosticTab[]).map(key =>
      <button key={key} type="button" role="tab" id={`mc-tab-${key}`} aria-selected={tab === key} aria-controls={`mc-tabpanel-${key}`} className={tab === key ? 'active' : ''} onClick={() => setTab(key)}>{TAB_TEXT[key]}</button>)}</div>
    <div role="tabpanel" id={`mc-tabpanel-${tab}`} aria-labelledby={`mc-tab-${tab}`} className="mc-tabpanel">{panels[tab]}</div>
  </section>
}

