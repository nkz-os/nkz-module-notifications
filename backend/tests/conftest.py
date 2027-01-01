import os

# Set dummy environment variables to bypass lifespan fail-fast checks in tests
os.environ["POSTGRES_URL"] = "postgresql://postgres:postgres@localhost:5432/dummy"
os.environ["INTERNAL_SERVICE_SECRET"] = "dummy-secret"

import pytest


class _EveryTenant(frozenset):
    """Stands for 'enabled everywhere' in tests that are not about the installation rule."""

    def __contains__(self, item) -> bool:  # noqa: D105
        return True


@pytest.fixture(autouse=True)
def _notifications_enabled_everywhere(monkeypatch):
    """Existing tests predate the rule; tests of the rule itself override these patches."""
    from app.services import installations

    installations._reset_for_tests()
    monkeypatch.setattr(installations, "enabled_tenants", lambda **_: _EveryTenant())
    monkeypatch.setattr(installations, "is_enabled", lambda tenant_id, **_: True)
    yield
    installations._reset_for_tests()
