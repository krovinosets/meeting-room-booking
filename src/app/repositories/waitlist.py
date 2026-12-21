"""Репозиторий листа ожидания.

Позиция в очереди считается в базе оконной функцией: порядок задаётся парой
`(created_at, id)`, поэтому ответ не зависит от порядка строк в таблице, а
сортировка остаётся детерминированной при совпадении отметок времени.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.waitlist import WaitlistEntry, WaitlistStatus

_POSITION = (
    func.row_number()
    .over(
        partition_by=(
            WaitlistEntry.resource_id,
            WaitlistEntry.starts_at,
            WaitlistEntry.ends_at,
        ),
        order_by=(WaitlistEntry.created_at, WaitlistEntry.id),
    )
    .label("position")
)


class WaitlistRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, entry: WaitlistEntry) -> WaitlistEntry:
        self._session.add(entry)
        await self._session.flush()
        return entry

    async def get(self, entry_id: int) -> WaitlistEntry | None:
        return await self._session.get(WaitlistEntry, entry_id)

    async def lock(self, entry_id: int) -> WaitlistEntry | None:
        result = await self._session.execute(
            select(WaitlistEntry).where(WaitlistEntry.id == entry_id).with_for_update()
        )
        return result.scalar_one_or_none()

    async def next_candidates(
        self,
        *,
        resource_id: int,
        starts_at: datetime,
        ends_at: datetime,
        exclude_user_id: int | None = None,
        limit: int = 50,
    ) -> list[WaitlistEntry]:
        """Заявки, чей интервал пересекается с освободившимся.

        Кандидаты блокируются `FOR UPDATE` в порядке очереди: два одновременных
        освобождения слотов не раздадут одну и ту же заявку дважды, а
        одинаковый порядок блокировок исключает взаимную блокировку.
        """
        stmt = (
            select(WaitlistEntry)
            .where(
                WaitlistEntry.resource_id == resource_id,
                WaitlistEntry.status == WaitlistStatus.WAITING.value,
                WaitlistEntry.starts_at < ends_at,
                WaitlistEntry.ends_at > starts_at,
            )
            .order_by(WaitlistEntry.created_at, WaitlistEntry.id)
            .limit(limit)
            .with_for_update()
        )
        if exclude_user_id is not None:
            stmt = stmt.where(WaitlistEntry.user_id != exclude_user_id)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def position_of(self, entry: WaitlistEntry) -> int | None:
        """Место заявки среди ожидающих на тот же интервал (1 — первый)."""
        if entry.status != WaitlistStatus.WAITING.value:
            return None
        ahead = await self._session.scalar(
            select(func.count())
            .select_from(WaitlistEntry)
            .where(
                WaitlistEntry.resource_id == entry.resource_id,
                WaitlistEntry.starts_at == entry.starts_at,
                WaitlistEntry.ends_at == entry.ends_at,
                WaitlistEntry.status == WaitlistStatus.WAITING.value,
                (WaitlistEntry.created_at < entry.created_at)
                | ((WaitlistEntry.created_at == entry.created_at) & (WaitlistEntry.id < entry.id)),
            )
        )
        return int(ahead or 0) + 1

    def _filters(
        self,
        *,
        user_id: int | None,
        resource_id: int | None,
        status: str | None,
    ) -> list[ColumnElement[bool]]:
        filters: list[ColumnElement[bool]] = []
        if user_id is not None:
            filters.append(WaitlistEntry.user_id == user_id)
        if resource_id is not None:
            filters.append(WaitlistEntry.resource_id == resource_id)
        if status is not None:
            filters.append(WaitlistEntry.status == status)
        return filters

    async def list(
        self,
        *,
        user_id: int | None,
        resource_id: int | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[WaitlistEntry, int | None]], int]:
        filters = self._filters(user_id=user_id, resource_id=resource_id, status=status)
        total = await self._session.scalar(
            select(func.count()).select_from(WaitlistEntry).where(*filters)
        )

        ranked = (
            select(
                WaitlistEntry.id.label("id"),
                _POSITION,
            )
            .where(WaitlistEntry.status == WaitlistStatus.WAITING.value)
            .subquery()
        )
        # Позиция нужна только ожидающим: у остальных она остаётся пустой.
        stmt = (
            select(WaitlistEntry, ranked.c.position)
            .outerjoin(ranked, ranked.c.id == WaitlistEntry.id)
            .where(*filters)
            .order_by(WaitlistEntry.created_at, WaitlistEntry.id)
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        rows = [(row[0], row[1]) for row in result.all()]
        return rows, int(total or 0)
