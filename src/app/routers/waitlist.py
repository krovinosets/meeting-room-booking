"""Лист ожидания: постановка в очередь, просмотр и отказ от места."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Response, status

from app.clients.calendar import ProductionCalendar
from app.config import Settings
from app.db.session import UnitOfWork, get_uow
from app.deps import get_app_settings, get_calendar, get_current_user
from app.models.user import User
from app.schemas.common import ErrorResponse
from app.schemas.waitlist import (
    CreateWaitlistRequest,
    WaitlistEntryResponse,
    WaitlistListResponse,
)
from app.services.waitlist import WaitlistService, to_response, to_responses

router = APIRouter(tags=["waitlist"], prefix="/waitlist")


def _service(uow: UnitOfWork, calendar: ProductionCalendar, settings: Settings) -> WaitlistService:
    return WaitlistService(uow, calendar, settings)


@router.post(
    "",
    response_model=WaitlistEntryResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="joinWaitlist",
    summary="Встать в очередь на занятый слот",
    responses={
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
async def join_waitlist(
    payload: CreateWaitlistRequest,
    response: Response,
    user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_uow),
    calendar: ProductionCalendar = Depends(get_calendar),
    settings: Settings = Depends(get_app_settings),
) -> WaitlistEntryResponse:
    entry, position = await _service(uow, calendar, settings).join(user=user, payload=payload)
    response.headers["Location"] = f"/api/v1/waitlist/{entry.id}"
    return to_response(entry, position)


@router.get(
    "",
    response_model=WaitlistListResponse,
    operation_id="listWaitlist",
    summary="Список заявок листа ожидания",
    responses={
        401: {"model": ErrorResponse},
    },
)
async def list_waitlist(
    resource_id: int | None = Query(default=None, ge=1),
    status_filter: Literal["waiting", "fulfilled", "cancelled"] | None = Query(
        default=None, alias="status"
    ),
    limit: int | None = Query(default=None, ge=1),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_uow),
    calendar: ProductionCalendar = Depends(get_calendar),
    settings: Settings = Depends(get_app_settings),
) -> WaitlistListResponse:
    rows, pagination = await _service(uow, calendar, settings).list(
        user=user,
        resource_id=resource_id,
        status=status_filter,
        limit=limit,
        offset=offset,
    )
    return WaitlistListResponse(data=to_responses(rows), pagination=pagination)


@router.get(
    "/{entry_id}",
    response_model=WaitlistEntryResponse,
    operation_id="getWaitlistEntry",
    summary="Получить заявку листа ожидания",
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
    },
)
async def get_waitlist_entry(
    entry_id: int,
    user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_uow),
    calendar: ProductionCalendar = Depends(get_calendar),
    settings: Settings = Depends(get_app_settings),
) -> WaitlistEntryResponse:
    entry, position = await _service(uow, calendar, settings).get(user=user, entry_id=entry_id)
    return to_response(entry, position)


@router.delete(
    "/{entry_id}",
    response_model=WaitlistEntryResponse,
    operation_id="cancelWaitlistEntry",
    summary="Отказаться от места в очереди",
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    },
)
async def cancel_waitlist_entry(
    entry_id: int,
    user: User = Depends(get_current_user),
    uow: UnitOfWork = Depends(get_uow),
    calendar: ProductionCalendar = Depends(get_calendar),
    settings: Settings = Depends(get_app_settings),
) -> WaitlistEntryResponse:
    entry = await _service(uow, calendar, settings).cancel(user=user, entry_id=entry_id)
    return to_response(entry, None)
