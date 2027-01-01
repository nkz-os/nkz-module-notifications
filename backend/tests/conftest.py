import os

# Set dummy environment variables to bypass lifespan fail-fast checks in tests
os.environ["POSTGRES_URL"] = "postgresql://postgres:postgres@localhost:5432/dummy"
os.environ["INTERNAL_SERVICE_SECRET"] = "dummy-secret"

import pytest


class _EveryTenant(frozenset):
    """Stands for 'enabled everywhere' in tests that are not about the installation rule.

    Membership is always true. Listing it is refused: a pass over "every enabled tenant" under this
    fixture would visit none and pass vacuously, so such a test must set its own tenant list.
    """

    def __contains__(self, item) -> bool:  # noqa: D105
        return True

    def __bool__(self) -> bool:  # noqa: D105
        return True

    def __iter__(self):  # noqa: D105
        raise AssertionError("set an explicit enabled-tenant list in this test")


class _EveryAnswer:
    """A fresh answer that says "enabled" for every organisation."""

    tenants = _EveryTenant()
    stale = False

    def has(self, tenant_id) -> bool:
        return True


@pytest.fixture(autouse=True)
def _notifications_enabled_everywhere(monkeypatch):
    """Existing tests predate the rule; tests of the rule itself override these patches."""
    from app.services import installations

    installations._reset_for_tests()
    monkeypatch.setattr(installations, "lookup", lambda **_: _EveryAnswer())
    monkeypatch.setattr(installations, "enabled_tenants", lambda **_: _EveryTenant())
    monkeypatch.setattr(installations, "is_enabled", lambda tenant_id, **_: True)

    async def _no_refresher():
        return None

    monkeypatch.setattr(installations, "run_refresher", _no_refresher)
    yield
    installations._reset_for_tests()
