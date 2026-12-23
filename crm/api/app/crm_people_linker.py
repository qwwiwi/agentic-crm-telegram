"""CRM people linker loop.

A background loop (main.py lifespan) that only CALLS the people-layer RPCs over
PostgREST with the service key; every rule lives in SQL:

  * ``crm_link_batch(p_limit, p_full=false)`` — incremental pass every 2 min;
  * ``crm_link_batch(p_limit, p_full=true)``  — full pass at start and every 30 min;
  * ``crm_gc(p_older_than)``                  — once a day, only with the env
    ``CRM_LINKER_GC_ENABLED`` (off by default: ``crm_gc`` does not check
    the DB kill switch).

A pass repeats the batch while it answers ``more=true`` (at most ``MAX_CALLS``
calls per tick; the rest is picked up by the next tick). Two gates: the env
``CRM_LINKER_ENABLED`` (off → the loop is not started) and the DB kill switch
``crm_linker_config.enabled`` (off → ``{skipped: true, reason: 'disabled'}``,
nothing written). Several uvicorn workers may run the loop: the RPC takes the
people mutex, a second caller gets ``{skipped: true, reason: 'busy'}``.

Writes only ``crm_*`` (the RPCs do). Logs counts
only — never an e-mail, a Telegram id or a person id.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from app import db
from app.config import settings

logger = logging.getLogger(__name__)

INCREMENTAL_S = 120.0
FULL_EVERY_S = 30 * 60.0
GC_EVERY_S = 24 * 3600.0
# Changed links per call: one sub-transaction per changed row, so the backfill
# stays far below the 64-subxid cache.
BATCH_LIMIT = 50
MAX_CALLS = 20
GC_OLDER_THAN = "1 day"
# HTTP timeout of one RPC: above the batch's 20 s soft deadline plus the
# conflict refresh after it, so the answer (and its ``more``) is not lost.
RPC_TIMEOUT_S = 60.0
# 3 failed ticks in a row → one ERROR line.
FAILURES_ALERT = 3

# Counters of crm_link_batch summed over a pass; anything else in the answer is ignored.
_COUNTERS = ("scanned", "linked", "relinked", "refreshed", "unchanged", "pinned", "gone",
             "observations", "owners_created", "owners_gone", "owners_changed",
             "conflicts_opened", "claimants_added", "errors")
_CHANGES = ("linked", "relinked", "refreshed", "gone", "observations", "owners_created",
            "owners_gone", "owners_changed", "conflicts_opened", "claimants_added")


@dataclass
class PassResult:
    """One pass: the batch called until ``more=false``, a skip or the call cap."""

    full: bool
    calls: int = 0
    skipped: str | None = None   # 'disabled' | 'busy' | other reason from SQL
    capped: bool = False         # stopped at MAX_CALLS with more=true
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.skipped is None and not self.capped

    @property
    def changes(self) -> int:
        return sum(self.counts.get(k, 0) for k in _CHANGES)


@dataclass
class LinkerState:
    """Schedule of one worker's loop (monotonic seconds); 0 = due now."""

    next_full_at: float = 0.0
    next_gc_at: float = 0.0
    failures: int = 0
    last_skip: str | None = None


async def run_pass(*, full: bool) -> PassResult:
    """Call ``crm_link_batch`` while it answers ``more=true`` (≤ ``MAX_CALLS``).

    Raises:
        db.DatabaseRequestError, httpx.RequestError: transport / DB failure
            (the batch rolled back as a whole; the next tick retries).
    """
    res = PassResult(full=full)
    while res.calls < MAX_CALLS:
        out = await db.crm_people_rpc("crm_link_batch",
                                      {"p_limit": BATCH_LIMIT, "p_full": full},
                                      timeout=RPC_TIMEOUT_S)
        res.calls += 1
        if not isinstance(out, dict):
            raise ValueError("crm_link_batch: unexpected answer")
        if out.get("skipped"):
            res.skipped = str(out.get("reason") or "unknown")
            return res
        for k in _COUNTERS:
            v = out.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                res.counts[k] = res.counts.get(k, 0) + v
        if not out.get("more"):
            return res
    res.capped = True
    return res


