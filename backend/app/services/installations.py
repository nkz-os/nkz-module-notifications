"""Where notifications is enabled: the one rule every sender follows.

The module acts only for organisations where its installation is enabled. The
answer comes from the platform (entity-manager, SDK ``installed_tenants``),
never from the core tables.

entity-manager stops answering for minutes during its own rollouts and module
publishes. So when it does not answer, the last good answer is still used if it
is less than ``STALE_OK_S`` old (logged as a warning). Without a recent good
answer nothing is sent: ``InstallationsUnknown`` is raised and the caller logs
an error and sends nothing. An outage is never read as "enabled everywhere" or
"enabled nowhere".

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

from nkz_platform_sdk.installations import InstalledTenantsUnavailable, installed_tenants

from app.config import get_settings

logger = logging.getLogger(__name__)

MODULE_ID = "notifications"
# A good answer newer than this is reused without asking again.
FRESH_S = 60.0
# When entity-manager does not answer, a good answer up to this old is still used.
STALE_OK_S = 900.0


class InstallationsUnknown(Exception):
    """No recent answer on where the module is enabled: send nothing."""


_lock = threading.Lock()
_last: tuple[float, frozenset[str]] | None = None


def _fetch_enabled() -> frozenset[str]:
    settings = get_settings()
    secret = os.getenv("INTERNAL_SERVICE_SECRET", "") or settings.internal_service_secret
    inst = asyncio.run(installed_tenants(MODULE_ID, internal_secret=secret))
    return frozenset(inst.enabled)


def enabled_tenants(*, clock: Callable[[], float] = time.monotonic) -> frozenset[str]:
    """Organisations where notifications is enabled. Raises InstallationsUnknown, never returns a guess."""
    global _last
    with _lock:
        now = clock()
        if _last is not None and now - _last[0] < FRESH_S:
            return _last[1]
        try:
            tenants = _fetch_enabled()
        except InstalledTenantsUnavailable as exc:
            if _last is not None and now - _last[0] < STALE_OK_S:
                logger.warning(
                    "installations: entity-manager did not answer (%s); using the answer from %.0f s ago",
                    exc, now - _last[0],
                )
                return _last[1]
            logger.error("installations: entity-manager did not answer (%s) and no recent answer; sending nothing", exc)
            raise InstallationsUnknown(str(exc)) from exc
        _last = (now, tenants)
        return tenants


def is_enabled(tenant_id: str, *, clock: Callable[[], float] = time.monotonic) -> bool:
    """True when notifications is enabled for the organisation. Raises InstallationsUnknown."""
    return tenant_id in enabled_tenants(clock=clock)


def _reset_for_tests() -> None:
    global _last
    with _lock:
        _last = None
