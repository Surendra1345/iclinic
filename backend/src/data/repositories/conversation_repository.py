"""Conversation repository — manage conversation lifecycle and message history."""
import uuid
from datetime import datetime, timezone
from typing import Any, Optional
# pyrefly: ignore[missing-import]
from sqlalchemy import select, update
# pyrefly: ignore[missing-import]
from sqlalchemy.ext.asyncio import AsyncSession

from src.constants.enums import (
    ChannelType,
    ConfirmationStatusType,
    ConversationState,
    OutcomeType,
)
from src.data.models.postgres.conversation import Conversation


class ConversationRepository:

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create(
        self,
        *,
        channel: ChannelType,
        call_sid: Optional[str] = None,
        patient_id: Optional[uuid.UUID] = None,
    ) -> Conversation:
        """Create a new conversation row at the start of a call/session."""
        convo = Conversation(
            id=uuid.uuid4(),
            channel=channel,
            patient_id=patient_id,
            current_state=ConversationState.STARTED,
            confirmation_status=ConfirmationStatusType.PENDING,
            started_at=datetime.now(timezone.utc),
            collected_details={"call_sid": call_sid} if call_sid else {},
            state_history=[],
            messages=[],
            step_logs=[],
        )
        self.db.add(convo)
        await self.db.commit()
        await self.db.refresh(convo)
        return convo

    async def get(self, conversation_id: uuid.UUID) -> Optional[Conversation]:
        return await self.db.get(Conversation, conversation_id)

    async def get_by_call_sid(self, call_sid: str) -> Optional[Conversation]:
        """Find conversation record by Twilio CallSid."""
        res = await self.db.execute(
            select(Conversation)
            .where(Conversation.collected_details["call_sid"].astext == call_sid)
            .order_by(Conversation.started_at.desc())
            .limit(1)
        )
        return res.scalars().first()

    async def update_state(
        self,
        conversation_id: uuid.UUID,
        new_state: ConversationState,
    ) -> None:
        """Update the current_state field and append to state_history."""
        convo = await self.db.get(Conversation, conversation_id)
        if convo:
            history: list = list(convo.state_history or [])
            history.append({"state": new_state.value, "at": datetime.now(timezone.utc).isoformat()})
            await self.db.execute(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(current_state=new_state, state_history=history)
            )
            await self.db.commit()

    async def persist_turn_progress(
        self,
        conversation_id: uuid.UUID,
        *,
        state: Optional[ConversationState],
        step: dict[str, Any],
    ) -> None:
        """Persist per-turn diagnostics and append state history on transitions."""
        convo = await self.db.get(Conversation, conversation_id)
        if not convo:
            return
        values: dict[str, Any] = {"updated_at": datetime.now(timezone.utc)}
        history = list(convo.state_history or [])
        keep_confirmation = (
            convo.current_state == ConversationState.CONFIRMATION_SENT and state == ConversationState.BOOKED
        )
        if state is not None and convo.current_state != state and not keep_confirmation:
            values["current_state"] = state
            history.append({"state": state.value, "at": step["at"]})
            values["state_history"] = history
        step_logs = list(convo.step_logs or [])
        step_logs.append(step)
        values["step_logs"] = step_logs
        await self.db.execute(
            update(Conversation).where(Conversation.id == conversation_id).values(**values)
        )

    async def set_patient(self, conversation_id: uuid.UUID, patient_id: uuid.UUID) -> None:
        await self.db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(patient_id=patient_id)
        )
        await self.db.commit()

    async def mark_identity_verified(self, conversation_id: uuid.UUID) -> None:
        await self.db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(identity_verified_at=datetime.now(timezone.utc))
        )
        await self.db.commit()

    async def append_message(
        self,
        conversation_id: uuid.UUID,
        role: str,
        content: str,
        metadata: Optional[dict] = None,
    ) -> None:
        """Append a turn message to conversation.messages (turn-by-turn storage) and commit."""
        convo = await self.db.get(Conversation, conversation_id)
        if convo:
            messages: list = list(convo.messages or [])
            messages.append(
                {
                    "role": role,       # "patient" | "agent"
                    "content": content,
                    "at": datetime.now(timezone.utc).isoformat(),
                    **(metadata or {}),
                }
            )
            await self.db.execute(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(messages=messages)
            )
            await self.db.commit()

    async def update_last_agent_message_metadata(
        self,
        conversation_id: uuid.UUID,
        metadata: dict[str, Any],
    ) -> None:
        """Attach delivery-stage metadata to the most recent saved assistant turn."""
        convo = await self.db.get(Conversation, conversation_id)
        if not convo:
            return
        messages = list(convo.messages or [])
        for message in reversed(messages):
            if message.get("role") == "agent":
                message.update(metadata)
                await self.db.execute(
                    update(Conversation)
                    .where(Conversation.id == conversation_id)
                    .values(messages=messages)
                )
                await self.db.commit()
                return

    async def update_collected_details(
        self,
        conversation_id: uuid.UUID,
        details: dict[str, Any],
    ) -> None:
        """Merge new key-value pairs into conversation.collected_details and commit."""
        convo = await self.db.get(Conversation, conversation_id)
        if convo:
            merged = {**(convo.collected_details or {}), **details}
            await self.db.execute(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(collected_details=merged)
            )
            await self.db.commit()

    async def update_confirmation_status(
        self,
        conversation_id: uuid.UUID,
        status: ConfirmationStatusType,
    ) -> None:
        """Update confirmation_status on conversation."""
        await self.db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(confirmation_status=status)
        )
        await self.db.commit()

    async def record_action_outcome(
        self,
        conversation_id: uuid.UUID,
        intent: Optional[str],
    ) -> None:
        """Record a successfully completed booking, reschedule, or cancellation."""
        outcomes = {
            "book": (ConversationState.BOOKED, OutcomeType.BOOKED),
            "reschedule": (ConversationState.RESCHEDULED, OutcomeType.RESCHEDULED),
            "cancel": (ConversationState.CANCELLED, OutcomeType.CANCELLED),
        }
        action = (intent or "").lower()
        if action not in outcomes:
            return
        state, outcome = outcomes[action]
        await self.db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(current_state=state, outcome=outcome, updated_at=datetime.now(timezone.utc))
        )
        await self.db.commit()

    async def record_confirmation_result(
        self,
        conversation_id: uuid.UUID,
        status: ConfirmationStatusType,
        delivered: bool,
    ) -> None:
        """Store how confirmation delivery went; when at least one message went out, log "confirmation sent"."""
        convo = await self.db.get(Conversation, conversation_id)
        if convo is None:
            return
        values: dict[str, Any] = {"confirmation_status": status, "updated_at": datetime.now(timezone.utc)}
        if delivered and convo.current_state != ConversationState.CONFIRMATION_SENT:
            history = list(convo.state_history or [])
            history.append({"state": ConversationState.CONFIRMATION_SENT.value, "at": datetime.now(timezone.utc).isoformat()})
            values.update(current_state=ConversationState.CONFIRMATION_SENT, state_history=history)
        await self.db.execute(update(Conversation).where(Conversation.id == conversation_id).values(**values))
        await self.db.commit()

    async def mark_ended(self, conversation_id: uuid.UUID) -> None:
        """Stamp the end time only, keeping the outcome and state already recorded."""
        await self.db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(ended_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
        )
        await self.db.commit()

    async def close(
        self,
        conversation_id: uuid.UUID,
        outcome: OutcomeType,
        handoff_reason: Optional[str] = None,
        confirmation_status: Optional[ConfirmationStatusType] = None,
    ) -> None:
        """Mark a conversation as ended with final outcome.

        The confirmation status is only changed when one is given; it is recorded by the delivery step,
        so closing a conversation never claims a confirmation was sent.
        """
        extra = {"confirmation_status": confirmation_status} if confirmation_status is not None else {}
        await self.db.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(
                ended_at=datetime.now(timezone.utc),
                current_state=ConversationState.BOOKED
                if outcome == OutcomeType.BOOKED
                else ConversationState.RESCHEDULED
                if outcome == OutcomeType.RESCHEDULED
                else ConversationState.CANCELLED
                if outcome == OutcomeType.CANCELLED
                else ConversationState.HANDED_TO_FRONT_DESK
                if outcome == OutcomeType.HANDED_TO_FRONT_DESK
                else ConversationState.ABANDONED,
                outcome=outcome,
                handoff_reason=handoff_reason,
                **extra,
            )
        )
        await self.db.commit()
