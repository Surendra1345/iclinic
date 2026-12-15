"""
Optional demo data for screenshots and walkthroughs. Run it with:

    uv run python -m src.data.seed --demo

It adds, on top of the normal seed:
  * six sample appointments across all four branches over the next two weeks, one of which is
    rescheduled and one cancelled afterwards,
  * the conversation behind each of them (transcript, state timeline and step log),
  * three more chats: a clinic-information question, a booking the patient left unfinished, and a
    request that was handed over to the front desk.

Every booking, reschedule and cancellation goes through AppointmentService, so the one-active-appointment
rule, the 24-hour cutoff, slot locking and the audit rows (appointment_reschedules, appointment_cancellations)
all apply exactly as they do for a real patient. Only the transcripts are written directly.

The step is idempotent: each conversation carries a `demo_key` in collected_details, and a scenario whose
key already exists is skipped. Nothing is sent to anyone: the confirmation rows are marked as demo data.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
import uuid

from sqlalchemy import select, update

from src.config.settings import settings
from src.constants.enums import (
    ChannelType,
    ConfirmationStatusType,
    ConversationState,
    NotificationChannel,
    NotificationStatus,
    OutcomeType,
    SlotStatus,
)
from src.core.exceptions import AppointmentServiceError
from src.core.services.appointment_service import AppointmentService
from src.data.clients.postgres import AsyncSessionLocal
from src.data.models.postgres.appointment import Appointment
from src.data.models.postgres.appointment_type import AppointmentType
from src.data.models.postgres.conversation import Conversation
from src.data.models.postgres.notification import Notification
from src.data.models.postgres.patient import Patient
from src.data.models.postgres.provider import Provider
from src.data.models.postgres.slot import Slot
from src.utils.pii import redact_pii

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
SEED_BY = "data_loader"
SESSION_WINDOWS = [(time(9, 0), time(12, 0)), (time(14, 0), time(17, 0))]
SLOT_MINUTES = 30


@dataclass(frozen=True)
class Booking:
    key: str
    patient: str
    doctor: str
    day: int                # days from today
    at: str                 # clinic time, HH:MM
    visit_type: str
    channel: ChannelType
    reason: str
    started_hours_ago: int  # when the conversation took place


@dataclass(frozen=True)
class Change:
    key: str                # same key as the booking it changes
    kind: str               # "reschedule" or "cancel"
    day: int = 0            # reschedule only: new day, days from today
    at: str = ""            # reschedule only: new time
    reason: str = ""
    started_hours_ago: int = 0


BOOKINGS = [
    Booking("aarav", "Aarav Menon", "Dr. Rajesh Kannan", 3, "10:00", "Specialist Consultation",
            ChannelType.CHAT, "Palpitations when climbing stairs", 52),
    Booking("diya", "Diya Kapoor", "Dr. Priya Nair", 4, "14:30", "General Consultation",
            ChannelType.VOICE, "Skin rash that has lasted two weeks", 40),
    Booking("rohan", "Rohan Iyer", "Dr. Suresh Chandran", 6, "09:30", "Follow-up Consultation",
            ChannelType.OUTBOUND_CALL, "Follow-up on knee pain after physiotherapy", 30),
    Booking("meera", "Meera Nair", "Dr. Divya Rangarajan", 8, "11:00", "General Consultation",
            ChannelType.CHAT, "Routine check-up for my daughter", 28),
    Booking("kabir", "Kabir Malhotra", "Dr. Vivek Sharma", 5, "10:30", "Specialist Consultation",
            ChannelType.CHAT, "Blocked nose and ear pressure", 26),
    Booking("ishita", "Ishita Bose", "Dr. Lakshmi Narayanan", 12, "16:00", "Preventive Health Check",
            ChannelType.CHAT, "Annual health check", 10),
]

CHANGES = [
    Change("meera", "reschedule", day=10, at="15:00", reason="Clash with a school event", started_hours_ago=14),
    Change("kabir", "cancel", reason="Symptoms have cleared up", started_hours_ago=6),
]

CLINIC_NAME = settings.CLINIC_NAME


# ── time and text helpers ─────────────────────────────────────────────────────

def _today() -> date:
    return datetime.now(IST).date()


def _slot_start(day_offset: int, hhmm: str) -> datetime:
    hour, minute = (int(part) for part in hhmm.split(":"))
    return datetime.combine(_today() + timedelta(days=day_offset), time(hour, minute), tzinfo=IST)


def _spoken(moment: datetime) -> str:
    return moment.strftime("%I:%M %p").lstrip("0")


def _when(moment: datetime) -> str:
    return f"{moment.strftime('%A, %d %B')} at {_spoken(moment)}"


def _neighbour_times(moment: datetime) -> str:
    """Up to three consecutive slot times around the chosen one, for the 'here are the open times' message."""
    day_starts = []
    for window_start, window_end in SESSION_WINDOWS:
        current = datetime.combine(moment.date(), window_start, tzinfo=IST)
        end = datetime.combine(moment.date(), window_end, tzinfo=IST)
        while current + timedelta(minutes=SLOT_MINUTES) <= end:
            day_starts.append(current)
            current += timedelta(minutes=SLOT_MINUTES)
    index = day_starts.index(moment)
    chosen = day_starts[max(0, min(index - 1, len(day_starts) - 3)):][:3]
    return ", ".join(_spoken(item) for item in chosen)


def _utc_iso(moment: datetime) -> str:
    """The app stores message times as naive UTC ISO strings; do the same so the dashboard reads them alike."""
    return moment.astimezone(timezone.utc).replace(tzinfo=None).isoformat()


# ── transcript building ───────────────────────────────────────────────────────

Turn = tuple[str, str, dict[str, Any]]   # (role, text, step info for agent turns)


def _agent(text: str, intent: str, state: Optional[ConversationState], **flags: Any) -> Turn:
    return ("agent", text, {"intent": intent, "state": state, **flags})


def _patient(text: str) -> Turn:
    return ("patient", text, {})


def _render_conversation(
    turns: list[Turn], *, channel: ChannelType, started_at: datetime, patient_name: Optional[str],
) -> tuple[list[dict], list[dict], list[dict], datetime]:
    """Turns -> (messages, step_logs, state_history, time of the last message)."""
    messages: list[dict] = []
    step_logs: list[dict] = []
    state_history: list[dict] = []
    clock = started_at
    previous_state: Optional[ConversationState] = ConversationState.STARTED
    last_patient_text = ""
    for role, text, info in turns:
        clock += timedelta(seconds=28 if role == "patient" else 3)
        messages.append({"role": role, "content": text, "at": _utc_iso(clock)})
        if role == "patient":
            last_patient_text = text
            continue
        state = info.get("state")
        if state is not None and state != previous_state:
            state_history.append({"state": state.value, "at": clock.astimezone(timezone.utc).isoformat()})
            previous_state = state
        step_logs.append({
            "input": redact_pii(last_patient_text, patient_name)[:300],
            "output": text[:300],
            "result": "warning" if info.get("handoff") else "success",
            "at": clock.astimezone(timezone.utc).isoformat(),
            "channel": channel.value,
            "intent": info.get("intent"),
            "state": state.value if state else None,
            "waiting_for": info.get("waiting_for", []),
            "slot_held": bool(info.get("held")),
            "slots_offered": info.get("offered", 0),
            "verified": bool(info.get("verified")),
            "booking_confirmed": bool(info.get("confirmed")),
            "handoff": bool(info.get("handoff")),
            "elapsed_ms": 1400 + (len(text) % 9) * 170,
            "error_stage": None,
        })
    return messages, step_logs, state_history, clock


def _opening(channel: ChannelType, patient: Patient, intent_text: str) -> list[Turn]:
    """First lines of a conversation. A phone call starts with the assistant, a chat with the patient."""
    if channel == ChannelType.OUTBOUND_CALL:
        return [
            _agent(f"Hello, this is {settings.AGENT_NAME} from {CLINIC_NAME}. I am calling about your enquiry for an "
                   "appointment. Could I speak with the patient, please?", "greet", ConversationState.IDENTIFYING_PATIENT),
            _patient("Yes, this is me."),
            _agent("Thank you. For your privacy, could you tell me your full name and date of birth?",
                   "identity", ConversationState.IDENTIFYING_PATIENT, waiting_for=["identity_verification"]),
            _patient(f"{patient.full_name}, {patient.date_of_birth.strftime('%d %B %Y').lstrip('0')}."),
            _agent(f"Thank you, {patient.full_name.split()[0]}. You said you would like to {intent_text}. "
                   "Which branch or doctor would you prefer?", "book", ConversationState.COLLECTING_DETAILS, verified=True),
        ]
    return [
        _patient(f"Hi, I would like to {intent_text}."),
        _agent("I can help with that. May I have your full name and date of birth, please?",
               "identity", ConversationState.IDENTIFYING_PATIENT, waiting_for=["identity_verification"]),
        _patient(f"{patient.full_name}, {patient.date_of_birth.strftime('%d %B %Y').lstrip('0')}."),
        _agent(f"Thank you, {patient.full_name.split()[0]}. Which branch, doctor or day would you like?",
               "book", ConversationState.COLLECTING_DETAILS, verified=True),
    ]


def _booking_turns(spec: Booking, patient: Patient, provider: Provider, branch: str, start: datetime) -> list[Turn]:
    specialty = (provider.specialty or "doctor").lower()
    first = patient.full_name.split()[0]
    turns = _opening(spec.channel, patient, f"book an appointment with a {specialty}")
    turns += [
        _patient(f"{branch.removesuffix(' Branch')}, {start.strftime('%A')} please."),
        _agent(f"These times are open with {provider.full_name} on {start.strftime('%A, %d %B')}: "
               f"{_neighbour_times(start)}. Which one suits you?", "book", ConversationState.SUGGESTING_SLOTS,
               verified=True, offered=3),
        _patient(_spoken(start)),
        _agent(f"I have held {_spoken(start)} with {provider.full_name} for you. "
               "What is the reason for your visit?", "book", ConversationState.SLOT_RESERVED,
               verified=True, held=True, waiting_for=["appointment_type"]),
        _patient(spec.reason + "."),
        _agent(f"Just to confirm: a {spec.visit_type} with {provider.full_name} at our {branch} on "
               f"{_when(start)}. Shall I book it?", "book", ConversationState.RECONFIRMING,
               verified=True, held=True),
        _patient("Yes, please."),
        _agent(f"Your appointment with {provider.full_name} at our {branch} on {_when(start)} has been booked, {first}! "
               f"I am sending a confirmation to your email ({patient.email}).", "book", ConversationState.BOOKED,
               verified=True, confirmed=True),
    ]
    return turns


def _reschedule_turns(patient: Patient, provider: Provider, branch: str, old: datetime, new: datetime,
                      reason: str) -> list[Turn]:
    first = patient.full_name.split()[0]
    return [
        _patient("Hello, I need to reschedule my appointment."),
        _agent("I can help with that. May I have your full name and date of birth, please?",
               "identity", ConversationState.IDENTIFYING_PATIENT, waiting_for=["identity_verification"]),
        _patient(f"{patient.full_name}, {patient.date_of_birth.strftime('%d %B %Y').lstrip('0')}."),
        _agent(f"Thank you, {first}. I found your appointment with {provider.full_name} at our {branch} on "
               f"{_when(old)}. What day would you prefer instead?", "reschedule",
               ConversationState.COLLECTING_DETAILS, verified=True),
        _patient(f"{new.strftime('%A')} afternoon, if possible. {reason}."),
        _agent(f"These times are open with {provider.full_name} on {new.strftime('%A, %d %B')}: "
               f"{_neighbour_times(new)}. Which one suits you?", "reschedule", ConversationState.SUGGESTING_SLOTS,
               verified=True, offered=3),
        _patient(_spoken(new)),
        _agent(f"To confirm: move your appointment from {_when(old)} to {_when(new)}. Shall I go ahead?",
               "reschedule", ConversationState.RECONFIRMING, verified=True, held=True),
        _patient("Yes, please go ahead."),
        _agent(f"Done. Your appointment with {provider.full_name} is now on {_when(new)}. "
               f"I am sending the new details to your email ({patient.email}).", "reschedule",
               ConversationState.RESCHEDULED, verified=True, confirmed=True),
    ]


def _cancel_turns(patient: Patient, provider: Provider, branch: str, old: datetime, reason: str) -> list[Turn]:
    first = patient.full_name.split()[0]
    return [
        _patient("I would like to cancel my appointment."),
        _agent("I can help with that. May I have your full name and date of birth, please?",
               "identity", ConversationState.IDENTIFYING_PATIENT, waiting_for=["identity_verification"]),
        _patient(f"{patient.full_name}, {patient.date_of_birth.strftime('%d %B %Y').lstrip('0')}."),
        _agent(f"Thank you, {first}. I found your appointment with {provider.full_name} at our {branch} on "
               f"{_when(old)}. Would you like to cancel it or move it to another day?", "cancel",
               ConversationState.COLLECTING_DETAILS, verified=True, waiting_for=["change_action_choice"]),
        _patient(f"Cancel it please. {reason}."),
        _agent(f"Just to be sure: do you want me to cancel your appointment on {_when(old)}? "
               "Please say yes to confirm.", "cancel", ConversationState.RECONFIRMING, verified=True,
               waiting_for=["cancel_confirmation"]),
        _patient("Yes."),
        _agent(f"Your appointment on {_when(old)} has been cancelled. "
               f"I am sending a confirmation to your email ({patient.email}). You are welcome to book again any time.",
               "cancel", ConversationState.CANCELLED, verified=True, confirmed=True),
    ]


# ── database helpers ──────────────────────────────────────────────────────────

async def _conversation_exists(session, demo_key: str) -> Optional[Conversation]:
    return (await session.scalars(
        select(Conversation).where(Conversation.collected_details["demo_key"].astext == demo_key).limit(1)
    )).first()


async def _find_patient(session, full_name: str) -> Optional[Patient]:
    return (await session.scalars(
        select(Patient).where(Patient.full_name == full_name).order_by(Patient.created_at).limit(1)
    )).first()


async def _provider_with_branch(session, doctor: str) -> Optional[tuple[Provider, str]]:
    provider = (await session.scalars(select(Provider).where(Provider.full_name == doctor))).first()
    if not provider:
        return None
    await session.refresh(provider, ["location"])
    return provider, provider.location.name


async def _available_slot(session, provider: Provider, start: datetime) -> Optional[Slot]:
    return (await session.scalars(
        select(Slot).where(
            Slot.provider_id == provider.id, Slot.start_time == start, Slot.status == SlotStatus.AVAILABLE
        )
    )).first()


async def _appointment_type(session, name: str) -> Optional[AppointmentType]:
    return (await session.scalars(select(AppointmentType).where(AppointmentType.name == name))).first()


def _demo_notification(appointment: Appointment, patient: Patient, sent_at: datetime, action: str) -> Notification:
    """The confirmation email row. Nothing was actually sent, and the provider response says so."""
    return Notification(
        appointment_id=appointment.id,
        channel=NotificationChannel.EMAIL,
        recipient=patient.email,
        status=NotificationStatus.SENT,
        retry_count=0,
        is_fallback=False,
        provider_response={"demo": True, "note": f"Sample {action} confirmation; no email was sent."},
        flagged_for_staff=False,
        sent_at=sent_at,
        created_by=SEED_BY,
        updated_by=SEED_BY,
    )


def _details(patient: Optional[Patient], demo_key: str, call_sid: str, **extra: Any) -> dict[str, Any]:
    details: dict[str, Any] = {"call_sid": call_sid, "demo_seed": True, "demo_key": demo_key}
    if patient:
        details.update(
            is_verified=True, patient_id=str(patient.id), patient_name=patient.full_name,
            patient_phone=patient.phone, patient_email=patient.email,
            patient_dob=patient.date_of_birth.isoformat(),
        )
    details.update(extra)
    return details


def _new_conversation(
    *, channel: ChannelType, patient: Optional[Patient], started_at: datetime, ended_at: datetime,
    state: ConversationState, outcome: Optional[OutcomeType], confirmation: ConfirmationStatusType,
    messages: list[dict], step_logs: list[dict], state_history: list[dict], details: dict[str, Any],
    handoff_reason: Optional[str] = None,
) -> Conversation:
    return Conversation(
        id=uuid.uuid4(),
        channel=channel,
        patient_id=patient.id if patient else None,
        identity_verified_at=started_at + timedelta(seconds=90) if patient else None,
        started_at=started_at,
        ended_at=ended_at if state not in (ConversationState.STARTED, ConversationState.SUGGESTING_SLOTS) else None,
        current_state=state,
        outcome=outcome,
        handoff_reason=handoff_reason,
        confirmation_status=confirmation,
        collected_details=details,
        state_history=state_history,
        messages=messages,
        step_logs=step_logs,
        created_at=started_at,
        updated_at=ended_at,
        created_by=SEED_BY,
        updated_by=SEED_BY,
    )


async def _touch(session, conversation_id: uuid.UUID, moment: datetime) -> None:
    """Pin updated_at to the end of the conversation; the dashboard sorts by it."""
    await session.execute(update(Conversation).where(Conversation.id == conversation_id).values(updated_at=moment))


# ── scenarios ─────────────────────────────────────────────────────────────────

async def _create_booking(spec: Booking) -> str:
    demo_key = f"demo:book:{spec.key}"
    async with AsyncSessionLocal() as session:
        if await _conversation_exists(session, demo_key):
            return "exists"
        patient = await _find_patient(session, spec.patient)
        found = await _provider_with_branch(session, spec.doctor)
        visit_type = await _appointment_type(session, spec.visit_type)
        if not (patient and found and visit_type):
            return "missing patient, doctor or visit type (run the normal seed first)"
        provider, branch = found
        start = _slot_start(spec.day, spec.at)
        slot = await _available_slot(session, provider, start)
        if not slot:
            return f"slot {start:%d %b %H:%M} for {spec.doctor} is not available"

        started_at = datetime.now(timezone.utc) - timedelta(hours=spec.started_hours_ago)
        turns = _booking_turns(spec, patient, provider, branch, start)
        messages, step_logs, history, last = _render_conversation(
            turns, channel=spec.channel, started_at=started_at, patient_name=patient.full_name,
        )
        history.append({"state": ConversationState.CONFIRMATION_SENT.value, "at": (last + timedelta(seconds=4)).isoformat()})
        ended_at = last + timedelta(seconds=4)
        conversation = _new_conversation(
            channel=spec.channel, patient=patient, started_at=started_at, ended_at=ended_at,
            state=ConversationState.CONFIRMATION_SENT, outcome=OutcomeType.BOOKED,
            confirmation=ConfirmationStatusType.SENT, messages=messages, step_logs=step_logs,
            state_history=history,
            details=_details(
                patient, demo_key, f"{'CA' if spec.channel == ChannelType.OUTBOUND_CALL else spec.channel.value}_demo_{spec.key}",
                intent="book", preferred_specialty=provider.specialty, preferred_doctor=provider.full_name,
                preferred_appointment_type=spec.visit_type, visit_reason=spec.reason,
                booking_confirmed=True, is_completed=True,
            ),
        )
        session.add(conversation)
        await session.flush()
        try:
            appointment = await AppointmentService(session).book_appointment_atomic(
                patient_id=patient.id, slot_id=slot.id, appointment_type_id=visit_type.id,
                conversation_id=conversation.id, channel=spec.channel, reason=spec.reason,
            )
        except AppointmentServiceError as exc:
            await session.rollback()
            return f"not booked: {exc}"
        conversation.collected_details = {**conversation.collected_details, "active_appointment_id": str(appointment.id)}
        session.add(_demo_notification(appointment, patient, ended_at, "booking"))
        await _touch(session, conversation.id, ended_at)
        await session.commit()
        return "created"


async def _change_booking(spec: Change) -> str:
    booking = next(item for item in BOOKINGS if item.key == spec.key)
    demo_key = f"demo:{spec.kind}:{spec.key}"
    async with AsyncSessionLocal() as session:
        if await _conversation_exists(session, demo_key):
            return "exists"
        booking_conversation = await _conversation_exists(session, f"demo:book:{spec.key}")
        if not booking_conversation:
            return "its booking was not created, so there is nothing to change"
        appointment = (await session.scalars(
            select(Appointment).where(Appointment.conversation_id == booking_conversation.id)
        )).first()
        patient = await _find_patient(session, booking.patient)
        found = await _provider_with_branch(session, booking.doctor)
        if not (appointment and patient and found):
            return "booking not found"
        provider, branch = found
        old_start = _slot_start(booking.day, booking.at)
        started_at = datetime.now(timezone.utc) - timedelta(hours=spec.started_hours_ago)

        new_slot = None
        new_start = None
        if spec.kind == "reschedule":
            new_start = _slot_start(spec.day, spec.at)
            new_slot = await _available_slot(session, provider, new_start)
            if not new_slot:
                return f"slot {new_start:%d %b %H:%M} for {booking.doctor} is not available"
            turns = _reschedule_turns(patient, provider, branch, old_start, new_start, spec.reason)
            final_outcome, final_state = OutcomeType.RESCHEDULED, ConversationState.RESCHEDULED
            extra = {"intent": "reschedule", "target_slot_details": {"start_time": new_start.isoformat()}}
        else:
            turns = _cancel_turns(patient, provider, branch, old_start, spec.reason)
            final_outcome, final_state = OutcomeType.CANCELLED, ConversationState.CANCELLED
            extra = {"intent": "cancel"}

        messages, step_logs, history, last = _render_conversation(
            turns, channel=ChannelType.CHAT, started_at=started_at, patient_name=patient.full_name,
        )
        ended_at = last + timedelta(seconds=4)
        history.append({"state": ConversationState.CONFIRMATION_SENT.value, "at": ended_at.isoformat()})
        conversation = _new_conversation(
            channel=ChannelType.CHAT, patient=patient, started_at=started_at, ended_at=ended_at,
            state=ConversationState.CONFIRMATION_SENT, outcome=final_outcome,
            confirmation=ConfirmationStatusType.SENT, messages=messages, step_logs=step_logs, state_history=history,
            details=_details(
                patient, demo_key, f"chat_demo_{spec.kind}_{spec.key}", booking_confirmed=True, is_completed=True,
                active_appointment_id=str(appointment.id), **extra,
            ),
        )
        session.add(conversation)
        await session.flush()
        service = AppointmentService(session)
        try:
            if spec.kind == "reschedule":
                await service.reschedule_appointment_atomic(
                    appointment_id=appointment.id, new_slot_id=new_slot.id,
                    conversation_id=conversation.id, reason=spec.reason,
                )
            else:
                await service.cancel_appointment_atomic(
                    appointment_id=appointment.id, conversation_id=conversation.id, reason=spec.reason,
                )
        except AppointmentServiceError as exc:
            await session.rollback()
            return f"not applied: {exc}"
        session.add(_demo_notification(appointment, patient, ended_at, spec.kind))
        await _touch(session, conversation.id, ended_at)
        await session.commit()
        return "created"


async def _create_chat(key: str) -> str:
    """The three chats that do not end in a booking."""
    demo_key = f"demo:chat:{key}"
    async with AsyncSessionLocal() as session:
        if await _conversation_exists(session, demo_key):
            return "exists"

        if key == "info":
            patient = None
            started_at = datetime.now(timezone.utc) - timedelta(hours=20)
            branches = ", ".join(["Anna Nagar", "T. Nagar", "Velachery", "Tambaram"])
            turns = [
                _patient("What are your clinic timings?"),
                _agent(f"{CLINIC_NAME} is open from {settings.CLINIC_HOURS_START:02d}:00 to "
                       f"{settings.CLINIC_HOURS_END:02d}:00 local time.", "faq", None),
                _patient("Which branches do you have?"),
                _agent(f"We have four branches in Chennai: {branches}. Would you like to know which doctors are at a "
                       "particular branch?", "faq", None),
                _patient("Do you have a cardiologist?"),
                _agent("Yes. Cardiology is available at Anna Nagar with Dr. Rajesh Kannan, at Velachery with "
                       "Dr. Sandeep Kumar and at Tambaram with Dr. Harish Gautham. I can help you book if you like.",
                       "faq", None),
                _patient("Thanks, I will think about it."),
                _agent("You are welcome. Is there anything else I can help you with?", "faq_response", None),
            ]
            state, outcome, handoff_reason, patient_name = ConversationState.STARTED, None, None, None
            channel, call_sid, extra = ChannelType.CHAT, "chat_demo_info", {"intent": "faq"}
        elif key == "unfinished":
            patient = await _find_patient(session, "Sana Qureshi")
            if not patient:
                return "missing patient (run the normal seed first)"
            started_at = datetime.now(timezone.utc) - timedelta(hours=8)
            target = _slot_start(7, "14:00")
            turns = _opening(ChannelType.CHAT, patient, "book a dermatology appointment") + [
                _patient("Anna Nagar, around 2 PM next week."),
                _agent(f"These afternoon times are open with Dr. Shalini Sundaram on {target.strftime('%A, %d %B')}: "
                       f"{_neighbour_times(target)}. Which one suits you?", "book", ConversationState.SUGGESTING_SLOTS,
                       verified=True, offered=3),
                _patient("Let me check my calendar and get back to you."),
                _agent("No problem. Just message me when you are ready and I will pick up from here.",
                       "faq_response", ConversationState.SUGGESTING_SLOTS, verified=True, offered=3),
            ]
            state, outcome, handoff_reason, patient_name = ConversationState.SUGGESTING_SLOTS, None, None, patient.full_name
            channel, call_sid = ChannelType.CHAT, "chat_demo_unfinished"
            extra = {"intent": "book", "preferred_specialty": "Dermatology", "preferred_location": "Anna Nagar Branch"}
        else:  # "handover"
            patient = await _find_patient(session, "Vikram Pillai")
            if not patient:
                return "missing patient (run the normal seed first)"
            started_at = datetime.now(timezone.utc) - timedelta(hours=4)
            reason = "Patient asked about an insurance claim, which the assistant cannot handle"
            turns = [
                _patient("I have a question about the insurance claim for my last visit."),
                _agent("I can only help with booking, rescheduling and cancelling appointments, and with clinic "
                       "information. Would you like me to pass your request to our front desk team?",
                       "faq_response", None),
                _patient("Yes please. Can someone call me back?"),
                _agent("Of course. May I have your full name and date of birth, so I can pass on the right details?",
                       "identity", ConversationState.IDENTIFYING_PATIENT, waiting_for=["identity_verification"]),
                _patient(f"{patient.full_name}, {patient.date_of_birth.strftime('%d %B %Y').lstrip('0')}."),
                _agent(f"Thank you, {patient.full_name.split()[0]}. I have alerted our front desk team. They will "
                       f"contact you on {patient.phone} as soon as possible.", "handoff",
                       ConversationState.HANDED_TO_FRONT_DESK, verified=True, handoff=True),
            ]
            state, outcome, handoff_reason, patient_name = (
                ConversationState.HANDED_TO_FRONT_DESK, OutcomeType.HANDED_TO_FRONT_DESK, reason, patient.full_name,
            )
            channel, call_sid = ChannelType.CHAT, "chat_demo_handover"
            extra = {
                "intent": "handoff", "handoff_required": True, "handoff_reason": reason, "handoff_completed": True,
                "frontdesk_alert_sent": True, "escalation_status": "pending",
            }

        messages, step_logs, history, last = _render_conversation(
            turns, channel=channel, started_at=started_at, patient_name=patient_name,
        )
        ended_at = last + timedelta(seconds=4)
        conversation = _new_conversation(
            channel=channel, patient=patient, started_at=started_at, ended_at=ended_at, state=state, outcome=outcome,
            confirmation=ConfirmationStatusType.PENDING, messages=messages, step_logs=step_logs, state_history=history,
            details=_details(patient, demo_key, call_sid, **extra), handoff_reason=handoff_reason,
        )
        session.add(conversation)
        await session.flush()
        await _touch(session, conversation.id, ended_at)
        await session.commit()
        return "created"


async def run_demo() -> None:
    print("\n[*] --demo: adding sample bookings and conversations (safe to repeat)...")
    results: list[tuple[str, str]] = []
    for booking in BOOKINGS:
        results.append((f"booking   {booking.patient:<15} with {booking.doctor}", await _create_booking(booking)))
    for change in CHANGES:
        person = next(item.patient for item in BOOKINGS if item.key == change.key)
        results.append((f"{change.kind:<10} {person}", await _change_booking(change)))
    for key in ("info", "unfinished", "handover"):
        results.append((f"chat       {key}", await _create_chat(key)))

    created = sum(1 for _, outcome in results if outcome == "created")
    print("\n==========================================")
    print("   iClinic Demo Data")
    print("==========================================")
    for label, outcome in results:
        print(f"[{'+' if outcome in ('created', 'exists') else '!'}] {label}: {outcome}")
    print(f"[+] Created this run: {created}; already present: {sum(1 for _, o in results if o == 'exists')}")
    print("==========================================\n")
