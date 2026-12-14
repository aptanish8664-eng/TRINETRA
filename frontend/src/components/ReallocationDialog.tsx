import { useEffect, useMemo, useRef, useState } from 'react'
import { api, ApiError, type HandoverJob, type ReallocationOriginal, type ReallocationProposal, type RuntimeRoute } from '../services/api'
import { ConfirmDialog } from './ConfirmDialog'
import { HANDOVER_POLL_MS, HandoverSteps } from './HandoverSteps'
import { toast } from './Toasts'
import './reallocation.css'

const message = (cause: unknown) => (cause instanceof Error ? cause.message : String(cause))
const COLORS = ['#c084fc', '#38bdf8', '#34d399']
const km = (metres: number) => (metres >= 1000 ? `${(metres / 1000).toFixed(2)} km` : `${Math.round(metres)} m`)
const mins = (seconds: number) => (seconds >= 90 ? `${Math.round(seconds / 60)} min` : `${Math.round(seconds)} s`)

/** The proposal's routes for the map layer: a PROPOSAL, never drawn like a flying or approved route. */
export function proposalRoutes(proposal: ReallocationProposal): RuntimeRoute[] {
  return proposal.assignments.map(item => ({ aircraft_id: item.taker, run_id: `proposal-${item.taker}`, covering: proposal.aircraft_id, kind: 'reallocation', waypoints: item.route }))
}

/** A small schematic of the proposal (north up): each taker's merged route, the reassigned waypoints marked. Not a geographic map. */
export function ProposalPreview({ proposal }: { proposal: ReallocationProposal }) {
  const frame = useMemo(() => {
    const points = proposal.assignments.flatMap(item => item.route)
    if (!points.length) return null
    const lat0 = points.reduce((sum, p) => sum + p.latitude, 0) / points.length
    const k = Math.cos((lat0 * Math.PI) / 180)
    const xs = points.map(p => p.longitude * k), ys = points.map(p => p.latitude)
    const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys)
    const W = 600, H = 340, pad = 30
    const scale = Math.min((W - 2 * pad) / Math.max(maxX - minX, 1e-6), (H - 2 * pad) / Math.max(maxY - minY, 1e-6))
    const ox = (W - (maxX - minX) * scale) / 2, oy = (H - (maxY - minY) * scale) / 2
    const project = (lat: number, lon: number) => [ox + (lon * k - minX) * scale, H - (oy + (lat - minY) * scale)] as const
    const pxPerMetre = scale / 111_320
    const bar = [50, 100, 250, 500, 1000, 2000, 5000].find(m => m * pxPerMetre >= 60) ?? 5000
    return { W, H, project, pxPerMetre, bar }
  }, [proposal])
  if (!frame) return null
  return <figure className="realloc-preview">
    <svg viewBox={`0 0 ${frame.W} ${frame.H}`} role="img" aria-label="Preview of the proposed routes">
      {proposal.assignments.map((item, index) => <g key={item.taker} data-taker={item.taker}>
        <polyline className="realloc-route" stroke={COLORS[index % COLORS.length]} points={item.route.map(w => frame.project(w.latitude, w.longitude).map(v => v.toFixed(1)).join(',')).join(' ')}/>
        {item.route.filter(w => w.inserted).map(w => { const [x, y] = frame.project(w.latitude, w.longitude); return <g key={w.from_waypoint} transform={`translate(${x},${y})`}><circle r="6" fill={COLORS[index % COLORS.length]}/><text x="8" y="4">{w.from_waypoint}</text></g> })}
        {item.route[0] && (() => { const [x, y] = frame.project(item.route[0].latitude, item.route[0].longitude); return <text className="realloc-start" x={x + 8} y={y - 8}>{item.taker}</text> })()}
      </g>)}
      <g transform={`translate(${frame.W - 20 - frame.bar * frame.pxPerMetre},${frame.H - 14})`}><line className="realloc-scale" x1="0" x2={frame.bar * frame.pxPerMetre} y1="0" y2="0"/><text x="0" y="-5">{km(frame.bar)}</text></g>
    </svg>
    <figcaption>Schematic (north up) of the PROPOSED routes. Numbered dots are the reassigned waypoints of {proposal.aircraft_id}. Nothing has been sent.</figcaption>
  </figure>
}

