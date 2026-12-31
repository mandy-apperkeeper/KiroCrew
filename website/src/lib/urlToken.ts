/**
 * The dashboard's `?token=` sign-in credential, taken off the address bar
 * before the first render.
 *
 * The exchange runs on the refresh cookie's path before authenticated boot
 * reads. A chat link's claims are used only after the gateway accepts that link.
 */
import { exchangePastedToken } from '../api/client'
import { exchangesCookiePair, extractPromptFromToken, extractSlackContextFromToken } from '../utils/tokenPrompt'
import { isRelayedPane } from './basePath'
import { registerModuleStateReset } from './moduleStateReset'
import { withDeadline } from './withDeadline'

/** Whether the gateway accepts *token* as the credential of a request. */
export type ConfirmToken = (token: string) => Promise<boolean>

const gatewayAccepts: ConfirmToken = async token => (await exchangePastedToken(token)).tokenAccepted

const EXCHANGE_TIMEOUT_MS = 10_000

async function exchange(token: string, page: URL): Promise<boolean> {
  const options: RequestInit = {
    credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
    referrerPolicy: 'no-referrer', cache: 'no-store',
  }
  const confirmUrl = '/api/auth/me?token=' + encodeURIComponent(token)
  const verdict = (url: string) => withDeadline(EXCHANGE_TIMEOUT_MS, undefined, async signal => {
    const response = await fetch(url, { ...options, signal })
    if (response.status === 401 || response.status === 403) return false
    if (response.ok) return (await response.json())?.token_accepted
  })
  try {
    const accepted = await verdict(confirmUrl + '&exchange=1')
    if (typeof accepted === 'boolean') return accepted
  } catch { /* The page path can still admit the smaller Cookie header. */ }
  try {
    const response = await withDeadline(EXCHANGE_TIMEOUT_MS, undefined, signal =>
      fetch(page.href, { ...options, headers: { Accept: '*/*' }, signal }))
    if (response.ok && carriesClaims(token)) return await verdict(confirmUrl) === true
  } catch { /* Normal signed-out boot can recover an unavailable gateway. */ }
  return false
}

export function exchangePageLink(): Promise<boolean> | undefined {
  const page = new URL(window.location.href)
  const token = page.searchParams.get('token')
  if (!token || isRelayedPane() || !exchangesCookiePair(token)) return
  stripToken(window, new URL(page.href))
  const accepted = exchange(token, page)
  urlToken = carriesClaims(token) ? accepted.then(ok => ok ? token : null) : null
  return accepted
}

let urlToken: Promise<string | null> | null = null

/** Whether the chat page would act on *token*'s claims (useSignedLinkAnchor). */
function carriesClaims(token: string): boolean {
  const { sessionKey, channel, threadTs } = extractSlackContextFromToken(token)
  return extractPromptFromToken(token) !== null || sessionKey !== null || (channel !== null && threadTs !== null)
}

/** Read `?token=` and strip only that param from the address. Call once, before render. */
export function captureUrlToken(
  win: Pick<Window, 'location' | 'history'> = window,
  confirm: ConfirmToken = gatewayAccepts,
): void {
  const url = new URL(win.location.href)
  const token = url.searchParams.get('token') || null
  // A refusal, an unreachable gateway or an unreadable answer all drop the token.
  urlToken = token
    ? Promise.resolve()
      .then(() => carriesClaims(token) && confirm(token))
      .then(ok => (ok ? token : null), () => null)
    : null
  stripToken(win, url)
}

function stripToken(win: Pick<Window, 'history'>, url: URL): void {
  if (!url.searchParams.has('token')) return
  url.searchParams.delete('token')
  win.history.replaceState(win.history.state, '', url.pathname + url.search + url.hash)
}

/** True while a captured token has not been taken yet, confirmed or not. */
export function hasUrlToken(): boolean {
  return urlToken !== null
}

/** The captured token, once, and only if the gateway accepted it: otherwise null. */
export function takeUrlToken(): Promise<string | null> {
  const token = urlToken ?? Promise.resolve(null)
  urlToken = null
  return token
}

/** Test seam: no token captured, as at load. */
export function __resetUrlTokenForTests(): void {
  urlToken = null
}
registerModuleStateReset(__resetUrlTokenForTests)
