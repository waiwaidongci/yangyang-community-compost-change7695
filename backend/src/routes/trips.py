"""HTTP API for the compost-station trip-sheet workflow."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query

from src.cache import write_allowed
from src.errors import Problem
from src.security import current_user, require
from src.schemas.trips import CorrectionBatch, CorrectionEntry, CreateTripSheet, SignInput
from src.enums import Role
from src.services import trips as trip_service


router = APIRouter(prefix="/trip-sheets", tags=["Trip sheets"])
run_router = APIRouter(prefix="/runs/{run_id}", tags=["Trip sheets"])


@router.get("")
def list_trip_sheets(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return trip_service.list_sheets(limit, offset)


@router.post("", status_code=201)
def create_trip_sheet(
    data: CreateTripSheet,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"trip-sheet-create:{user['id']}", 60):
        raise Problem(429, "trip_limited", "Trip sheet quota reached.")
    return trip_service.create_sheet(data, user["id"])


@router.get("/{sheet_id}")
def read_trip_sheet(sheet_id: UUID, _user=Depends(current_user)):
    return trip_service.detail(sheet_id)


@router.get("/{sheet_id}/versions")
def list_trip_sheet_versions(sheet_id: UUID, _user=Depends(current_user)):
    return {"sheet_id": sheet_id, "versions": trip_service.versions(sheet_id)}


@router.post("/{sheet_id}/corrections")
@router.post("/{sheet_id}/correction")
def submit_corrections(
    sheet_id: UUID,
    payload: CorrectionBatch | CorrectionEntry,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"trip-correction:{user['id']}", 300):
        raise Problem(429, "correction_limited", "Correction quota reached.")
    entries = payload.records if isinstance(payload, CorrectionBatch) else [payload]
    return trip_service.submit_corrections(sheet_id, entries, user["id"])


@router.post("/{sheet_id}/trips/{trip_no}/sign")
def sign_trip_by_path(
    sheet_id: UUID,
    trip_no: Annotated[int, Path(ge=1, le=10000)],
    data: SignInput | None = None,
    user=Depends(current_user),
):
    if not write_allowed(f"trip-sign:{user['id']}", 600):
        raise Problem(429, "sign_limited", "Sign-off quota reached.")
    note = (data.note or None) if data is not None else None
    return trip_service.sign_trip(sheet_id, trip_no, user["id"], note)


@router.post("/{sheet_id}/sign")
def sign_trip_by_body(
    sheet_id: UUID,
    data: SignInput,
    user=Depends(current_user),
):
    if not write_allowed(f"trip-sign:{user['id']}", 600):
        raise Problem(429, "sign_limited", "Sign-off quota reached.")
    if data.trip_no is None:
        raise Problem(422, "trip_required", "The sign request must include trip_no.")
    return trip_service.sign_trip(sheet_id, data.trip_no, user["id"], data.note or None)


@run_router.post("/trip-sheet", status_code=201)
def create_trip_sheet_for_run(run_id: UUID, user=Depends(require(Role.ANALYST))):
    if not write_allowed(f"trip-sheet-create:{user['id']}", 60):
        raise Problem(429, "trip_limited", "Trip sheet quota reached.")
    return trip_service.create_sheet(CreateTripSheet(run_id=run_id), user["id"])


@run_router.get("/trip-sheet")
def read_trip_sheet_for_run(run_id: UUID, _user=Depends(current_user)):
    return trip_service.for_run(run_id)
