"""Лист ожидания на живой схеме: очередь, передача слота, конфликты.

Каждый тест идёт через сервисный слой и настоящий PostgreSQL, чтобы проверять
и правила, и ограничения схемы (частичный уникальный индекс, exclusion
constraint на брони).
"""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta

import pytest

from app.errors import (
    Forbidden,
    InvalidState,
    NonWorkingDay,
    ResourceInactive,
    SlotFree,
    WaitlistDuplicate,
)
from app.models.booking import Booking, BookingStatus
from app.models.resource import Resource
from app.models.waitlist import WaitlistEntry, WaitlistStatus
from app.schemas.bookings import CreateBookingRequest
from app.schemas.waitlist import CreateWaitlistRequest
from app.services.bookings import BookingService
from app.services.waitlist import WaitlistService
from tests.integration.conftest import FakeCalendar
from tests.unit.helpers import MSK, next_working_day


def slot(resource_id: int, hour: int = 10, minutes: int = 60) -> dict:
    day = next_working_day()
    starts = datetime.combine(day, time(hour, 0), tzinfo=MSK)
    return {
        "resource_id": resource_id,
        "starts_at": starts.isoformat(),
        "ends_at": (starts + timedelta(minutes=minutes)).isoformat(),
    }


async def make_user(uow, username: str):
    user = await uow.users.get_by_username(username)
    assert user is not None, "миграция должна создать учебных пользователей"
    return user


async def make_resource(uow, *, is_active: bool = True) -> Resource:
    return await uow.resources.add(
        Resource(name=f"Room-{uuid.uuid4().hex[:6]}", capacity=6, is_active=is_active)
    )


def booking_service(uow, calendar, settings) -> BookingService:
    return BookingService(uow, calendar, settings)


def waitlist_service(uow, calendar, settings) -> WaitlistService:
    return WaitlistService(uow, calendar, settings)


async def book(
    uow, calendar, settings, *, user, resource_id: int, hour: int = 10, minutes: int = 60
):
    booking, _ = await booking_service(uow, calendar, settings).create(
        user=user,
        payload=CreateBookingRequest.model_validate(slot(resource_id, hour, minutes)),
        idempotency_key=uuid.uuid4(),
    )
    return booking


async def join(
    uow, calendar, settings, *, user, resource_id: int, hour: int = 10, minutes: int = 60
):
    entry, position = await waitlist_service(uow, calendar, settings).join(
        user=user,
        payload=CreateWaitlistRequest.model_validate(slot(resource_id, hour, minutes)),
    )
    return entry, position


