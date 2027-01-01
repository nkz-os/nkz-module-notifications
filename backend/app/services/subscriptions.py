"""Registro idempotente de la suscripción Orion-LD a Alert.

La suscripción existe solo en las organizaciones donde notifications está
ACTIVADO. Dónde lo está lo dice la plataforma (entity-manager, SDK
`reconcile_installations`), no una consulta propia: crea donde está activado,
quita las suyas donde no, y no toca nada si la plataforma no responde.
Corre al arrancar y cada hora. Entre pasadas, `/internal/notify` vuelve a
comprobar la instalación antes de enviar (app.services.installations).
"""

import asyncio
import logging
import os

from nkz_platform_sdk.notify_auth import derived_tokens_from_env
from nkz_platform_sdk.subscriptions import SubscriptionRegistrar

from app.config import get_settings
from app.services import installations
from app.services.installations import MODULE_ID

logger = logging.getLogger(__name__)

MODULE_NAME = "notifications"
# None: no throttling (bursts of per-parcel upserts must not be dropped).
ALERT_THROTTLING = None


def build_registrar() -> SubscriptionRegistrar | None:
    settings = get_settings()
    secret = os.getenv("INTERNAL_SERVICE_SECRET", "") or settings.internal_service_secret
    if not secret:
        logger.error(
            "INTERNAL_SERVICE_SECRET not set — subscriptions NOT registered; "
            "/internal/notify receives nothing"
        )
        return None
    return SubscriptionRegistrar(
        orion_url=settings.orion_ld_url,
        notification_url=(
            f"http://notifications-api-service:8000{settings.api_prefix}/internal/notify"
        ),
        subscriptions=[
            {"type": "Alert", "watched_attributes": ["status"], "throttling": ALERT_THROTTLING},
        ],
        module_name=MODULE_NAME,
        context_url=settings.context_url,
        # The registrar owns the receiver auth header: the master secret (legacy) or,
        # with NKZ_NOTIFY_DERIVED_TOKENS on, a token bound to the tenant and this
        # receiver so the broker never stores the master.
        internal_secret=secret,
        derived_tokens=derived_tokens_from_env(),
    )


_registrar: SubscriptionRegistrar | None = None


def get_registrar() -> SubscriptionRegistrar | None:
    """One registrar per process: its lock serializes the heal passes."""
    global _registrar
    if _registrar is None:
        _registrar = build_registrar()
    return _registrar


async def reconcile_once(registrar: SubscriptionRegistrar | None = None) -> dict | None:
    """Una pasada de reconciliación. Nunca lanza; None sin registrador."""
    registrar = registrar or get_registrar()
    if registrar is None:
        return None
    result = await registrar.reconcile_installations(
        MODULE_ID, internal_secret=installations.internal_secret()
    )
    if "skipped" in result:
        logger.warning("Subscription reconcile skipped: %s", result.get("reason"))
        return result
    ensured, removed = result["ensured"], result["removed"]
    logger.info(
        "Subscriptions reconciled: created=%d converged=%d skipped=%d removed=%d errors=%d",
        ensured["created"],
        ensured.get("converged", 0),
        ensured.get("skipped", 0),
        removed["removed"],
        len(ensured["errors"]) + len(removed["errors"]),
    )
    for error in ensured["errors"] + removed["errors"]:
        logger.warning("Subscription reconcile error: %s", error)
    return result


async def run_subscription_reconciler(interval_minutes: int = 60) -> None:
    """Reconcilia ahora y luego cada `interval_minutes`. Nunca lanza."""
    registrar = get_registrar()
    if registrar is None:
        return
    try:
        await reconcile_once(registrar)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("Initial subscription reconcile failed: %s", exc)
    await registrar.periodic_reconcile(
        MODULE_ID, interval_minutes, internal_secret=installations.internal_secret()
    )
