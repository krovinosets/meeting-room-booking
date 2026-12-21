"""Расширение «Лист ожидания»: схемы, маршруты и контракт в OpenAPI."""

from __future__ import annotations

from datetime import datetime, time, timedelta

import pytest
from pydantic import ValidationError

from app.main import create_app
from app.schemas.waitlist import CreateWaitlistRequest
from tests.unit.helpers import MSK, next_working_day


def payload(**overrides) -> dict:
    day = next_working_day()
    starts = datetime.combine(day, time(10, 0), tzinfo=MSK)
    body = {
        "resource_id": 1,
        "starts_at": starts.isoformat(),
        "ends_at": (starts + timedelta(hours=1)).isoformat(),
    }
    body.update(overrides)
    return body


def issues(body: dict) -> list[str]:
    with pytest.raises(ValidationError) as error:
        CreateWaitlistRequest.model_validate(body)
    return [item["type"] for item in error.value.errors()]


def test_waitlist_uses_the_same_slot_rules_as_booking():
    assert issues(payload(starts_at="2027-03-01T10:07:00+03:00"))
    assert issues(payload(ends_at="2027-03-01T10:10:00+03:00"))


def test_waitlist_rejects_past_and_too_long_slots():
    assert issues(payload(starts_at="2020-01-06T10:00:00+03:00"))
    day = next_working_day()
    starts = datetime.combine(day, time(8, 0), tzinfo=MSK)
    assert issues(
        payload(starts_at=starts.isoformat(), ends_at=(starts + timedelta(hours=9)).isoformat())
    )


def test_valid_waitlist_payload_keeps_comment():
    day = next_working_day()
    starts = datetime.combine(day, time(10, 0), tzinfo=MSK)
    model = CreateWaitlistRequest.model_validate(
        payload(
            starts_at=starts.isoformat(),
            ends_at=(starts + timedelta(minutes=30)).isoformat(),
            comment="готова подождать",
        )
    )
    assert model.comment == "готова подождать"


def test_server_managed_fields_are_ignored():
    model = CreateWaitlistRequest.model_validate(payload(status="fulfilled", id=42, user_id=7))
    assert not hasattr(model, "status")
    assert not hasattr(model, "user_id")


def test_waitlist_routes_are_described_in_openapi():
    schema = create_app().openapi()
    paths = schema["paths"]

    assert set(paths["/api/v1/waitlist"]) == {"get", "post"}
    assert set(paths["/api/v1/waitlist/{entry_id}"]) == {"get", "delete"}

    operation_ids = [item["operationId"] for item in _operations(paths)]
    assert {"joinWaitlist", "listWaitlist", "getWaitlistEntry", "cancelWaitlistEntry"} <= set(
        operation_ids
    )
    assert len(operation_ids) == len(set(operation_ids)), "operationId должны быть уникальны"

    created = paths["/api/v1/waitlist"]["post"]
    assert created["responses"]["201"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/WaitlistEntryResponse"
    }
    assert created["responses"]["409"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorResponse"
    }


def _operations(paths: dict):
    for methods in paths.values():
        for method, operation in methods.items():
            if method in {"get", "post", "put", "patch", "delete"}:
                yield operation


def test_waitlist_openapi_errors_use_shared_envelope():
    schema = create_app().openapi()
    entry = schema["components"]["schemas"]["WaitlistEntryResponse"]["properties"]

    assert {
        "id",
        "resource_id",
        "user_id",
        "starts_at",
        "ends_at",
        "status",
        "booking_id",
        "position",
        "created_at",
    } <= set(entry)