export function ReallocationDialog({ aircraftId, deploymentId, onClose, onDone, onProposalRoutes }: {
  aircraftId: string; deploymentId: string; onClose: () => void; onDone: () => void; onProposalRoutes?: (routes: RuntimeRoute[]) => void
}) {
  const [proposal, setProposal] = useState<ReallocationProposal | null>(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [original, setOriginal] = useState<ReallocationOriginal>('hold')
  const [busy, setBusy] = useState(false)
  const [job, setJob] = useState<HandoverJob | null>(null)
  const [round, setRound] = useState(0)
  useEffect(() => {
    let stopped = false
    setError('')
    void api.reallocationProposal(aircraftId, deploymentId).then(value => { if (!stopped) setProposal(value.proposal) })
      .catch(cause => { if (!stopped) setError(message(cause)) })
    return () => { stopped = true }
  }, [aircraftId, deploymentId, round])
  const shown = useRef(onProposalRoutes)
  shown.current = onProposalRoutes
  useEffect(() => {
    shown.current?.(proposal && !job ? proposalRoutes(proposal) : [])
    return () => shown.current?.([])
  }, [proposal, job])

  const jobId = job?.id ?? null
  const finished = job?.state === 'completed' || job?.state === 'failed'
  const announced = useRef('')
  useEffect(() => {
    if (!jobId || finished) return
    let stopped = false
    const timer = window.setInterval(() => {
      void api.handoverJob(jobId).then(value => { if (!stopped) { setJob(value.job); setError('') } }).catch(cause => { if (!stopped) setError(`Could not read the reallocation progress: ${message(cause)}`) })
    }, HANDOVER_POLL_MS)
    return () => { stopped = true; window.clearInterval(timer) }
  }, [jobId, finished])
  useEffect(() => {
    if (!job || announced.current === `${job.id}:${job.state}`) return
    announced.current = `${job.id}:${job.state}`
    if (job.state === 'handed_over') { toast('success', job.outcome); onDone() }
    else if (job.state === 'completed') { toast('success', `Reallocation for ${job.aircraft_id} complete.`); onDone() }
    else if (job.state === 'failed') { toast('error', job.error?.message ?? job.outcome); onDone() }
  }, [job, onDone])

  const approve = async () => {
    if (!proposal) return
    setBusy(true); setError(''); setNotice('')
    try {
      const started = await api.approveReallocation(aircraftId, deploymentId, proposal.fingerprint, original)
      setJob(started.job)
    } catch (cause) {
      const fresh = cause instanceof ApiError && cause.detail?.code === 'proposal_changed' ? cause.detail.proposal as ReallocationProposal | undefined : undefined
      if (fresh) { setProposal(fresh); setNotice('The situation changed, so nothing was done. Review the new proposal below and approve it if it is what you want.') } else setError(message(cause))
    } finally { setBusy(false) }
  }

  return <ConfirmDialog label={`Reallocate ${aircraftId}'s remaining waypoints`} title={`Reallocate ${aircraftId}'s remaining waypoints`} onCancel={onClose}>
    {error && <p className="mc-action-result error" role="alert">{error} {!proposal && <button type="button" className="button-quiet" onClick={() => setRound(value => value + 1)}>RETRY</button>}</p>}
    {!proposal && !error && <p>Working out a proposal…</p>}
    {notice && <p className="mc-action-result error" role="status">{notice}</p>}
    {proposal && !job && <div className="realloc">
      <p><b>A PROPOSAL.</b> Nothing is sent to any aircraft until you approve it; the approved plan is never changed.</p>
      <ProposalPreview proposal={proposal}/>
      <table className="realloc-table"><thead><tr><th>Aircraft</th><th>Takes waypoints</th><th>Extra distance</th><th>Extra cruise time</th><th>Altitude</th><th>Battery</th></tr></thead>
        <tbody>{proposal.assignments.map(item => <tr key={item.taker}><td>{item.taker}<small>{item.role ?? 'no role'}{item.new_role !== item.role ? ` → ${item.new_role}` : ''} · {item.state}</small></td>
          <td>{item.waypoints_taken.join(', ')}<small>{item.runs.map(run => `${run.from_waypoint}${run.to_waypoint !== run.from_waypoint ? `–${run.to_waypoint}` : ''} after ${run.inserted_after}`).join('; ')}</small></td>
          <td>{km(item.extra_distance_m)}</td><td>{mins(item.extra_time_s)}</td><td>{Math.round(item.altitude_m)} m</td><td>{item.battery_percent === null ? 'no data' : `${Math.round(item.battery_percent)} %`}</td></tr>)}</tbody></table>
      <p>{proposal.totals.waypoints_assigned} of {proposal.totals.waypoints_total} remaining waypoints covered · {km(proposal.totals.extra_distance_m)} of extra flying{proposal.totals.finish_estimate_s ? ` · longest new route about ${mins(proposal.totals.finish_estimate_s)} at cruise speed (climb, braking at turns and landing not included)` : ''}.</p>
      {proposal.not_covered.length > 0 && <ul className="realloc-warnings" aria-label="Not covered">{proposal.not_covered.map(item => <li key={String(item.waypoint_number)}>Waypoint {item.waypoint_number} is NOT covered: {item.why}</li>)}</ul>}
      {proposal.warnings.length > 0 && <ul className="realloc-warnings" aria-label="Spacing warnings">{proposal.warnings.map(text => <li key={text}>{text}</li>)}</ul>}
      {proposal.excluded.length > 0 && <p className="mc-note">Not considered: {proposal.excluded.map(item => `${item.aircraft_id} (${item.why.join('; ')})`).join(', ')}.</p>}
      <details><summary>How this proposal was built</summary><ol>{proposal.rules.map(rule => <li key={rule}>{rule}</li>)}</ol></details>
      <label className="mc-field">What should {aircraftId} do?<select value={original} onChange={event => setOriginal(event.target.value as ReallocationOriginal)}>
        {proposal.original_choices.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}</select></label>
    </div>}
    {job && <HandoverSteps job={job}/>}
    <div className="mc-exec-confirm-actions">
      {!job && <button type="button" className="button-primary" disabled={!proposal?.assignments.length || busy} onClick={() => void approve()}>{busy ? 'CHECKING…' : 'APPROVE AND REALLOCATE'}</button>}
      <button type="button" className="button-quiet" onClick={onClose}>{job ? 'CLOSE' : 'CANCEL'}</button></div>
  </ConfirmDialog>
}
