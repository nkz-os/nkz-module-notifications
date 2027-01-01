"""notifications acts only where its installation is enabled, and an outage never sends a guess.

Synthetic tenants only. The autouse fixture in conftest says "enabled everywhere"; these tests put the
real rule back (or a precise fake of it) where they need it.
"""

import asyncio
import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nkz_platform_sdk.installations import InstalledTenantsUnavailable

from app.api import internal
from app.digest import sender
from app.digest.weekly import schedule
from app.services import installations, subscriptions

# Taken at import, before the autouse fixture replaces them.
REAL_LOOKUP = installations.lookup
REAL_ENABLED_TENANTS = installations.enabled_tenants
REAL_IS_ENABLED = installations.is_enabled

ON, OFF = "tenant-on", "tenant-off"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def real_rule(monkeypatch):
    """The real lookup / enabled_tenants / is_enabled over a fake entity-manager answer."""
    monkeypatch.setattr(installations, "lookup", REAL_LOOKUP)
    monkeypatch.setattr(installations, "enabled_tenants", REAL_ENABLED_TENANTS)
    monkeypatch.setattr(installations, "is_enabled", REAL_IS_ENABLED)
    installations._reset_for_tests()
    answers: list = []

    def fetch():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return frozenset(answer)

    fake = MagicMock(side_effect=fetch)
    monkeypatch.setattr(installations, "_fetch_enabled", fake)
    fake.answers = answers
    return fake


def _down():
    return InstalledTenantsUnavailable("notifications: ConnectError")


# ---- the rule ----

def test_a_fresh_answer_is_reused_and_an_old_one_asked_again(real_rule):
    clock = Clock()
    real_rule.answers.extend([{ON}, {ON, OFF}])
    assert installations.enabled_tenants(clock=clock) == {ON}
    clock.t += 59
    assert installations.enabled_tenants(clock=clock) == {ON}
    assert real_rule.call_count == 1
    clock.t += 2
    assert installations.enabled_tenants(clock=clock) == {ON, OFF}
    assert real_rule.call_count == 2


def test_an_answer_exactly_60_s_old_is_asked_again(real_rule):
    clock = Clock()
    real_rule.answers.extend([{ON}, {ON, OFF}])
    installations.enabled_tenants(clock=clock)
    clock.t += installations.FRESH_S
    assert installations.enabled_tenants(clock=clock) == {ON, OFF}


def test_a_stale_answer_exactly_15_minutes_old_is_not_used(real_rule):
    clock = Clock()
    real_rule.answers.extend([{ON}, _down()])
    installations.enabled_tenants(clock=clock)
    clock.t += installations.STALE_OK_S
    with pytest.raises(installations.InstallationsUnknown):
        installations.enabled_tenants(clock=clock)


def test_a_stale_answer_never_proves_not_enabled(real_rule):
    clock = Clock()
    real_rule.answers.extend([{ON}, _down()])
    installations.enabled_tenants(clock=clock)
    clock.t += 5 * 60
    with pytest.raises(installations.InstallationsUnknown):
        installations.is_enabled(OFF, clock=clock)  # maybe enabled since: neither sent nor dropped


def test_after_a_failure_the_platform_is_not_asked_again_for_30_s(real_rule):
    clock = Clock()
    real_rule.answers.extend([{ON}, _down(), {ON, OFF}])
    installations.enabled_tenants(clock=clock)
    clock.t += 120
    assert installations.enabled_tenants(clock=clock) == {ON}  # stale
    clock.t += 10
    assert installations.enabled_tenants(clock=clock) == {ON}  # still stale, not asked
    assert real_rule.call_count == 2
    clock.t += installations.RETRY_AFTER_FAILURE_S
    assert installations.enabled_tenants(clock=clock) == {ON, OFF}
    assert real_rule.call_count == 3


def test_any_failure_to_ask_is_unknown_not_a_crash(real_rule):
    real_rule.answers.append(RuntimeError("unexpected"))
    with pytest.raises(installations.InstallationsUnknown):
        installations.enabled_tenants(clock=Clock())


def test_outage_uses_the_last_good_answer_up_to_15_minutes(real_rule, caplog):
    clock = Clock()
    real_rule.answers.extend([{ON}, _down()])
    installations.enabled_tenants(clock=clock)
    clock.t += 14 * 60
    with caplog.at_level(logging.WARNING):
        assert installations.is_enabled(ON, clock=clock) is True
    assert "using the answer from" in caplog.text


