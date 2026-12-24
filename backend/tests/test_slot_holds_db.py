"""Slot holds against a real PostgreSQL database.

Runs only when DATABASE_URL points at a database that already has the tables (CI migrates before testing;
locally run `alembic upgrade head` first). Everything happens inside a transaction that is rolled back, so no
data is left behind, and the tests create their own clinic rows rather than depending on seeded ones.
"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.config.settings import settings
from src.constants.enums import SlotStatus
from src.core.exceptions import SlotUnavailableError
from src.data.models.postgres.location import Location
from src.data.models.postgres.provider import Provider
from src.data.models.postgres.slot import Slot
from src.data.repositories.slot_repository import SlotRepository


def _database_url() -> str:
    url = settings.DATABASE_URL or ""
    return url.replace("postgresql://", "postgresql+asyncpg://", 1) if url.startswith("postgresql://") else url


async def _has_tables() -> bool:
    url = _database_url()
    if not url or "localhost:1" in url:
        return False
    engine = create_async_engine(url, connect_args={"timeout": 3})   # never hang test collection on an unreachable host
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text("SELECT to_regclass('public.slots')"))).scalar() is not None
    except Exception:
        return False
    finally:
        await engine.dispose()


pytestmark = pytest.mark.skipif(
    not asyncio.run(_has_tables()), reason="needs a migrated PostgreSQL database (set DATABASE_URL and run alembic upgrade head)"
)


def with_session(test):
    """Run `test(session)` in a fresh event loop and engine, then roll everything back."""
    def runner():
        async def go():
            engine = create_async_engine(_database_url())
            try:
                async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                    try:
                        await test(session)
                    finally:
                        await session.rollback()
            finally:
                await engine.dispose()
        asyncio.run(go())
    runner.__name__ = test.__name__
    return runner


async def _slot(session, *, status=SlotStatus.AVAILABLE, reserved_until=None, hours_ahead=72):
    """One clinic with one doctor and one slot, all named uniquely so the search finds only this one."""
    tag = uuid.uuid4().hex[:10]
    location = Location(name=f"Test Branch {tag}", address="1 Test Road", is_active=True)
    session.add(location)
    await session.flush()
    doctor = Provider(full_name=f"Dr. Test {tag}", specialty="Testology", location_id=location.id, is_active=True)
    session.add(doctor)
    await session.flush()
    start = datetime.now(timezone.utc) + timedelta(hours=hours_ahead)
    slot = Slot(provider_id=doctor.id, start_time=start, end_time=start + timedelta(minutes=30),
                status=status, reserved_until=reserved_until)
    session.add(slot)
    await session.flush()
    return slot, doctor


def _in(minutes):
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


@with_session
async def test_an_available_slot_can_be_held_and_the_hold_has_an_expiry(session):
    slot, _ = await _slot(session)
    held = await SlotRepository(session).reserve_slot(slot.id)
    assert held.status == SlotStatus.RESERVED
    assert timedelta(minutes=4) < held.reserved_until - datetime.now(timezone.utc) < timedelta(minutes=6)


@with_session
async def test_a_live_hold_blocks_everyone_else(session):
    slot, _ = await _slot(session, status=SlotStatus.RESERVED, reserved_until=_in(3))
    with pytest.raises(SlotUnavailableError):
        await SlotRepository(session).reserve_slot(slot.id)


@with_session
async def test_an_expired_hold_can_be_taken_over_without_waiting_for_the_sweeper(session):
    slot, _ = await _slot(session, status=SlotStatus.RESERVED, reserved_until=_in(-1))
    held = await SlotRepository(session).reserve_slot(slot.id)
    assert held.status == SlotStatus.RESERVED and held.reserved_until > datetime.now(timezone.utc)


@with_session
async def test_a_booked_slot_can_never_be_held(session):
    slot, _ = await _slot(session, status=SlotStatus.BOOKED)
    with pytest.raises(SlotUnavailableError):
        await SlotRepository(session).reserve_slot(slot.id)


@with_session
async def test_search_offers_available_and_expired_hold_slots_but_not_live_holds_or_booked(session):
    repo = SlotRepository(session)
    available, d1 = await _slot(session)
    expired, d2 = await _slot(session, status=SlotStatus.RESERVED, reserved_until=_in(-2))
    live, d3 = await _slot(session, status=SlotStatus.RESERVED, reserved_until=_in(4))
    booked, d4 = await _slot(session, status=SlotStatus.BOOKED)
    found = {}
    for name, (doctor, slot) in {"available": (d1, available), "expired": (d2, expired), "live": (d3, live), "booked": (d4, booked)}.items():
        found[name] = [s.id for s in await repo.get_slots_by_criteria(doctor_name=doctor.full_name, limit=5)]
    assert found["available"] == [available.id]
    assert found["expired"] == [expired.id]
    assert found["live"] == [] and found["booked"] == []


@with_session
async def test_the_sweeper_releases_only_holds_that_ran_out(session):
    repo = SlotRepository(session)
    expired, _ = await _slot(session, status=SlotStatus.RESERVED, reserved_until=_in(-5))
    live, _ = await _slot(session, status=SlotStatus.RESERVED, reserved_until=_in(4))
    assert await repo.cleanup_expired_reservations() >= 1
    await session.refresh(expired)
    await session.refresh(live)
    assert expired.status == SlotStatus.AVAILABLE and expired.reserved_until is None
    assert live.status == SlotStatus.RESERVED
