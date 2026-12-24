"""A booking is written only on a real yes, and a slot hold that ran out is never used against another patient."""
from datetime import datetime, timedelta, timezone

import pytest

from src.control.agents.consent import patient_agreed

# The fakes and fixtures of the agent tests: a scripted database and a clinic with three open slots.
from test_agent import (  # noqa: F401  (calls is a fixture)
    FakeDb, calls, box, call, held_state, make_slot, next_turn_state, run, verified_state,
)


# ── The yes/no check on its own ───────────────────────────────────────────────

@pytest.mark.parametrize("message,quote,action", [
    ("yes", "yes", "book"),
    ("Yes, please.", "Yes, please", "book"),
    ("yes please book it", "yes", "book"),
    ("Yeah go ahead", "go ahead", "book"),
    ("ok sure", "ok", "reschedule"),
    ("Yes cancel it", "yes", "cancel"),
    ("No problem, yes go ahead", "yes go ahead", "book"),
    ("sounds good, please do it", "please do it", "book"),
    ("Absolutely", "absolutely", "book"),
])
def test_clear_yes_answers_are_accepted(message, quote, action):
    assert patient_agreed(message, quote, action) is None


@pytest.mark.parametrize("message,quote,action", [
    ("I do not want to book it", "book", "book"),             # the model quotes a word from a refusal
    ("no", "no", "book"),
    ("No, don't cancel it", "cancel it", "cancel"),
    ("yes but make it later", "yes", "book"),
    ("Yes, but can I have a different doctor", "yes", "book"),
    ("sure, wait a moment", "sure", "book"),
    ("should I book it?", "book it", "book"),                  # a question is not consent
    ("maybe", "maybe", "book"),
    ("yes cancel that instead", "yes", "book"),                # agrees, then asks for another action
    ("yes keep it", "yes", "cancel"),
    ("hmm let me think", "think", "book"),                     # the quoted words are not a yes
    ("", "yes", "book"),
])
def test_anything_unclear_is_not_consent(message, quote, action):
    assert patient_agreed(message, quote, action) is not None


# ── In the toolbox ────────────────────────────────────────────────────────────

def test_a_quote_taken_from_a_refusal_does_not_book(calls):
    state = next_turn_state(message="I don't want to book it")
    result = call(box(state), "book_appointment", consent_quote="book it")
    assert result["status"] == "consent_unclear" and not calls.booked
    assert state["target_slot_id"] is not None          # the hold is kept so the patient can still say yes


def test_a_hesitant_yes_is_asked_again_instead_of_booked(calls):
    state = next_turn_state(message="yes but can it be earlier")
    assert call(box(state), "book_appointment", consent_quote="yes")["status"] == "consent_unclear"
    assert not calls.booked


def test_a_cancellation_needs_a_clear_yes_too(calls):
    calls.active = {**make_slot(9, hours_ahead=96), "appointment_id": "appt-1", "status": "booked"}
    state = verified_state()
    state["pending_confirmation"] = {"action": "cancel", "appointment_id": "appt-1"}
    state["active_appointment_id"] = "appt-1"
    state["active_appointment_details"] = calls.active
    state["latest_user_speech"] = "no, keep my appointment"
    assert call(box(state), "cancel_appointment", consent_quote="keep my appointment")["status"] == "consent_unclear"
    assert not calls.cancelled


# ── Holds that ran out ────────────────────────────────────────────────────────

def _past(minutes=1):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _future(minutes=3):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def test_holding_a_slot_records_when_the_hold_runs_out(calls):
    state = verified_state()
    toolbox = box(state)
    call(toolbox, "search_slots", specialty="Cardiology")
    assert call(toolbox, "hold_slot", slot_id="slot-1")["status"] == "held"
    expires = datetime.fromisoformat(state["hold_expires_at"])
    assert timedelta(minutes=3) < expires - datetime.now(timezone.utc) < timedelta(minutes=5)


def test_an_expired_hold_is_taken_again_before_booking_if_nobody_else_has_it(calls):
    state = next_turn_state(message="yes please", hold_expires_at=_past())
    result = call(box(state), "book_appointment", consent_quote="yes")
    assert result["status"] == "booked" and calls.booked
    assert calls.reserved == ["slot-1"]                  # re-reserved just before writing


def test_an_expired_hold_that_someone_else_took_is_reported_and_nothing_is_booked(calls):
    calls.taken.add("slot-1")
    state = next_turn_state(message="yes please", hold_expires_at=_past())
    result = call(box(state), "book_appointment", consent_quote="yes")
    assert result["status"] == "slot_unavailable" and not calls.booked
    assert state["target_slot_id"] is None and state["pending_confirmation"] is None


def test_a_hold_that_is_still_valid_is_not_re_reserved(calls):
    state = next_turn_state(message="yes please", hold_expires_at=_future())
    assert call(box(state), "book_appointment", consent_quote="yes")["status"] == "booked"
    assert calls.reserved == []


def test_giving_up_an_expired_hold_does_not_free_a_slot_that_may_be_someone_elses(calls):
    state = held_state(hold_expires_at=_past())
    assert call(box(state), "release_hold")["status"] == "released"
    assert calls.released == [] and state["target_slot_id"] is None


def test_giving_up_a_live_hold_frees_the_slot(calls):
    state = held_state(hold_expires_at=_future())
    call(box(state), "release_hold")
    assert calls.released == ["slot-1"]


def test_holding_the_same_slot_again_after_it_expired_reserves_it_afresh(calls):
    state = held_state(hold_expires_at=_past())
    state["offered_slots"] = [make_slot(1)]
    result = call(box(state), "hold_slot", slot_id="slot-1")
    assert result["status"] == "held" and not result.get("already_held")
    assert calls.reserved == ["slot-1"] and datetime.fromisoformat(state["hold_expires_at"]) > datetime.now(timezone.utc)


# ── Two messages at once ──────────────────────────────────────────────────────

def test_turns_of_one_conversation_run_one_at_a_time_but_other_conversations_are_not_held_up(monkeypatch):
    import asyncio

    from src.core.services import conversation_turn_service as turn_module
    from src.core.services.conversation_turn_service import ConversationTurnService

    running = {"c1": 0, "all": 0}
    peak = {"c1": 0, "all": 0}

    async def fake_turn(self, db, *, conversation_id, **kwargs):
        running["all"] += 1
        peak["all"] = max(peak["all"], running["all"])
        if conversation_id == "c1":
            running["c1"] += 1
            peak["c1"] = max(peak["c1"], running["c1"])
        await asyncio.sleep(0.02)
        if conversation_id == "c1":
            running["c1"] -= 1
        running["all"] -= 1
        return conversation_id

    monkeypatch.setattr(ConversationTurnService, "_run_turn", fake_turn)
    service = ConversationTurnService()

    async def go():
        return await asyncio.gather(
            service.run_turn(None, conversation_id="c1"), service.run_turn(None, conversation_id="c1"),
            service.run_turn(None, conversation_id="c1"), service.run_turn(None, conversation_id="c2"),
        )

    assert run(go()) == ["c1", "c1", "c1", "c2"]
    assert peak["c1"] == 1          # never two turns of the same conversation together
    assert peak["all"] == 2         # but a different conversation ran alongside
    assert turn_module._turn_locks == {}     # nothing is left behind