def test_outage_without_a_recent_good_answer_sends_nothing(real_rule, caplog):
    clock = Clock()
    real_rule.answers.extend([{ON}, _down()])
    installations.enabled_tenants(clock=clock)
    clock.t += 15 * 60 + 1
    with caplog.at_level(logging.ERROR), pytest.raises(installations.InstallationsUnknown):
        installations.is_enabled(ON, clock=clock)
    assert "sending nothing" in caplog.text


def test_outage_before_any_answer_sends_nothing(real_rule):
    real_rule.answers.append(_down())
    with pytest.raises(installations.InstallationsUnknown):
        installations.enabled_tenants(clock=Clock())


def test_not_enabled_is_false(real_rule):
    real_rule.answers.append({ON})
    assert installations.is_enabled(OFF, clock=Clock()) is False


def test_the_answer_comes_from_entity_manager(monkeypatch):
    installations._reset_for_tests()
    got = MagicMock(enabled=(ON,), disabled=(OFF,), not_installed=())
    fake = AsyncMock(return_value=got)
    monkeypatch.setattr(installations, "installed_tenants", fake)
    assert installations._fetch_enabled() == {ON}
    assert fake.await_args.args == ("notifications",)


# ---- alerts from the broker ----

def _alert():
    return {"id": "urn:ngsi-ld:Alert:a1", "type": "Alert"}


def _deliver(tenant, monkeypatch, enabled):
    monkeypatch.setattr(installations, "is_enabled", enabled)
    with patch.object(internal, "get_conn", return_value=MagicMock()), \
         patch.object(internal, "_parcel_name", return_value=""), \
         patch("app.dispatcher.router.handle_alert", return_value="sent") as handle:
        internal._process_alert_background(tenant, _alert())
    return handle


def test_alert_for_an_enabled_tenant_is_delivered(monkeypatch):
    handle = _deliver(ON, monkeypatch, lambda t, **_: t == ON)
    handle.assert_called_once()
    assert handle.call_args.args[0] == ON


def test_alert_for_a_tenant_without_the_module_is_dropped(monkeypatch):
    handle = _deliver(OFF, monkeypatch, lambda t, **_: t == ON)
    handle.assert_not_called()


def test_alert_is_not_sent_when_installations_are_unknown(monkeypatch, caplog):
    def unknown(t, **_):
        raise installations.InstallationsUnknown("down")

    with caplog.at_level(logging.ERROR):
        handle = _deliver(ON, monkeypatch, unknown)
    handle.assert_not_called()
    assert "NOT sent" in caplog.text


# ---- weekly report ----

MONDAY_10 = datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc)


def test_weekly_pass_visits_only_enabled_tenants(monkeypatch):
    seen = []
    monkeypatch.setattr(schedule.installations, "enabled_tenants", lambda: frozenset({ON}))
    monkeypatch.setattr(schedule, "run_tenant", lambda t, now: seen.append(t) or {"action": "NOTHING"})
    monkeypatch.setattr(schedule.get_settings(), "weekly_report_enabled", True)
    schedule.run_once(MONDAY_10)
    assert seen == [ON]


def test_weekly_pass_is_postponed_when_installations_are_unknown(monkeypatch):
    def unknown():
        raise installations.InstallationsUnknown("down")

    seen = []
    monkeypatch.setattr(schedule.installations, "enabled_tenants", unknown)
    monkeypatch.setattr(schedule, "run_tenant", lambda t, now: seen.append(t))
    monkeypatch.setattr(schedule.get_settings(), "weekly_report_enabled", True)
    assert schedule.run_once(MONDAY_10) == {"postponed": "installations_unknown"}
    assert seen == []  # nothing built, sent, or marked delivered / missed


# ---- daily digest ----

ITEM = [{"alert_type": "x", "alert_name": "X", "severity": "high", "parcel_name": "F1"}]


def _updates(cur):
    return [c.args for c in cur.execute.call_args_list if "UPDATE" in str(c.args[0])]


