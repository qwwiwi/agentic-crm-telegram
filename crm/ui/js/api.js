// Fetch helpers: same-origin session cookie; 401 → AuthError (show login). No answer is kept.
export class AuthError extends Error {}

// The session number: endSession() (every session change – logout, a 401, a new login) starts a new one; an
// answer that was in flight across the change is dropped by its writer (``sessionGuard``).
let session = 0;

// A check bound to the session current now: false once the session changed (capture BEFORE the await).
export function sessionGuard() {
  const g = session;
  return () => g === session;
}

// A request stopped by its AbortSignal (a superseded render, the 20 s cap, another lead card opened).
export function isAbortError(e) {
  return Boolean(e) && e.name === "AbortError";
}

// ``signal``: the caller's AbortSignal; an aborted request rejects with AbortError.
export async function apiGet(path, { signal } = {}) {
  const r = await fetch(path, { credentials: "same-origin", headers: { Accept: "application/json" }, signal });
  if (r.status === 401) { // the session is gone: nothing of it may repaint under the next login
    endSession();
    throw new AuthError("unauthorized");
  }
  if (!r.ok) throw Object.assign(new Error(`сервер ответил ${r.status}`), { status: r.status });
  return (await r.json()).data;
}

export function endSession() {
  session++;
}
