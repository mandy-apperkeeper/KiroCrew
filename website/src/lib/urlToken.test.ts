import { afterEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { captureUrlToken, exchangePageLink, hasUrlToken, takeUrlToken } from './urlToken'

function fakeWindow(href: string) {
  const calls: string[] = []
  const win = {
    location: { href } as Location,
    history: { state: { k: 1 }, replaceState: (_s: unknown, _t: string, url: string) => { calls.push(url) } } as unknown as History,
  }
  return { win, calls }
}

/** A token whose payload carries *claims*, the shape the channel redirect issues. */
const tokenFor = (claims: Record<string, unknown>) =>
  `${btoa(JSON.stringify(claims)).replace(/\+/g, '-').replace(/\//g, '_')}.sig`

const LINK = tokenFor({ prompt: 'look into this', channel: 'C1', thread_ts: '1.2' })

afterEach(() => { void takeUrlToken() })

describe('captureUrlToken', () => {
  it('strips only the token from the address before anything renders, and keeps it for one read', async () => {
    const { win, calls } = fakeWindow(`http://localhost:5476/chat?sid=chat-1&token=${LINK}#x`)
    captureUrlToken(win, async () => true)
    expect(calls).toEqual(['/chat?sid=chat-1#x'])
    expect(hasUrlToken()).toBe(true)
    await expect(takeUrlToken()).resolves.toBe(LINK)
    expect(hasUrlToken()).toBe(false)
    await expect(takeUrlToken()).resolves.toBeNull()
  })

  it('asks the gateway about this exact token at capture, before anything takes it', async () => {
    const confirm = vi.fn(async () => true)
    captureUrlToken(fakeWindow(`http://localhost:5476/chat?token=${LINK}`).win, confirm)
    await vi.waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
    expect(confirm).toHaveBeenCalledWith(LINK)
    expect(hasUrlToken()).toBe(true)
  })

  it.each([
    ['refuses it (a forged or expired token)', async () => false],
    ['cannot be reached', async () => { throw new TypeError('Failed to fetch') }],
  ])('strips but drops a token when the gateway %s, so none of its claims are read', async (_label, confirm) => {
    const { win, calls } = fakeWindow(`http://localhost:5476/chat?sid=chat-1&token=${LINK}`)
    captureUrlToken(win, confirm)
    expect(calls).toEqual(['/chat?sid=chat-1'])
    await expect(takeUrlToken()).resolves.toBeNull()
  })

  it('does not ask about a token that carries nothing the chat page acts on', async () => {
    const confirm = vi.fn(async () => true)
    captureUrlToken(fakeWindow('http://localhost:5476/?token=abc.def').win, confirm)
    expect(hasUrlToken()).toBe(true)
    await expect(takeUrlToken()).resolves.toBeNull()
    expect(confirm).not.toHaveBeenCalled()
  })

  it('leaves an address without a token alone', () => {
    const { win, calls } = fakeWindow('http://localhost:5476/chat?sid=chat-1')
    captureUrlToken(win)
    expect(calls).toEqual([])
    expect(hasUrlToken()).toBe(false)
  })

  it('strips an empty token without keeping one', () => {
    const { win, calls } = fakeWindow('http://localhost:5476/?token=')
    captureUrlToken(win)
    expect(calls).toEqual(['/'])
    expect(hasUrlToken()).toBe(false)
  })

  it('runs in boot before the first render, so no screen ever shows the token', () => {
    const main = readFileSync(resolve(__dirname, '../main.tsx'), 'utf8')
    const boot = main.slice(main.indexOf('function boot('))
    expect(boot.indexOf('captureUrlToken()')).toBeGreaterThan(-1)
    expect(boot.indexOf('captureUrlToken()')).toBeLessThan(boot.indexOf('createRoot('))
  })
})

describe('the default confirmation', () => {
  it.each([
    [{ sub: 'alice' }, true],
    [{ sub: 'alice', no_refresh: '1' }, false],
    [{ app: 'example' }, false],
  ] as const)('requests a cookie pair only for renewable sign-in links (%j)', async (claims, renewable) => {
    const original = window.location.href
    const fetchMock = vi.fn(async () => Response.json({ token_accepted: true }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      window.history.replaceState(null, '', '/?token=' + encodeURIComponent(tokenFor(claims)))
      expect(await exchangePageLink()).toBe(renewable ? true : undefined)
      if (!renewable) captureUrlToken()
      await expect(takeUrlToken()).resolves.toBeNull()
      expect(fetchMock).toHaveBeenCalledTimes(renewable ? 1 : 0)
    } finally {
      window.history.replaceState(null, '', original)
      vi.unstubAllGlobals()
    }
  })

  it.each([true, false])('uses the scoped exchange verdict (%s) for the signed prompt', async accepted => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ token_accepted: accepted })))
    vi.stubGlobal('fetch', fetchMock)
    const original = window.location.href
    try {
      window.history.replaceState(null, '', '/chat?token=' + encodeURIComponent(LINK))
      await expect(exchangePageLink()).resolves.toBe(accepted)
      await expect(takeUrlToken()).resolves.toBe(accepted ? LINK : null)
      expect(fetchMock.mock.calls).toEqual([['/api/auth/me?token=' + encodeURIComponent(LINK) + '&exchange=1', {
        signal: expect.any(AbortSignal),
        credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
        referrerPolicy: 'no-referrer', cache: 'no-store',
      }]])
      expect(location.search).toBe('')
    } finally {
      window.history.replaceState(null, '', original)
      vi.unstubAllGlobals()
    }
  })

  it.each(['network', '400', '429', '502', 'non-JSON'])('falls back to the direct page exchange on %s', async failure => {
    const original = location.href
    const fetchMock = vi.fn<typeof fetch>()
    if (failure === 'network') fetchMock.mockRejectedValueOnce(new TypeError('offline'))
    else fetchMock.mockResolvedValueOnce(new Response('<html>', { status: failure === 'non-JSON' ? 200 : Number(failure) }))
    fetchMock.mockResolvedValueOnce(new Response('<html>'))
    fetchMock.mockResolvedValueOnce(Response.json({ token_accepted: false }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      history.replaceState(null, '', '/chat?sid=1&token=' + encodeURIComponent(LINK))
      const exchange = exchangePageLink()
      expect(location.search).toBe('?sid=1')
      await expect(exchange).resolves.toBe(false)
      expect(fetchMock).toHaveBeenCalledTimes(3)
      for (const [i, [input, options]] of fetchMock.mock.calls.entries()) {
        const target = new URL(String(input), location.href)
        expect(target.origin).toBe(location.origin)
        expect(target.pathname).toBe(i === 1 ? '/chat' : '/api/auth/me')
        expect(target.searchParams.get('token')).toBe(LINK)
        expect(options).toMatchObject({ redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer' })
        expect(options?.signal).toBeInstanceOf(AbortSignal)
      }
      await expect(takeUrlToken()).resolves.toBeNull()
    } finally {
      history.replaceState(null, '', original)
      vi.unstubAllGlobals()
    }
  })

  it.each([true, false])('keeps a fallback chat action only on exact-link confirmation (%s)', async accepted => {
    const original = location.href
    const fetchMock = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response(null, { status: 400 }))
      .mockResolvedValueOnce(new Response('<html>'))
      .mockResolvedValueOnce(Response.json({ token_accepted: accepted }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      history.replaceState(null, '', '/chat?token=' + encodeURIComponent(LINK))
      await expect(exchangePageLink()).resolves.toBe(accepted)
      expect(fetchMock).toHaveBeenCalledTimes(3)
      const confirm = new URL(String(fetchMock.mock.calls[2][0]), location.href)
      expect(confirm.pathname).toBe('/api/auth/me')
      expect(confirm.searchParams.get('token') === LINK).toBe(true)
      await expect(takeUrlToken()).resolves.toBe(accepted ? LINK : null)
    } finally {
      history.replaceState(null, '', original)
      vi.unstubAllGlobals()
    }
  })

  it('continues boot when the scoped request times out', async () => {
    const original = location.href
    vi.useFakeTimers()
    const fetchMock = vi.fn<typeof fetch>()
      .mockImplementationOnce((_url, init) => new Promise((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => reject(init.signal!.reason), { once: true })
      }))
      .mockResolvedValueOnce(new Response('<html>'))
      .mockResolvedValueOnce(Response.json({ token_accepted: false }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      history.replaceState(null, '', '/chat?token=' + encodeURIComponent(LINK))
      const pending = exchangePageLink()
      const signal = fetchMock.mock.calls[0][1]?.signal
      await vi.advanceTimersByTimeAsync(10_000)
      expect(signal?.aborted).toBe(true)
      await expect(pending).resolves.toBe(false)
      expect(fetchMock).toHaveBeenCalledTimes(3)
    } finally {
      vi.useRealTimers()
      history.replaceState(null, '', original)
      vi.unstubAllGlobals()
    }
  })

  it.each([401, 403])('finishes sign-in without retrying a refusal (%s)', async status => {
    const original = location.href
    const fetchMock = vi.fn(async () => new Response(null, { status }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      history.replaceState(null, '', '/chat?token=' + encodeURIComponent(LINK))
      await expect(exchangePageLink()).resolves.toBe(false)
      expect(fetchMock).toHaveBeenCalledTimes(1)
      await expect(takeUrlToken()).resolves.toBeNull()
    } finally {
      history.replaceState(null, '', original)
      vi.unstubAllGlobals()
    }
  })

  it('asks /api/auth/me with the token and trusts only token_accepted', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ user_id: 'u', token_accepted: false }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      captureUrlToken(fakeWindow(`http://localhost:5476/chat?token=${LINK}`).win)
      // A 200 on the session cookie alone is not the token being accepted.
      await expect(takeUrlToken()).resolves.toBeNull()
      expect(fetchMock).toHaveBeenCalledWith('/api/auth/me?token=' + encodeURIComponent(LINK), { credentials: 'include' })

      fetchMock.mockImplementationOnce(async () => new Response(JSON.stringify({ user_id: 'u', token_accepted: true }), { status: 200 }))
      captureUrlToken(fakeWindow(`http://localhost:5476/chat?token=${LINK}`).win)
      await expect(takeUrlToken()).resolves.toBe(LINK)
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