def _digest(monkeypatch, tenants, items_fetched, answer):
    """Queue holds `tenants`; `items_fetched` are the item lists read, in order, for the ones visited."""
    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchall.side_effect = [[{"tenant_id": t} for t in tenants]] + items_fetched
    monkeypatch.setattr(sender, "get_conn", lambda: conn)
    monkeypatch.setattr(sender.installations, "lookup", answer)
    dispatcher = MagicMock()
    dispatcher.dispatch_digest.return_value = [{"status": "sent"}]
    monkeypatch.setattr("app.dispatcher.NotificationDispatcher", lambda: dispatcher)
    return cur, dispatcher


def test_digest_sends_where_enabled_and_discards_elsewhere(monkeypatch):
    fresh = lambda: installations.Answer(frozenset({ON}), stale=False)  # noqa: E731
    cur, dispatcher = _digest(monkeypatch, [OFF, ON], [ITEM], fresh)
    assert sender.send_digest_once() == {"tenants": 1, "sent": 1}
    assert [c.args[0] for c in dispatcher.dispatch_digest.call_args_list] == [ON]
    # OFF's pending items are marked without being sent; ON's are marked after a real send
    assert [u[1] for u in _updates(cur)] == [(OFF,), (ON,)]


def test_digest_keeps_items_of_tenants_missing_from_a_stale_answer(monkeypatch):
    stale = lambda: installations.Answer(frozenset({ON}), stale=True)  # noqa: E731
    cur, dispatcher = _digest(monkeypatch, [OFF, ON], [ITEM], stale)
    sender.send_digest_once()
    assert [c.args[0] for c in dispatcher.dispatch_digest.call_args_list] == [ON]
    assert [u[1] for u in _updates(cur)] == [(ON,)]  # OFF untouched: maybe enabled since


def test_a_failed_discard_does_not_stop_the_pass(monkeypatch):
    fresh = lambda: installations.Answer(frozenset({ON}), stale=False)  # noqa: E731
    cur, dispatcher = _digest(monkeypatch, [OFF, ON], [ITEM], fresh)
    real_mark = sender._mark_sent

    def mark(tenant_id):
        if tenant_id == OFF:
            raise RuntimeError("db hiccup")
        real_mark(tenant_id)

    monkeypatch.setattr(sender, "_mark_sent", mark)
    assert sender.send_digest_once() == {"tenants": 1, "sent": 1}
    assert [c.args[0] for c in dispatcher.dispatch_digest.call_args_list] == [ON]


def test_digest_is_postponed_when_installations_are_unknown(monkeypatch):
    def unknown():
        raise installations.InstallationsUnknown("down")

    cur, dispatcher = _digest(monkeypatch, [ON], [ITEM], unknown)
    assert sender.send_digest_once() == {"postponed": "installations_unknown"}
    dispatcher.dispatch_digest.assert_not_called()
    assert _updates(cur) == []  # nothing marked: the items go out in the retry


def test_a_postponed_digest_is_retried_in_15_minutes(monkeypatch):
    waits = []

    async def fake_sleep(s):
        waits.append(s)
        raise asyncio.CancelledError

    monkeypatch.setattr(sender, "send_digest_once", lambda: {"postponed": "installations_unknown"})
    monkeypatch.setattr(sender.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sender.run_digest_sender(interval_hours=24))
    assert waits == [sender.POSTPONED_RETRY_S] == [900]


# ---- subscriptions ----

def test_subscriptions_follow_the_installations():
    registrar = MagicMock()
    registrar.reconcile_installations = AsyncMock(return_value={
        "ensured": {"created": 1, "errors": []}, "removed": {"removed": 1, "errors": []},
    })
    asyncio.run(subscriptions.reconcile_once(registrar))
    registrar.reconcile_installations.assert_awaited_once_with("notifications", internal_secret="dummy-secret")
    registrar.ensure_all.assert_not_called()  # never a bare "every active tenant" pass


def test_reconcile_touches_nothing_when_the_platform_does_not_answer():
    registrar = MagicMock()
    registrar.reconcile_installations = AsyncMock(return_value={"skipped": "unavailable", "reason": "down"})
    result = asyncio.run(subscriptions.reconcile_once(registrar))
    assert result["skipped"] == "unavailable"
    registrar.ensure_all.assert_not_called()
    registrar.remove_all.assert_not_called()
