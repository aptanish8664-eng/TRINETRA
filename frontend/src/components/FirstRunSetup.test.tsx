import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { AccessPortal } from './AccessPortal'
import { api, ApiError } from '../services/api'

vi.mock('../services/api', async importOriginal => ({
  ...(await importOriginal<typeof import('../services/api')>()),
  api: { setupStatus: vi.fn(), firstRunSetup: vi.fn(), login: vi.fn() },
}))
vi.mock('gsap', () => ({ default: { context: vi.fn(() => ({ revert: vi.fn() })) } }))
vi.mock('framer-motion', () => ({ motion: { section: 'section' } }))

const apiMock = vi.mocked(api)
const throwaway = () => `Aa1-${Math.random().toString(36).slice(2)}${Math.random().toString(36).slice(2)}`

describe('first-time setup panel', () => {
  const props = { onPageChange: vi.fn(), onExit: vi.fn(), onAuthenticated: vi.fn(), apiReady: true, streamConnected: false, hasActiveRun: false }
  beforeEach(() => {
    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: true })))
    apiMock.setupStatus.mockResolvedValue({ needs_setup: true })
  })
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.clearAllMocks() })

  const open = async () => {
    render(<AccessPortal page="login" userSession={null} {...props}/>)
    await screen.findByRole('button', { name: /Create General account/ })
  }
  const submit = (first: string, second: string) => {
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: first } })
    fireEvent.change(screen.getByLabelText('Confirm password'), { target: { value: second } })
    fireEvent.click(screen.getByRole('button', { name: /Create General account/ }))
  }

  it('is not shown once an account exists', async () => {
    apiMock.setupStatus.mockResolvedValue({ needs_setup: false })
    render(<AccessPortal page="login" userSession={null} {...props}/>)
    await waitFor(() => expect(apiMock.setupStatus).toHaveBeenCalled())
    expect(screen.queryByRole('button', { name: /Create General account/ })).toBeNull()
    expect(screen.getByRole('button', { name: /SIGN IN/ })).toBeTruthy()
  })

  it('replaces the sign-in form, with a fixed read-only username and no register link', async () => {
    await open()
    const username = screen.getByLabelText('Username') as HTMLInputElement
    expect(username.value).toBe('TRINETRA-GENERAL')
    expect(username.readOnly).toBe(true)
    expect(screen.queryByRole('button', { name: /SIGN IN/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /REGISTER/ })).toBeNull()
    expect(screen.getByText(/only be done once, and only on this computer/)).toBeTruthy()
  })

  it('refuses a short password and two different passwords before calling the server', async () => {
    await open()
    submit('short', 'short')
    expect(screen.getByText('Use a password of 12 to 128 characters.')).toBeTruthy()
    submit(throwaway(), throwaway())
    expect(screen.getByText('The two passwords are different.')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Confirm password'), { target: { value: throwaway() } })
    expect(screen.queryByText('The two passwords are different.')).toBeNull()      // an old error does not linger
    expect(apiMock.firstRunSetup).not.toHaveBeenCalled()
  })

  it('creates the account and signs in', async () => {
    const session = { csrf_token: 'x', seed: { status: 'loaded', message: null } } as never
    apiMock.firstRunSetup.mockResolvedValue(session)
    await open()
    const password = throwaway()
    submit(password, password)
    await waitFor(() => expect(props.onAuthenticated).toHaveBeenCalledWith(session))
    expect(apiMock.firstRunSetup).toHaveBeenCalledWith({ password, confirm_password: password })
  })

  it.each([
    [409, 'Setup has already been done. Sign in instead.'],
    [403, 'First-time setup is only allowed from the computer that runs the backend. Open the app on that computer.'],
  ])('shows the server answer %s', async (status, message) => {
    apiMock.firstRunSetup.mockRejectedValue(new ApiError(message, status))
    await open()
    const password = throwaway()
    submit(password, password)
    expect(await screen.findByText(message)).toBeTruthy()
    expect(Boolean(screen.queryByRole('button', { name: /GO TO SIGN IN/ }))).toBe(status === 409)
    if (status === 409) {
      fireEvent.click(screen.getByRole('button', { name: /GO TO SIGN IN/ }))
      expect(screen.getByRole('button', { name: /^SIGN IN/ })).toBeTruthy()
    }
  })

  it('says when the sample data did not load, then continues', async () => {
    apiMock.firstRunSetup.mockResolvedValue({ csrf_token: 'x', seed: { status: 'failed', message: 'The sample data could not be loaded.' } } as never)
    await open()
    const password = throwaway()
    submit(password, password)
    expect(await screen.findByText('The sample data could not be loaded.')).toBeTruthy()
    expect(props.onAuthenticated).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /CONTINUE/ }))
    await waitFor(() => expect(props.onAuthenticated).toHaveBeenCalled())
  })
})
