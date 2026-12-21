"""Заявка в листе ожидания на занятый слот."""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TZDateTime


class WaitlistStatus(str, Enum):
    WAITING = "waiting"
    FULFILLED = "fulfilled"
    CANCELLED = "cancelled"

    @classmethod
    def active(cls) -> str:
        return cls.WAITING.value


class WaitlistEntry(Base):
    """Очередь строится по интервалу, а не по «любому» слоту: заявка помнит
    те же границы, которые сотрудник хотел занять.

    Порядок в очереди — по `created_at`, затем по `id`: время создания задаёт
    старшинство, идентификатор разрешает совпадение отметок времени.
    """

    __tablename__ = "waitlist_entries"
    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="ends_after_starts"),
        CheckConstraint(
            "status IN ('waiting', 'fulfilled', 'cancelled')",
            name="status_allowed",
        ),
        # Один сотрудник — одна активная заявка на конкретный интервал.
        # Частичный уникальный индекс: завершённые и отменённые заявки не мешают
        # встать в очередь повторно.
        Index(
            "uq_waitlist_entries_active",
            "resource_id",
            "user_id",
            "starts_at",
            "ends_at",
            unique=True,
            postgresql_where="status = 'waiting'",
        ),
        # Порядок очереди и выборка кандидатов при освобождении слота.
        Index(
            "ix_waitlist_entries_queue",
            "resource_id",
            "starts_at",
            "created_at",
        ),
        Index("ix_waitlist_entries_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    resource_id: Mapped[int] = mapped_column(
        ForeignKey("resources.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=WaitlistStatus.WAITING.value
    )
    comment: Mapped[str | None] = mapped_column(String(500), nullable=True)
    booking_id: Mapped[int | None] = mapped_column(
        ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime(), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime(), nullable=False, server_default=func.now(), onupdate=func.now()
    )
