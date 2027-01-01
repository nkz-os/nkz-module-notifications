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

    def __iter__(self):  # noqa: D105
        raise AssertionError("set an explicit enabled-tenant list in this test")


@pytest.fixture(autouse=True)
def _notifications_enabled_everywhere(monkeypatch):
    """Existing tests predate the rule; tests of the rule itself override these patches."""
    from app.services import installations

    installations._reset_for_tests()
    monkeypatch.setattr(installations, "lookup", lambda **_: installations.Answer(_EveryTenant(), stale=False))
    monkeypatch.setattr(installations, "enabled_tenants", lambda **_: _EveryTenant())
    monkeypatch.setattr(installations, "is_enabled", lambda tenant_id, **_: True)
    yield
    installations._reset_for_tests()
