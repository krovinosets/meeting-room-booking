"""Схемы листа ожидания.

Заявка описывает тот же интервал, что и бронь, поэтому проверки слота не
дублируются: `CreateWaitlistRequest` наследует валидаторы `CreateBookingRequest`
(кратность 15 минутам, будущее начало, границы длительности).
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import AwareDatetime, BaseModel, ConfigDict, field_validator

from app.schemas.bookings import CreateBookingRequest
from app.schemas.common import Pagination


class WaitlistStatusValue(str, Enum):
    WAITING = "waiting"
    FULFILLED = "fulfilled"
    CANCELLED = "cancelled"


class CreateWaitlistRequest(CreateBookingRequest):
    """Заявка на занятый слот. Поля те же, что у брони, включая `comment`."""


class WaitlistEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    resource_id: int
    user_id: int
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    status: WaitlistStatusValue
    comment: str | None = None
    booking_id: int | None = None
    position: int | None = None
    created_at: AwareDatetime

    @field_validator("starts_at", "ends_at", "created_at")
    @classmethod
    def _normalise(cls, value: datetime) -> datetime:
        """Как и у броней: наружу отдаём UTC."""
        from datetime import timezone

        return value.astimezone(timezone.utc)


class WaitlistListResponse(BaseModel):
    data: list[WaitlistEntryResponse]
    pagination: Pagination
