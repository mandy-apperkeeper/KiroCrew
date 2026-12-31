/**
 * Token retry logic for 403 auto-recovery after gateway restart, and the
 * signed-in dashboard load that it and the boot path share.
 * Extracted for testability.
 */
function createTokenRetryHandler(refreshFn, maxRetries = 2) {
  let retries = 0;
  return async function onNavigate(httpCode) {
    if (httpCode === 403 && retries < maxRetries) {
      retries++;
      await refreshFn();
    } else if (httpCode === 200) {
      retries = 0;
    }
  };
}

/**
 * The path+query a 403 retry should re-request, derived from the URL that
 * actually failed rather than from the window's entry path.
 *
 * A window's entry path can carry a ONE-SHOT intent -- "/chat?new=1" mints a
 * blank session and the SPA immediately replaces the URL with "?sid=<slot>".
 * Replaying the entry path on a later 403 would mint a SECOND session and swap
 * out the one the user is looking at, so the retry has to follow the window.
 *
 * The stale `token` is dropped: the caller signs in with a freshly fetched one.
 * A URL this gateway does not serve (the local splash `file://`, `about:blank`)
 * leaves `fallback` standing, so the entry intent survives until the dashboard
 * itself has navigated.
 */
function dashboardRetryPath(navigatedUrl, backendUrl, fallback = "") {
  let target;
  try {
    target = new URL(navigatedUrl);
    if (target.origin !== new URL(backendUrl).origin) return fallback;
  } catch {
    return fallback;
  }
  target.searchParams.delete("token");
  const query = target.searchParams.toString();
  return `${target.pathname}${query ? `?${query}` : ""}`;
}

/**
 * `path` resolved against the gateway at `backendUrl`, or the gateway root when
 * it would leave that origin. A same-origin page can carry a `//host` pathname,
 * which a relative resolve turns into another host.
 */
function dashboardUrlFor(backendUrl, path = "") {
  const root = new URL(backendUrl);
  if (!path) return root.toString();
  try {
    const target = new URL(path, root);
    // `blob:` and `filesystem:` URLs report their inner origin, so the scheme
    // has to match too.
    if (target.protocol === root.protocol && target.origin === root.origin) {
      return target.toString();
    }
  } catch {
    // Falls back to the root below.
  }
  return root.toString();
}

/**
 * How long the sign-in request may take before the page loads anyway. The boot
 * path starts the liveness monitor only after the load, so a gateway that
 * wedges mid-exchange must not hold it off forever.
 */
const EXCHANGE_TIMEOUT_MS = 10_000;

/**
 * Load a dashboard URL signed in with `token`, keeping the token out of the
 * page's address.
 *
 * The scoped request sees the refresh cookies in the window's session.
 * When a caller checks the page and its policy, it reads the signed-in document.
 */
async function loadDashboardWithToken(webContents, backendUrl, token, options = {}) {
  const { mayLoad, stillCurrent } = options;
  const url = options.url ? dashboardUrlFor(backendUrl, options.url) : backendUrl;
  let served = null;
  if (token) {
    const exchange = new URL(backendUrl);
    exchange.pathname = exchange.pathname.replace(/\/$/, "") + "/api/auth/me";
    exchange.search = "";
    exchange.hash = "";
    exchange.searchParams.set("token", token);
    exchange.searchParams.set("exchange", "1");
    const fetchPage = (target) => webContents.session.fetch(target, {
      signal: AbortSignal.timeout(EXCHANGE_TIMEOUT_MS), redirect: "error",
      credentials: "include", referrerPolicy: "no-referrer", cache: "no-store",
    });
    try {
      let accepted;
      try {
        const response = await fetchPage(exchange.href);
        if (response.status === 401 || response.status === 403) accepted = false;
        else if (response.ok) accepted = (await response.json())?.token_accepted;
      } catch { /* A smaller Cookie header can still reach the document. */ }
      if (!webContents.isDestroyed() && (typeof accepted !== "boolean" || (accepted && mayLoad))) {
        if (stillCurrent && !(await stillCurrent())) return {};
        const document = new URL(url);
        if (typeof accepted !== "boolean") document.searchParams.set("token", token);
        const response = await fetchPage(document.href);
        if (response.ok && mayLoad) {
          served = { text: await response.text(), policy: response.headers.get("content-security-policy") };
        }
      }
    } catch {
      // The bare load below then shows the signed-out page.
    }
  }
  if (stillCurrent && !(await stillCurrent())) return {};
  if (mayLoad && !(await mayLoad(served))) return {};
  return webContents.isDestroyed() ? {} : { loading: webContents.loadURL(url) };
}

module.exports = {
  createTokenRetryHandler,
  dashboardRetryPath,
  dashboardUrlFor,
  loadDashboardWithToken,
};
