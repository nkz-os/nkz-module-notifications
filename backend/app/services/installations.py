"""Where notifications is enabled: the one rule every sender follows.

The module acts only for organisations where its installation is enabled. The
answer comes from the platform (entity-manager, SDK ``installed_tenants``),
never from the core tables.

entity-manager stops answering for minutes during its own rollouts and module
publishes. So when it does not answer, the last good answer is still used if it
is less than ``STALE_OK_S`` old (logged as a warning), but only to SEND where it
says "enabled": a stale answer never proves "not enabled", so nothing is
dropped or discarded on its strength (``is_enabled`` raises instead). Without a
recent good answer nothing is sent: ``InstallationsUnknown`` is raised and the
caller logs an error and sends nothing. An outage is never read as "enabled
everywhere" or "enabled nowhere".

Callers run in worker threads (the weekly loop, the digest loop, the Orion
notification handler, sync FastAPI routes), so this module is synchronous.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from nkz_platform_sdk.installations import installed_tenants

from app.config import get_settings

logger = logging.getLogger(__name__)

MODULE_ID = "notifications"
# A good answer newer than this is reused without asking again.
FRESH_S = 60.0
# When entity-manager does not answer, a good answer up to this old is still used.
STALE_OK_S = 900.0
# After a failed ask, do not ask again for this long (each ask can take the SDK's 10 s timeout).
RETRY_AFTER_FAILURE_S = 30.0


class InstallationsUnknown(Exception):
    """No recent answer on where the module is enabled (or none that can prove it): send nothing."""


@dataclass(frozen=True)
class Answer:
    tenants: frozenset[str]
    stale: bool  # True: entity-manager did not answer; this is an older good answer


_lock = threading.Lock()
_last: tuple[float, frozenset[str]] | None = None
_last_failure: tuple[float, str] | None = None


def internal_secret() -> str:
    return os.getenv("INTERNAL_SERVICE_SECRET", "") or get_settings().internal_service_secret


def _fetch_enabled() -> frozenset[str]:
    inst = asyncio.run(installed_tenants(MODULE_ID, internal_secret=internal_secret()))
    return frozenset(inst.enabled)


def lookup(*, clock: Callable[[], float] = time.monotonic) -> Answer:
    """Where notifications is enabled, and whether the answer is stale. Raises InstallationsUnknown."""
    global _last, _last_failure
    with _lock:
        now = clock()
        if _last is not None and now - _last[0] < FRESH_S:
            return Answer(_last[1], stale=False)
        if _last_failure is not None and now - _last_failure[0] < RETRY_AFTER_FAILURE_S:
            reason = _last_failure[1]
        else:
            try:
                tenants = _fetch_enabled()
            except Exception as exc:  # noqa: BLE001 - any failure is "not known", never a guess
                reason = f"{type(exc).__name__}: {exc}"
                _last_failure = (now, reason)
            else:
                _last, _last_failure = (now, tenants), None
                return Answer(tenants, stale=False)
        if _last is not None and now - _last[0] < STALE_OK_S:
            logger.warning(
                "installations: entity-manager did not answer (%s); using the answer from %.0f s ago",
                reason, now - _last[0],
            )
            return Answer(_last[1], stale=True)
        logger.error("installations: entity-manager did not answer (%s) and no recent answer; sending nothing", reason)
        raise InstallationsUnknown(reason)


def enabled_tenants(*, clock: Callable[[], float] = time.monotonic) -> frozenset[str]:
    """Organisations where notifications is enabled (possibly from a stale answer). Raises InstallationsUnknown."""
    return lookup(clock=clock).tenants


def is_enabled(tenant_id: str, *, clock: Callable[[], float] = time.monotonic) -> bool:
    """True when enabled; False only on a FRESH answer. Raises InstallationsUnknown otherwise."""
    answer = lookup(clock=clock)
    if tenant_id in answer.tenants:
        return True
    if answer.stale:
        raise InstallationsUnknown("stale answer cannot prove the module is not enabled")
    return False


def _reset_for_tests() -> None:
    global _last, _last_failure
    with _lock:
        _last = None
        _last_failure = None
