"""An alert reads its own parcel only, and a failed read never loses the alert."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from app.api import internal

PARCEL = "urn:ngsi-ld:AgriParcel:p1"
OTHER = "urn:ngsi-ld:AgriParcel:p2"
NAMES = {PARCEL: "North field", OTHER: "South field"}


class FakeOrion:
    calls: list = []
    down = False

    def __init__(self, tenant, **kwargs):
        self.tenant = tenant

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_entity(self, entity_id):
        FakeOrion.calls.append((self.tenant, entity_id))
        if FakeOrion.down:
            raise requests.ConnectionError("broker down")
        return {"id": entity_id, "name": {"type": "Property", "value": NAMES[entity_id]}}

    def query_entities(self, **kwargs):
        raise AssertionError("an alert must not list parcels")


@pytest.fixture
def handled(monkeypatch):
    """Runs one alert through the background step; returns what was delivered."""
    monkeypatch.setattr(FakeOrion, "calls", [])
    monkeypatch.setattr(FakeOrion, "down", False)

    def run(alert):
        with patch("nkz_platform_sdk.SyncOrionClient", FakeOrion), \
             patch.object(internal, "get_conn", return_value=MagicMock()), \
             patch("app.dispatcher.router.handle_alert", return_value="queued") as handle:
            internal._process_alert_background("tenant-a", alert)
        handle.assert_called_once()
        return handle.call_args

    return run


def _alert(**extra):
    return {"id": "urn:ngsi-ld:Alert:a1", "type": "Alert", **extra}


@pytest.mark.parametrize("parcel", [PARCEL, OTHER])
@pytest.mark.parametrize("shape", ["Relationship", "Property", "raw"])
def test_reads_only_the_parcel_of_the_alert_in_its_tenant(handled, parcel, shape):
    ref = {"Relationship": {"type": "Relationship", "object": parcel},
           "Property": {"type": "Property", "value": parcel}, "raw": parcel}[shape]

    call = handled(_alert(refEntity=ref))

    assert call.kwargs["parcel_name"] == NAMES[parcel]
    assert call.args[0] == "tenant-a"
    assert FakeOrion.calls == [("tenant-a", parcel)]


@pytest.mark.parametrize("extra", [
    {}, {"refEntity": {"type": "Property", "value": "urn:ngsi-ld:Device:d1"}}])
def test_alert_without_a_parcel_reads_nothing(handled, extra):
    assert handled(_alert(**extra)).kwargs["parcel_name"] == ""
    assert FakeOrion.calls == []


def test_broker_down_delivers_the_alert_without_the_name(handled, monkeypatch):
    monkeypatch.setattr(FakeOrion, "down", True)

    call = handled(_alert(refEntity=PARCEL))

    assert call.args[1]["id"] == "urn:ngsi-ld:Alert:a1"
    assert call.kwargs["parcel_name"] == ""
