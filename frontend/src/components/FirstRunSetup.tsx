import { useState, type FormEvent } from 'react'
import { ArrowRight, Eye, EyeOff, KeyRound, LockKeyhole, ShieldCheck, UserRound } from 'lucide-react'
import { BrandMark } from './BrandMark'
import { EyeStages } from './EyeStages'
import type { UserSession } from '../services/auth'
import { api, ApiError } from '../services/api'

export const GENERAL_USERNAME = 'TRINETRA-GENERAL'

/** Shown instead of the sign-in form while the database has no account at all. The username is fixed. */
export function FirstRunSetup({ pane, onCreated, onClosed }: {
  pane: boolean
  onCreated: (session: UserSession) => void
  /** Someone else finished setup first: go to the normal sign-in form. */
  onClosed: () => void
}) {
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [visible, setVisible] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [closed, setClosed] = useState(false)
  // The account exists but the sample data did not load: say so before going on.
  const [created, setCreated] = useState<{ session: UserSession; warning: string } | null>(null)

  const longEnough = password.length >= 12 && password.length <= 128
  const matching = confirm !== '' && password === confirm
  const stage = !longEnough ? 0 : !matching ? 1 : 2

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!longEnough) {
      setMessage('Use a password of 12 to 128 characters.')
      return
    }
    if (password !== confirm) {
      setMessage('The two passwords are different.')
      return
    }
    setBusy(true)
    setMessage('')
    try {
      const session = await api.firstRunSetup({ password, confirm_password: confirm })
      setPassword('')
      setConfirm('')
      if (session.seed?.status === 'failed') setCreated({ session, warning: session.seed.message ?? 'The sample data could not be loaded.' })
      else onCreated(session)
    } catch (cause) {
      setClosed(cause instanceof ApiError && cause.status === 409)
      setMessage(cause instanceof Error ? cause.message : 'Setup failed. Try again.')
    } finally {
      setBusy(false)
    }
  }

  const passwordField = (label: string, value: string, change: (next: string) => void) =>
    <label className="access-field"><span>{label}</span><span className="access-input"><LockKeyhole size={15}/><input type={visible ? 'text' : 'password'} autoComplete="new-password" value={value} onChange={event => { change(event.target.value); if (!closed) setMessage('') }} aria-label={label}/><button className="visibility-toggle" type="button" onClick={() => setVisible(shown => !shown)} aria-label={`${visible ? 'Hide' : 'Show'} ${label.toLowerCase()}`}>{visible ? <EyeOff size={15}/> : <Eye size={15}/>}</button></span></label>

  return <div className={`access-form-wrap ${pane ? 'login-pane-body' : ''}`}>
    {pane && <div className="login-pane-brand"><BrandMark surface="dark" height={50}/></div>}
    <span className="first-run-badge"><ShieldCheck size={13}/> ONE-TIME SETUP · THIS COMPUTER ONLY</span>
    <h1 className="login-headline">First-time <em>setup.</em></h1>
    <p className="first-run-note">Choose the password for the General account. This can only be done once, and only on this computer.</p>
    {created ? <>
      <div className="access-form-message is-error" role="status">{created.warning}</div>
      <button className="access-submit" type="button" onClick={() => onCreated(created.session)}>CONTINUE <ArrowRight size={15}/></button>
    </> : <>
    <EyeStages active={stage} failed={Boolean(message)} labels={['PASSWORD', 'CONFIRM', 'CREATE']} markDone/>
    <form className="access-form" onSubmit={submit} noValidate>
      <label className="access-field"><span>Username <i className="first-run-fixed">FIXED</i></span><span className="access-input is-fixed"><UserRound size={15}/><input value={GENERAL_USERNAME} readOnly autoComplete="username" aria-label="Username"/><LockKeyhole size={13}/></span></label>
      {passwordField('Password', password, setPassword)}
      {passwordField('Confirm password', confirm, setConfirm)}
      <ul className="first-run-rules" aria-label="Password requirements">
        <li className={longEnough ? 'met' : ''}>12 to 128 characters</li>
        <li className={matching ? 'met' : ''}>Both passwords match</li>
      </ul>
      <button className="access-submit" type="submit" disabled={busy || closed}>{busy ? 'CREATING…' : <><KeyRound size={15}/> Create General account <ArrowRight size={15}/></>}</button>
      <div className={`access-form-message ${message ? 'is-error' : ''}`} role="status" aria-live="polite">{message}</div>
      {closed && <button className="access-submit" type="button" onClick={onClosed}>GO TO SIGN IN <ArrowRight size={15}/></button>}
    </form>
    </>}
  </div>
}
