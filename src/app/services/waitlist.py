"""Лист ожидания: очередь на занятый слот и передача слота после отмены.

Порядок действий при освобождении слота:

1. Владелец отменяет бронь (или её отменяет фоновая задача) — статус меняется на
   `cancelled` в той же транзакции.
2. Сервис бронирования вызывает `WaitlistService.promote` с интервалом
   освободившейся брони.
3. Кандидаты читаются `FOR UPDATE` в порядке очереди. Первый, чей интервал
   целиком свободен и кто не упёрся в лимит активных броней, получает бронь в
   статусе `pending`; заявка становится `fulfilled` и помнит `booking_id`.
4. Если слот всё-таки заняли параллельным запросом, вставка отсекается
   исключающим ограничением: откатывается только вложенная транзакция
   (`SAVEPOINT`), очередь остаётся ждать и получит слот при следующей отмене.

Заявка не превращается в бронь молча: сотрудник видит её в своём списке как
`pending` и подтверждает обычным `POST /bookings/{id}/confirm`, а правила
ядра — лимит и срок жизни неподтверждённой брони — действуют как обычно.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from app.clients.calendar import ProductionCalendar
from app.config import Settings
from app.db.constraints import is_overlap_violation, is_unique_violation
from app.db.session import UnitOfWork
from app.errors import (
    Forbidden,
    InvalidState,
    NonWorkingDay,
    NotFound,
    ResourceInactive,
    SlotFree,
    WaitlistDuplicate,
    detail,
)
from app.models.booking import Booking, BookingStatus
from app.models.user import User
from app.models.waitlist import WaitlistEntry, WaitlistStatus
from app.schemas.common import Pagination
from app.schemas.waitlist import CreateWaitlistRequest, WaitlistEntryResponse

logger = logging.getLogger("app.waitlist")

ACTIVE_INDEX = "uq_waitlist_entries_active"


class WaitlistService:
    def __init__(self, uow: UnitOfWork, calendar: ProductionCalendar, settings: Settings) -> None:
        self._uow = uow
        self._calendar = calendar
        self._settings = settings

    # -------------------------------------------------------------------- join
    async def join(
        self, *, user: User, payload: CreateWaitlistRequest
    ) -> tuple[WaitlistEntry, int | None]:
        starts_at = payload.starts_at.astimezone(timezone.utc)
        ends_at = payload.ends_at.astimezone(timezone.utc)

        resource = await self._uow.resources.get(payload.resource_id)
        if resource is None:
            raise NotFound("Переговорная не найдена")

        local_day = starts_at.astimezone(self._settings.timezone).date()
        workday = await self._calendar.is_working_day(local_day)
        if not workday.is_working:
            raise NonWorkingDay(
                "Выбранная дата — нерабочий день",
                details=[
                    detail(
                        "starts_at",
                        "business_rule",
                        "Очередь на нерабочий день недоступна",
                    )
                ],
            )

        if not resource.is_active:
            raise ResourceInactive()

        # Очередь имеет смысл только там, где слот занят: на свободный слот
        # сотрудник оформляет обычную бронь, иначе он навсегда застрянет в
        # очереди, которую никто не освободит.
        conflicts = await self._uow.bookings.overlapping(
            resource_id=resource.id, starts_at=starts_at, ends_at=ends_at
        )
        if not conflicts:
            raise SlotFree(
                "Слот свободен — оформите бронь через POST /bookings",
                details=[detail("starts_at", "business_rule", "Слот не занят")],
            )

        entry = WaitlistEntry(
            resource_id=resource.id,
            user_id=user.id,
            starts_at=starts_at,
            ends_at=ends_at,
            status=WaitlistStatus.WAITING.value,
            comment=payload.comment,
        )
        try:
            await self._uow.waitlist.add(entry)
        except IntegrityError as exc:
            if is_unique_violation(exc, index_name=ACTIVE_INDEX):
                raise WaitlistDuplicate() from exc
            raise

        return entry, await self._uow.waitlist.position_of(entry)

    # -------------------------------------------------------------------- read
    async def get(self, *, user: User, entry_id: int) -> tuple[WaitlistEntry, int | None]:
        entry = await self._uow.waitlist.get(entry_id)
        if entry is None:
            raise NotFound("Заявка не найдена")
        if entry.user_id != user.id and not user.is_admin:
            raise Forbidden("Заявка принадлежит другому сотруднику")
        return entry, await self._uow.waitlist.position_of(entry)

    async def list(
        self,
        *,
        user: User,
        resource_id: int | None,
        status: str | None,
        limit: int | None,
        offset: int,
    ) -> tuple[list[tuple[WaitlistEntry, int | None]], Pagination]:
        page_size = self._settings.default_page_size if limit is None else limit
        page_size = max(1, min(page_size, self._settings.max_page_size))
        rows, total = await self._uow.waitlist.list(
            user_id=None if user.is_admin else user.id,
            resource_id=resource_id,
            status=status,
            limit=page_size,
            offset=offset,
        )
        pagination = Pagination(
            total=total,
            limit=page_size,
            offset=offset,
            has_more=offset + len(rows) < total,
        )
        return rows, pagination

    # ------------------------------------------------------------------ cancel
    async def cancel(self, *, user: User, entry_id: int) -> WaitlistEntry:
        entry = await self._uow.waitlist.lock(entry_id)
        if entry is None:
            raise NotFound("Заявка не найдена")
        if entry.user_id != user.id:
            raise Forbidden("Отменить заявку может только её автор")
        if entry.status != WaitlistStatus.WAITING.value:
            raise InvalidState(
                "Заявка уже не ждёт слот: отменять нечего",
                details=[detail("id", "business_rule", f"Текущий статус: {entry.status}")],
            )
        entry.status = WaitlistStatus.CANCELLED.value
        await self._uow.flush()
        return entry

    # ------------------------------------------------------------------ promote
    async def promote(
        self,
        *,
        resource_id: int,
        starts_at: datetime,
        ends_at: datetime,
        exclude_user_id: int | None = None,
    ) -> Booking | None:
        """Передаёт освободившийся слот первому подходящему в очереди.

        Вызывается из сценариев отмены брони — внутри их транзакции, поэтому
        освобождение слота и новая бронь фиксируются вместе.
        """
        resource = await self._uow.resources.get(resource_id)
        if resource is None or not resource.is_active:
            # Переговорную вывели из эксплуатации: заявки остаются в очереди,
            # пока администратор не вернёт её в работу.
            logger.info("Слот не передан: переговорная %s недоступна", resource_id)
            return None

        candidates = await self._uow.waitlist.next_candidates(
            resource_id=resource_id,
            starts_at=starts_at,
            ends_at=ends_at,
            exclude_user_id=exclude_user_id,
        )

        for entry in candidates:
            busy = await self._uow.bookings.overlapping(
                resource_id=resource_id,
                starts_at=entry.starts_at,
                ends_at=entry.ends_at,
            )
            if busy:
                # Освободился только пересекающийся кусок: интервал заявки ещё
                # занят другой бронью, очередь продолжает ждать.
                continue

            # Лимит считается под блокировкой сотрудника: иначе его можно
            # обойти параллельными отменами и подтверждениями.
            await self._uow.users.lock_user(entry.user_id)
            active = await self._uow.bookings.count_active_for_user(entry.user_id)
            if active >= self._settings.booking_active_limit:
                logger.info(
                    "Заявка %s пропущена: у сотрудника %s лимит активных броней",
                    entry.id,
                    entry.user_id,
                )
                continue

            booking = await self._try_insert(entry)
            if booking is None:
                # Слот перехватили параллельным запросом — ждём следующей отмены.
                continue

            entry.status = WaitlistStatus.FULFILLED.value
            entry.booking_id = booking.id
            await self._uow.flush()
            logger.info(
                "Слот %s–%s передан из очереди: заявка %s, бронь %s",
                entry.starts_at,
                entry.ends_at,
                entry.id,
                booking.id,
            )
            return booking

        return None

    async def _try_insert(self, entry: WaitlistEntry) -> Booking | None:
        """Вставка брони во вложенной транзакции: конфликт не рвёт всю транзакцию."""
        booking = Booking(
            resource_id=entry.resource_id,
            user_id=entry.user_id,
            starts_at=entry.starts_at,
            ends_at=entry.ends_at,
            status=BookingStatus.PENDING.value,
            comment=entry.comment,
            # Слот уже был занят этой переговорной в тот же день: ответ
            # календаря получен при создании исходной брони, повторный вызов
            # внешнего сервиса здесь не нужен.
            calendar_data_stale=False,
        )
        try:
            async with self._uow.session.begin_nested():
                self._uow.session.add(booking)
                await self._uow.session.flush()
        except IntegrityError as exc:
            if is_overlap_violation(exc):
                return None
            raise
        return booking


def to_response(entry: WaitlistEntry, position: int | None) -> WaitlistEntryResponse:
    response = WaitlistEntryResponse.model_validate(entry)
    return response.model_copy(update={"position": position})


def to_responses(rows: list[tuple[WaitlistEntry, int | None]]) -> list[WaitlistEntryResponse]:
    return [to_response(entry, position) for entry, position in rows]