# ------------------------------------------------------------------- постановка
async def test_queue_is_only_for_busy_slot(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    room = await make_resource(uow)

    with pytest.raises(SlotFree):
        await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.rollback()


async def test_duplicate_entry_is_conflict(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)
    room_id = room.id
    await book(uow, calendar, settings, user=admin, resource_id=room_id)
    await session.commit()

    entry, position = await join(uow, calendar, settings, user=alice, resource_id=room_id)
    await session.commit()
    assert position == 1
    first_id = entry.id

    with pytest.raises(WaitlistDuplicate):
        await join(uow, calendar, settings, user=alice, resource_id=room_id)
    await session.rollback()
    # После отката объекты просрочены: читаем их заново.
    alice = await make_user(uow, "alice")

    # После отказа от места сотрудник может встать в очередь снова.
    await waitlist_service(uow, calendar, settings).cancel(user=alice, entry_id=first_id)
    await session.commit()
    again, position = await join(uow, calendar, settings, user=alice, resource_id=room_id)
    await session.commit()
    assert again.id != first_id
    assert position == 1


async def test_inactive_resource_is_conflict(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    room = await make_resource(uow, is_active=False)

    with pytest.raises(ResourceInactive):
        await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.rollback()


async def test_non_working_day_is_rejected(uow, settings, session):
    alice = await make_user(uow, "alice")
    room = await make_resource(uow)
    closed = FakeCalendar(is_working=False)

    with pytest.raises(NonWorkingDay):
        await join(uow, closed, settings, user=alice, resource_id=room.id)
    await session.rollback()


# -------------------------------------------------------------- передача слота
async def test_cancel_hands_slot_to_first_waiter(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    booking = await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    await booking_service(uow, calendar, settings).cancel(user=admin, booking_id=booking.id)
    await session.commit()

    await session.refresh(entry)
    assert entry.status == WaitlistStatus.FULFILLED.value
    assert entry.booking_id is not None

    promoted = await uow.bookings.get(entry.booking_id)
    assert promoted is not None
    assert promoted.user_id == alice.id
    assert promoted.status == BookingStatus.PENDING.value
    assert promoted.starts_at == booking.starts_at
    assert promoted.ends_at == booking.ends_at

    # Итог: слот снова занят, но уже другим сотрудником.
    conflicts = await uow.bookings.overlapping(
        resource_id=room.id, starts_at=booking.starts_at, ends_at=booking.ends_at
    )
    assert [item.user_id for item in conflicts] == [alice.id]


async def test_queue_is_fifo(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    bob = await make_user(uow, "bob")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    booking = await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()

    first, first_position = await join(uow, calendar, settings, user=bob, resource_id=room.id)
    await session.commit()
    second, second_position = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()
    assert (first_position, second_position) == (1, 2)

    await booking_service(uow, calendar, settings).cancel(user=admin, booking_id=booking.id)
    await session.commit()

    await session.refresh(first)
    await session.refresh(second)
    assert first.status == WaitlistStatus.FULFILLED.value
    assert second.status == WaitlistStatus.WAITING.value
    promoted = await uow.bookings.get(first.booking_id)
    assert promoted.user_id == bob.id


async def test_waiter_over_limit_is_skipped(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    bob = await make_user(uow, "bob")
    admin = await make_user(uow, "admin")
    busy_room = await make_resource(uow)

    # Пять активных броней — лимит исчерпан.
    other_room = await make_resource(uow)
    for hour in (9, 10, 11, 12, 13):
        await book(uow, calendar, settings, user=alice, resource_id=other_room.id, hour=hour)
    booking = await book(uow, calendar, settings, user=admin, resource_id=busy_room.id)
    await session.commit()

    alice_entry, _ = await join(uow, calendar, settings, user=alice, resource_id=busy_room.id)
    await session.commit()
    bob_entry, _ = await join(uow, calendar, settings, user=bob, resource_id=busy_room.id)
    await session.commit()

    await booking_service(uow, calendar, settings).cancel(user=admin, booking_id=booking.id)
    await session.commit()

    await session.refresh(alice_entry)
    await session.refresh(bob_entry)
    # Первая заявка пропущена, но не потеряна: она ждёт следующего шанса.
    assert alice_entry.status == WaitlistStatus.WAITING.value
    assert bob_entry.status == WaitlistStatus.FULFILLED.value
    promoted = await uow.bookings.get(bob_entry.booking_id)
    assert promoted.user_id == bob.id


async def test_partially_freed_interval_stays_queued(uow, calendar, settings, session):
    bob = await make_user(uow, "bob")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    first = await book(uow, calendar, settings, user=admin, resource_id=room.id, hour=10)
    second = await book(uow, calendar, settings, user=admin, resource_id=room.id, hour=11)
    await session.commit()

    # Заявка на два часа: 10:00–12:00 при двух отдельных бронях.
    entry, _ = await join(
        uow, calendar, settings, user=bob, resource_id=room.id, hour=10, minutes=120
    )
    await session.commit()

    await booking_service(uow, calendar, settings).cancel(user=admin, booking_id=first.id)
    await session.commit()

    await session.refresh(entry)
    # 11:00–12:00 всё ещё занято, поэтому слот не передан.
    assert entry.status == WaitlistStatus.WAITING.value
    assert entry.booking_id is None
    conflicts = await uow.bookings.overlapping(
        resource_id=room.id, starts_at=first.starts_at, ends_at=first.ends_at
    )
    assert conflicts == []

    await booking_service(uow, calendar, settings).cancel(user=admin, booking_id=second.id)
    await session.commit()

    await session.refresh(entry)
    assert entry.status == WaitlistStatus.FULFILLED.value
    promoted = await uow.bookings.get(entry.booking_id)
    assert promoted.user_id == bob.id


async def test_expiry_worker_promotes_waiter(uow, calendar, settings, session):
    bob = await make_user(uow, "bob")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    entry, _ = await join(uow, calendar, settings, user=bob, resource_id=room.id)
    await session.commit()

    expired = await booking_service(uow, calendar, settings).expire_pending(
        now=datetime.now(MSK) + timedelta(minutes=16)
    )
    await session.commit()

    assert expired == 1
    await session.refresh(entry)
    assert entry.status == WaitlistStatus.FULFILLED.value
    promoted = await uow.bookings.get(entry.booking_id)
    assert promoted.user_id == bob.id
    assert promoted.status == BookingStatus.PENDING.value


async def test_cancelled_entry_is_not_promoted(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    booking = await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    await waitlist_service(uow, calendar, settings).cancel(user=alice, entry_id=entry.id)
    await session.commit()

    await booking_service(uow, calendar, settings).cancel(user=admin, booking_id=booking.id)
    await session.commit()

    await session.refresh(entry)
    assert entry.status == WaitlistStatus.CANCELLED.value
    assert entry.booking_id is None
    # Слот остался свободным: очередь опустела.
    conflicts = await uow.bookings.overlapping(
        resource_id=room.id, starts_at=booking.starts_at, ends_at=booking.ends_at
    )
    assert conflicts == []


async def test_owner_does_not_get_own_cancelled_slot_back(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    room = await make_resource(uow)

    booking = await book(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()
    # Сотрудник встал в очередь на собственный слот (так бывает при
    # перепланировании) и затем отменил бронь.
    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    await booking_service(uow, calendar, settings).cancel(user=alice, booking_id=booking.id)
    await session.commit()

    await session.refresh(entry)
    assert entry.status == WaitlistStatus.WAITING.value
    assert entry.booking_id is None


# ---------------------------------------------------------------------- отказы
async def test_foreign_entry_cannot_be_cancelled(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    bob = await make_user(uow, "bob")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    with pytest.raises(Forbidden):
        await waitlist_service(uow, calendar, settings).cancel(user=bob, entry_id=entry.id)
    await session.rollback()


async def test_double_cancel_is_invalid_state(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    service = waitlist_service(uow, calendar, settings)
    await service.cancel(user=alice, entry_id=entry.id)
    await session.commit()

    with pytest.raises(InvalidState):
        await service.cancel(user=alice, entry_id=entry.id)
    await session.rollback()


async def test_list_shows_only_own_entries(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    bob = await make_user(uow, "bob")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await join(uow, calendar, settings, user=bob, resource_id=room.id)
    await session.commit()

    service = waitlist_service(uow, calendar, settings)
    own, pagination = await service.list(
        user=alice, resource_id=room.id, status=None, limit=None, offset=0
    )
    assert pagination.total == 1
    assert own[0][0].user_id == alice.id
    assert own[0][1] == 1

    everything, pagination = await service.list(
        user=admin, resource_id=room.id, status=None, limit=None, offset=0
    )
    assert pagination.total == 2
    assert [item[1] for item in everything] == [1, 2]


async def test_waiting_entries_survive_resource_deactivation(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    booking = await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    room.is_active = False
    await session.flush()
    await booking_service(uow, calendar, settings).cancel(user=admin, booking_id=booking.id)
    await session.commit()

    await session.refresh(entry)
    assert entry.status == WaitlistStatus.WAITING.value
    assert entry.booking_id is None


async def test_partial_unique_index_is_enforced_by_database(uow, calendar, settings, session):
    alice = await make_user(uow, "alice")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)
    await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()

    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    duplicate = WaitlistEntry(
        resource_id=entry.resource_id,
        user_id=entry.user_id,
        starts_at=entry.starts_at,
        ends_at=entry.ends_at,
        status=WaitlistStatus.WAITING.value,
    )
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError) as error:
        await uow.waitlist.add(duplicate)
    assert "uq_waitlist_entries_active" in str(error.value.orig)
    await session.rollback()


async def test_promoted_booking_is_regular_pending_booking(uow, calendar, settings, session):
    """Полученную из очереди бронь можно подтвердить и отменить как обычную."""
    alice = await make_user(uow, "alice")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    booking = await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    service = booking_service(uow, calendar, settings)
    await service.cancel(user=admin, booking_id=booking.id)
    await session.commit()

    await session.refresh(entry)
    confirmed = await service.confirm(user=alice, booking_id=entry.booking_id)
    await session.commit()
    assert confirmed.status == BookingStatus.CONFIRMED.value
    assert isinstance(confirmed, Booking)


async def test_promote_returns_nothing_when_slot_is_still_busy(uow, calendar, settings, session):
    """Прямой вызов promote на занятом слоте не создаёт бронь и не теряет заявку."""
    alice = await make_user(uow, "alice")
    admin = await make_user(uow, "admin")
    room = await make_resource(uow)

    booking = await book(uow, calendar, settings, user=admin, resource_id=room.id)
    await session.commit()
    entry, _ = await join(uow, calendar, settings, user=alice, resource_id=room.id)
    await session.commit()

    promoted = await waitlist_service(uow, calendar, settings).promote(
        resource_id=room.id, starts_at=booking.starts_at, ends_at=booking.ends_at
    )
    await session.commit()

    assert promoted is None
    await session.refresh(entry)
    assert entry.status == WaitlistStatus.WAITING.value
    assert entry.booking_id is None
