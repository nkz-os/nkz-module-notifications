"""Where notifications is enabled: the one rule every sender follows.

The module acts only for organisations where its installation is enabled. The
answer comes from the platform (entity-manager, SDK ``installed_tenants``),
never from the core tables.

The answer is kept in memory and refreshed in the background (``run_refresher``,
every ``REFRESH_S``), so it is normally fresh. entity-manager stops answering
for minutes during its own rollouts and module publishes. When it does not
answer, the last good answer is still used if it is less than ``STALE_OK_S`` old
(logged as a warning), but only to SEND where it says "enabled": a stale answer
never proves "not enabled", so nothing is dropped or discarded on its strength
(``is_enabled`` raises instead). Without a recent good answer nothing is sent:
``InstallationsUnknown`` is raised and the caller logs an error and sends
nothing. An outage is never read as "enabled everywhere" or "enabled nowhere".

The Orion notification path calls with ``wait=False``: it never waits for
entity-manager, it reads memory and, when memory is not fresh, starts a refresh
in the background. The state lock is never held across the network call.

Organisation ids are compared in the platform's canonical form (lower case,
runs of anything but ``[a-z0-9]`` as one hyphen), so the same organisation
matches whichever form a header, a queue row or the platform answer carries.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from nkz_platform_sdk.installations import installed_tenants

from app.config import get_settings

logger = logging.getLogger(__name__)

MODULE_ID = "notifications"
# A good answer newer than this is reused without asking again. After a deactivation an alert can
# still go out for up to this long (activation already waits for the next subscription reconcile).
FRESH_S = 300.0
# When entity-manager does not answer, a good answer up to this old is still used.
STALE_OK_S = 900.0
# After a failed ask, a waiting caller does not ask again for this long (each ask can take 10 s).
RETRY_AFTER_FAILURE_S = 30.0
# Whole-ask limit (the SDK's own timeout is per network phase, a slow drip could outlast it).
ASK_TIMEOUT_S = 10.0
# Background refresh: on success every REFRESH_S, after a failure every REFRESH_FAILED_S.
# REFRESH_S + 2 * ASK_TIMEOUT_S < FRESH_S: an answer is stamped when its ask starts, so even with two
# slowest asks in a row the next answer lands before the current one stops being fresh.
REFRESH_S = 240.0
REFRESH_FAILED_S = 15.0


class InstallationsUnknown(Exception):
    """No recent answer on where the module is enabled (or none that can prove it): send nothing."""


def tenant_key(tenant_id: str) -> str:
    """Canonical form of an organisation id (same rule as the platform's normalize_tenant_id)."""
    nfd = unicodedata.normalize("NFD", str(tenant_id or "").strip())
    ascii_only = "".join(c for c in nfd if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")


@dataclass(frozen=True)
class Answer:
    tenants: frozenset[str]
    stale: bool  # True: entity-manager did not answer; this is an older good answer
    keys: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "keys", frozenset(tenant_key(t) for t in self.tenants))

    def has(self, tenant_id: str) -> bool:
        return tenant_key(tenant_id) in self.keys


_state_lock = threading.Lock()  # guards _last / _last_failure; never held across the network
_fetch_lock = threading.Lock()  # one ask to entity-manager at a time
_last: tuple[float, frozenset[str]] | None = None
_last_failure: tuple[float, str] | None = None


def internal_secret() -> str:
    return os.getenv("INTERNAL_SERVICE_SECRET", "") or get_settings().internal_service_secret


def _fetch_enabled() -> frozenset[str]:
    inst = asyncio.run(asyncio.wait_for(
        installed_tenants(MODULE_ID, internal_secret=internal_secret(), timeout=ASK_TIMEOUT_S),
        timeout=ASK_TIMEOUT_S,
    ))
    return frozenset(inst.enabled)


def _ask(clock: Callable[[], float]) -> None:
    """Ask entity-manager and store the outcome. Caller holds _fetch_lock, not _state_lock."""
    global _last, _last_failure
    started = clock()
    try:
        tenants = _fetch_enabled()
    except Exception as exc:  # noqa: BLE001 - any failure is "not known", never a guess
        with _state_lock:
            _last_failure = (started, f"{type(exc).__name__}: {exc}")
        return
    with _state_lock:
        _last, _last_failure = (started, tenants), None


def _needs_ask(now: float) -> bool:
    with _state_lock:
        if _last is not None and now - _last[0] < FRESH_S:
            return False
        return _last_failure is None or now - _last_failure[0] >= RETRY_AFTER_FAILURE_S


def _refresh_in_background(clock: Callable[[], float]) -> None:
    def run() -> None:
        if not _fetch_lock.acquire(blocking=False):
            return  # an ask is already running
        try:
            _ask(clock)
        finally:
            _fetch_lock.release()

    if not _fetch_lock.locked():
        threading.Thread(target=run, name="installations-refresh", daemon=True).start()


def lookup(*, clock: Callable[[], float] = time.monotonic, wait: bool = True) -> Answer:
    """Where notifications is enabled, and whether the answer is stale. Raises InstallationsUnknown.

    wait=False never waits for entity-manager: it answers from memory and refreshes in the background.
    """
    if _needs_ask(clock()):
        if wait:
            with _fetch_lock:
                if _needs_ask(clock()):  # another caller may have asked meanwhile
                    _ask(clock)
        else:
            _refresh_in_background(clock)
    now = clock()
    with _state_lock:
        last, failure = _last, _last_failure
    if last is not None and now - last[0] < FRESH_S:
        return Answer(last[1], stale=False)
    reason = failure[1] if failure is not None else "no answer yet"
    if last is not None and now - last[0] < STALE_OK_S:
        logger.warning(
            "installations: entity-manager did not answer (%s); using the answer from %.0f s ago",
            reason, now - last[0],
        )
        return Answer(last[1], stale=True)
    logger.error("installations: entity-manager did not answer (%s) and no recent answer; sending nothing", reason)
    raise InstallationsUnknown(reason)


def enabled_tenants(*, clock: Callable[[], float] = time.monotonic) -> frozenset[str]:
    """Organisations where notifications is enabled (possibly from a stale answer). Raises InstallationsUnknown."""
    return lookup(clock=clock).tenants


def is_enabled(tenant_id: str, *, clock: Callable[[], float] = time.monotonic, wait: bool = True) -> bool:
    """True when enabled; False only on a FRESH answer. Raises InstallationsUnknown otherwise."""
    answer = lookup(clock=clock, wait=wait)
    if answer.has(tenant_id):
        return True
    if answer.stale:
        raise InstallationsUnknown("stale answer cannot prove the module is not enabled")
    return False


def refresh_now(*, clock: Callable[[], float] = time.monotonic) -> bool:
    """Ask entity-manager now (waits for an ask already running). True when the answer is fresh after it."""
    with _fetch_lock:
        _ask(clock)
    with _state_lock:
        return _last is not None and _last_failure is None


# Own thread: a burst of notification work in the shared default executor must not delay the refresh.
_refresh_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="installations-refresher")


async def run_refresher() -> None:
    """Keep the answer fresh: ask at start, then every REFRESH_S (REFRESH_FAILED_S after a failure). Never raises."""
    loop = asyncio.get_running_loop()
    while True:
        ok = False
        try:
            ok = await loop.run_in_executor(_refresh_executor, refresh_now)
            if not ok:
                logger.warning("installations: background refresh failed; retrying in %.0f s", REFRESH_FAILED_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("installations: background refresh error: %s", exc)
        await asyncio.sleep(REFRESH_S if ok else REFRESH_FAILED_S)


def _reset_for_tests() -> None:
    global _last, _last_failure
    with _state_lock:
        _last = None
        _last_failure = None
