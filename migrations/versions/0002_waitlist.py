"""Лист ожидания: таблица заявок на занятые слоты.

Revision ID: 0002_waitlist
Revises: 0001_initial
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_waitlist"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "waitlist_entries",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "resource_id",
            sa.BigInteger(),
            sa.ForeignKey("resources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="waiting"),
        sa.Column("comment", sa.String(500), nullable=True),
        sa.Column(
            "booking_id",
            sa.BigInteger(),
            sa.ForeignKey("bookings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("ends_at > starts_at", name="ends_after_starts"),
        sa.CheckConstraint(
            "status IN ('waiting', 'fulfilled', 'cancelled')",
            name="status_allowed",
        ),
    )

    # Один сотрудник — одна активная заявка на конкретный интервал.
    # Частичный индекс: завершённые и отменённые заявки не мешают встать снова.
    op.execute(
        """
        CREATE UNIQUE INDEX uq_waitlist_entries_active
        ON waitlist_entries (resource_id, user_id, starts_at, ends_at)
        WHERE status = 'waiting'
        """
    )
    # Порядок очереди и выборка кандидатов при освобождении слота.
    op.create_index(
        "ix_waitlist_entries_queue",
        "waitlist_entries",
        ["resource_id", "starts_at", "created_at"],
    )
    op.create_index(
        "ix_waitlist_entries_user_id_created_at",
        "waitlist_entries",
        ["user_id", "created_at"],
    )
    op.create_index("ix_waitlist_entries_booking_id", "waitlist_entries", ["booking_id"])


def downgrade() -> None:
    op.drop_table("waitlist_entries")
