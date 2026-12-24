"""Shared conversation-turn execution and persistence for patient channels."""
import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

# pyrefly: ignore[missing-import]
from sqlalchemy.ext.asyncio import AsyncSession

from src.control.agents.graph import get_agent_graph
from src.control.agents.state import AWAITING_HANDOFF_CONTACT, CONFIRMATION_STEPS, PERSISTED_FIELDS, build_input_state
from src.constants.enums import ConversationState, OutcomeType
from src.core.services import deferred_tasks
from src.utils.pii import redact_pii
from src.data.repositories.conversation_repository import ConversationRepository
from src.data.repositories.outbound_call_repository import OutboundCallRepository
from src.observability.metrics import (
    conversation_turn_duration_seconds,
    voice_turn_duration_seconds,
    voice_turn_total,
)

logger = logging.getLogger(__name__)

# One turn at a time per conversation. Two messages sent together (two tabs, a double tap, a late retry) would
# otherwise both start from the same saved state and could, for example, both hold a slot or answer twice.
# The lock lives in this process; with several backend processes the database constraints still prevent a double booking.
_turn_locks: dict[str, list] = {}


@asynccontextmanager
async def one_turn_at_a_time(conversation_id: Any):
    key = str(conversation_id)
    entry = _turn_locks.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _turn_locks.pop(key, None)


@dataclass(frozen=True)
class ConversationTurnResult:
    speech: str
    completed: bool
    handoff_required: bool
    state: dict[str, Any]
    error_stage: Optional[str] = None


