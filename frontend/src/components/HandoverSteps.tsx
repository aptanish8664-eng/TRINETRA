import type { HandoverJob, HandoverStep } from '../services/api'
import './handover.css'

/** How often a running hand-over or reallocation job is read. */
export const HANDOVER_POLL_MS = 1500

const STEP_ICON: Record<HandoverStep['status'], string> = { pending: '·', running: '…', ok: '✓', failed: '✕', skipped: '–', warning: '!' }
const JOB_STATE: Record<HandoverJob['state'], string> = {
  running: 'Handing over…', handed_over: 'Handed over. The original aircraft is being brought to safety; this keeps updating.',
  completed: 'Hand-over complete.', failed: 'The hand-over ended with a problem: see the failed step.',
}
const REALLOCATION_STATE: Record<HandoverJob['state'], string> = {
  running: 'Reallocating…', handed_over: 'Waypoints reallocated. The lost aircraft is being brought to safety; this keeps updating.',
  completed: 'Reallocation complete.', failed: 'The reallocation ended with a problem: see the failed step.',
}
const clock = (iso: string | null) => (iso ? new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : '')

/** The steps of one hand-over or reallocation job, exactly as the server reports them (nothing is inferred here). */
export function HandoverSteps({ job }: { job: HandoverJob }) {
  const text = job.kind === 'reallocation' ? REALLOCATION_STATE : JOB_STATE
  return <div aria-live="polite">
    <p className="mc-handover-state" role="status"><b>{text[job.state]}</b>{job.outcome && job.state !== 'running' ? ` ${job.outcome}` : ''}</p>
    <ol className="mc-handover-steps" aria-label={job.kind === 'reallocation' ? 'Reallocation steps' : 'Hand-over steps'}>
      {job.steps.map(step => <li key={step.key} className={`mc-handover-step ${step.status}`} data-step={step.key} data-status={step.status}>
        <span className="mc-handover-icon" aria-hidden="true">{STEP_ICON[step.status]}</span>
        <span><b>{step.label}</b> · {step.status}</span>
        <time>{clock(step.finished_at ?? step.started_at)}</time>
        {step.detail && <p>{step.detail}</p>}
      </li>)}
    </ol>
  </div>
}