def _log_pass(res: PassResult, state: LinkerState) -> None:
    kind = "full" if res.full else "incremental"
    if res.skipped is not None:
        # Quiet: busy is routine with several workers; disabled is logged once.
        if res.skipped != state.last_skip and res.skipped != "busy":
            logger.info("crm linker: %s pass skipped (%s)", kind, res.skipped)
        else:
            logger.debug("crm linker: %s pass skipped (%s)", kind, res.skipped)
        if not res.counts:
            return
    counts = " ".join(f"{k}={res.counts.get(k, 0)}" for k in _COUNTERS)
    # A pass skipped as busy after earlier calls changed rows still logs them.
    level = logging.INFO if res.full or res.changes or res.capped else logging.DEBUG
    logger.log(level, "crm linker: %s pass calls=%d capped=%s skipped=%s %s",
               kind, res.calls, res.capped, res.skipped, counts)
    if res.counts.get("errors"):
        logger.warning("crm linker: %d row error(s) in crm_person_resolve_errors",
                       res.counts["errors"])


async def _gc() -> bool:
    """One ``crm_gc``; False on failure (incl. a busy mutex, 55P03) — retried next tick."""
    try:
        n = await db.crm_people_rpc("crm_gc", {"p_older_than": GC_OLDER_THAN},
                                    timeout=RPC_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 — GC is best effort, retried next tick
        logger.warning("crm linker: gc failed (%s)", type(exc).__name__)
        return False
    logger.info("crm linker: gc removed %s unreferenced people",
                n if isinstance(n, int) else 0)
    return True


async def tick(state: LinkerState, now: float) -> PassResult | None:
    """One iteration: a full pass when due (else incremental), then GC when due.

    A full pass is rescheduled only once it completed, so a skipped (DB kill
    switch, busy) or capped full pass is retried on the next tick, and a pass
    skipped as ``disabled`` makes the next one full — flipping
    ``crm_linker_config.enabled`` on starts with a full pass within 2 min.
    GC runs only with ``CRM_LINKER_GC_ENABLED`` and right after a pass of this
    tick that held the mutex (not skipped).

    Returns:
        The pass, or None when it failed (transport / DB error, logged).
    """
    full = now >= state.next_full_at
    try:
        res = await run_pass(full=full)
    except Exception as exc:  # noqa: BLE001 — a failed pass must not stop the loop
        state.failures += 1
        log = logger.error if state.failures >= FAILURES_ALERT else logger.warning
        log("crm linker: %s pass failed (%s), %d in a row",
            "full" if full else "incremental", type(exc).__name__, state.failures)
        return None
    state.failures = 0
    _log_pass(res, state)
    state.last_skip = res.skipped
    if full and res.complete:
        state.next_full_at = now + FULL_EVERY_S
    if res.skipped == "disabled":
        # Rows may have changed while the kill switch was off: once it is back
        # on, the next pass is a full one, not incrementals for up to 30 min.
        state.next_full_at = now
    if (settings.crm_linker_gc_enabled and res.skipped is None
            and now >= state.next_gc_at and await _gc()):
        state.next_gc_at = now + GC_EVERY_S
    return res


async def linker_loop() -> None:
    """Background loop (main.py lifespan): ``tick`` now, then every ``INCREMENTAL_S``.

    Returns at once while ``CRM_LINKER_ENABLED`` is off (the default).
    """
    if not settings.crm_linker_enabled:
        logger.info("CRM_LINKER_ENABLED is off — people linker not started")
        return
    logger.info("crm linker: started (incremental %ds, full %ds, gc %s)",
                int(INCREMENTAL_S), int(FULL_EVERY_S),
                f"{int(GC_EVERY_S)}s" if settings.crm_linker_gc_enabled else "off")
    state = LinkerState()
    while True:
        try:
            await tick(state, time.monotonic())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a failed pass must not stop the loop
            logger.exception("crm linker: tick failed")
        await asyncio.sleep(INCREMENTAL_S)