class ConversationTurnService:
    """Runs one agent turn and persists the complete turn consistently."""

    _PERSISTED_FIELDS = PERSISTED_FIELDS

    @staticmethod
    def _conversation_state(result: dict[str, Any]) -> ConversationState | None:
        """Where the conversation stands, worked out from the agent's state after the turn."""
        if result.get("handoff_required"):
            return ConversationState.HANDED_TO_FRONT_DESK
        if result.get("booking_confirmed"):
            return {"book": ConversationState.BOOKED, "reschedule": ConversationState.RESCHEDULED,
                    "cancel": ConversationState.CANCELLED}.get(str(result.get("intent") or "").lower())
        if result.get("end_outcome") or result.get("is_completed"):
            return None   # a closing turn must not move a finished conversation back to "collecting details"
        awaiting = result.get("awaiting")
        if result.get("target_slot_id"):
            return ConversationState.RECONFIRMING if awaiting in CONFIRMATION_STEPS else ConversationState.SLOT_RESERVED
        if awaiting in CONFIRMATION_STEPS:
            return ConversationState.RECONFIRMING
        if result.get("offered_slots"):
            return ConversationState.SUGGESTING_SLOTS
        if result.get("is_verified"):
            return ConversationState.COLLECTING_DETAILS
        if result.get("verify_attempts"):
            return ConversationState.IDENTIFYING_PATIENT
        return None

    @classmethod
    def _step_log(
        cls, result: dict[str, Any], channel: str, error_stage: Optional[str], elapsed: float,
        patient_text: str = "", speech: str = "",
    ) -> dict[str, Any]:
        """One record per turn: what the patient said, what the agent decided and replied, and how it went."""
        state = cls._conversation_state(result)
        unclear = "understand" in (speech or "").lower()[:60]
        step_result = "error" if error_stage else ("warning" if (result.get("handoff_required") or unclear) else "success")
        return {
            "input": redact_pii(patient_text or "")[:300],
            "output": (speech or "")[:300],
            "result": step_result,
            "at": datetime.now(timezone.utc).isoformat(),
            "channel": channel,
            "intent": result.get("intent"),
            "state": state.value if state else None,
            "waiting_for": [result["awaiting"]] if result.get("awaiting") else [],
            "slot_held": bool(result.get("target_slot_id")),
            "slots_offered": len(result.get("offered_slots") or []),
            "verified": bool(result.get("is_verified")),
            "booking_confirmed": bool(result.get("booking_confirmed")),
            "handoff": bool(result.get("handoff_required")),
            "elapsed_ms": round(elapsed * 1000),
            "error_stage": error_stage,
        }

    @staticmethod
    def _json_safe(value: Any) -> Any:
        if isinstance(value, dict):
            return {str(key): ConversationTurnService._json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [ConversationTurnService._json_safe(item) for item in value]
        if isinstance(value, (uuid.UUID,)):
            return str(value)
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return value

    async def save_message(
        self,
        db: AsyncSession,
        conversation_id: uuid.UUID | str,
        *,
        role: str,
        content: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Single entry point for persisting patient/agent transcript messages."""
        await ConversationRepository(db).append_message(
            uuid.UUID(str(conversation_id)),
            role=role,
            content=content,
            metadata=self._json_safe(metadata or {}),
        )

    async def annotate_last_agent_message(
        self,
        db: AsyncSession,
        conversation_id: uuid.UUID | str,
        metadata: dict[str, Any],
    ) -> None:
        await ConversationRepository(db).update_last_agent_message_metadata(
            uuid.UUID(str(conversation_id)), self._json_safe(metadata)
        )

    @staticmethod
    async def _record_end(repo: ConversationRepository, convo_id: uuid.UUID, result: dict[str, Any]) -> None:
        """Record how a finished conversation ended: handed over, wrong person, or simply ended."""
        end = result.get("end_outcome")
        if end == "handed_to_front_desk":
            await repo.close(convo_id, OutcomeType.HANDED_TO_FRONT_DESK, handoff_reason=result.get("end_reason"))
        elif end == "wrong_person":
            await repo.close(convo_id, OutcomeType.WRONG_PERSON)
        elif end == "ended":
            conversation = await repo.get(convo_id)
            finished = {OutcomeType.BOOKED, OutcomeType.RESCHEDULED, OutcomeType.CANCELLED,
                        OutcomeType.HANDED_TO_FRONT_DESK, OutcomeType.WRONG_PERSON}
            if conversation is not None and conversation.outcome in finished:
                await repo.mark_ended(convo_id)   # a final "thank you" must not turn a booking into "abandoned"
            else:
                await repo.close(convo_id, OutcomeType.ABANDONED)

    async def run_turn(self, db: AsyncSession, *, conversation_id: uuid.UUID | str, **kwargs: Any) -> "ConversationTurnResult":
        """Execute and persist one full turn for chat and all voice transports, one turn at a time per conversation."""
        async with one_turn_at_a_time(conversation_id):
            return await self._run_turn(db, conversation_id=conversation_id, **kwargs)

    async def _run_turn(
        self,
        db: AsyncSession,
        *,
        conversation_id: uuid.UUID | str,
        thread_id: str,
        channel: str,
        patient_text: str,
        input_state: dict[str, Any],
        patient_metadata: Optional[dict[str, Any]] = None,
        patient_message_saved: bool = False,
        response_transform: Optional[Callable[[str], Awaitable[str]]] = None,
        invoke: Optional[Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = None,
    ) -> ConversationTurnResult:
        """Execute and persist one full turn for chat and all voice transports."""
        started_at = time.perf_counter()
        convo_id = uuid.UUID(str(conversation_id))
        repo = ConversationRepository(db)
        error_stage: Optional[str] = None
        result: dict[str, Any]
        deferred_jobs = deferred_tasks.begin()

        try:
            if not patient_message_saved:
                await self.save_message(
                    db, convo_id, role="patient", content=patient_text,
                    metadata=patient_metadata,
                )
            conversation = await repo.get(convo_id)
            input_state = {
                **input_state,
                "conversation_id": str(convo_id),
                "channel": channel,
                "latest_user_speech": input_state.get("latest_user_speech") or patient_text,
                # PostgreSQL transcript is the canonical turn history restored
                # on every request, including after a process restart.
                "messages": list(conversation.messages or []) if conversation else [],
            }
        except Exception:
            error_stage = "persistence"
            logger.exception("Conversation turn failed: error_stage=persistence conversation_id=%s channel=%s", convo_id, channel)
            await db.rollback()
        if error_stage is None:
            try:
                if invoke:
                    result = await invoke(input_state)
                else:
                    result = await get_agent_graph().ainvoke(
                        input_state,
                        config={"configurable": {"thread_id": thread_id, "db": db}},
                    )
            except Exception:
                error_stage = "graph"
                logger.exception("Conversation turn failed: error_stage=graph conversation_id=%s channel=%s", convo_id, channel)
                await db.rollback()
        if error_stage is not None:
            result = {
                "latest_agent_speech": "I am sorry, I had trouble processing that. Please try again or contact the front desk.",
                "is_completed": False,
                "handoff_required": False,
            }

        speech = result.get("latest_agent_speech") or "How can I help you?"
        if response_transform and error_stage is None and not result.get("speech_localized"):
            try:
                speech = await response_transform(speech)
                if not speech:
                    raise ValueError("Response translation returned empty text")
            except Exception:
                error_stage = "response_translation"
                logger.exception("Conversation turn failed: error_stage=response_translation conversation_id=%s channel=%s", convo_id, channel)
                english_reply = result.get("latest_agent_speech") or "Please try again."
                speech = f"Sorry, I could not translate my reply, so I will continue in English. {english_reply}"
        result["latest_agent_speech"] = speech

        try:
            metadata = {"event_type": f"{error_stage}_error"} if error_stage else None
            await self.save_message(db, convo_id, role="agent", content=speech, metadata=metadata)

            state_to_save = {
                field: self._json_safe(result[field])
                for field in self._PERSISTED_FIELDS
                if field in result
            }
            if "target_slot_id" in result and result["target_slot_id"] is None:
                state_to_save["target_slot_details"] = None
            # The front-desk dashboard reads this flag to show requests still waiting for a callback contact.
            state_to_save["awaiting_handoff_contact"] = result.get("awaiting") == AWAITING_HANDOFF_CONTACT
            if state_to_save:
                await repo.update_collected_details(convo_id, state_to_save)
            patient_id = result.get("patient_id")
            if patient_id:
                try:
                    await repo.set_patient(convo_id, uuid.UUID(str(patient_id)))
                except (ValueError, TypeError):
                    logger.warning("Invalid patient id returned for conversation %s", convo_id)
            if result.get("is_verified"):
                await repo.mark_identity_verified(convo_id)
            await repo.persist_turn_progress(
                convo_id, state=self._conversation_state(result),
                step=self._step_log(result, channel, error_stage, time.perf_counter() - started_at, patient_text, speech),
            )
            if result.get("booking_confirmed"):
                await repo.record_action_outcome(convo_id, result.get("intent"))
            await self._record_end(repo, convo_id, result)
            await db.commit()
            # Slow follow-up work (confirmation messages) starts only now that the turn is saved.
            deferred_tasks.launch(deferred_jobs)
        except Exception:
            logger.exception("Conversation turn failed: error_stage=persistence conversation_id=%s", convo_id)
            await db.rollback()
            # Keep the generated response usable even when the transcript write fails.
        finally:
            deferred_tasks.reset()

        elapsed = time.perf_counter() - started_at
        voice_turn_duration_seconds.observe(elapsed)
        conversation_turn_duration_seconds.labels(channel).observe(elapsed)
        voice_turn_total.labels("completed" if result.get("is_completed") else "continued").inc()
        return ConversationTurnResult(
            speech=speech,
            completed=bool(result.get("is_completed", False)),
            handoff_required=bool(result.get("handoff_required", False)),
            state=result,
            error_stage=error_stage,
        )

    async def run_outbound_turn(
        self,
        db: AsyncSession,
        *,
        call_sid: str,
        patient_text: str,
        patient_phone: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> ConversationTurnResult:
        turn_started_at = time.perf_counter()
        call_record = None
        if conversation_id:
            conversation_uuid = uuid.UUID(conversation_id)
            stored_phone = patient_phone or ""
        else:
            lookup_started_at = time.perf_counter()
            call_record = await OutboundCallRepository(db).get_by_provider_call_id(call_sid)
            if not call_record:
                raise LookupError("Outbound call was not found.")
            conversation_uuid = call_record.conversation_id
            stored_phone = call_record.number_called
            logger.info(
                "Outbound turn lookup for %s completed in %.3fs",
                call_sid,
                time.perf_counter() - lookup_started_at,
            )

        conversation_repo = ConversationRepository(db)
        conversation = await conversation_repo.get(conversation_uuid)
        if not conversation:
            raise LookupError("Outbound conversation was not found.")

        input_state = build_input_state(
            conversation, channel="outbound_call", call_sid=call_sid, speech=patient_text, patient_phone=stored_phone,
        )

        turn = await self.run_turn(
            db,
            conversation_id=conversation_uuid,
            thread_id=call_sid,
            channel="outbound_call",
            patient_text=patient_text,
            input_state=input_state,
        )
        logger.info("Outbound conversation turn finished: call_sid=%s duration=%.3fs", call_sid, time.perf_counter() - turn_started_at)
        return turn


conversation_turn_service = ConversationTurnService()

