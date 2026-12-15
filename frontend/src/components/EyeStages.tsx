const SIGN_IN_STAGES = ['IDENTITY', 'VERIFICATION', 'AUTHORISATION']

/** The three "eyes" above the sign-in and first-time setup forms. `markDone` shows the stages already passed. */
export function EyeStages({ active = 0, failed = false, labels = SIGN_IN_STAGES, markDone = false }: { active?: number; failed?: boolean; labels?: string[]; markDone?: boolean }) {
  return <ol className="eye-stages" aria-label="Authentication progress">
    {labels.map((label, index) => {
      const done = markDone && index < active
      return <li className={`eye-stage ${failed && index === active ? 'failure' : index === active ? 'active' : done ? 'verified' : 'inactive'}`} key={label}>
        <span className="eye-stage-mark"><i>{['I', 'II', 'III'][index]}</i></span>
        <span><b>EYE {['I', 'II', 'III'][index]}</b><small>{label}</small></span>
        <span className="eye-stage-status">{failed && index === active ? 'CHECK DETAILS' : index === active ? 'IN PROGRESS' : done ? 'DONE' : 'AWAITING API'}</span>
      </li>
    })}
  </ol>
}
