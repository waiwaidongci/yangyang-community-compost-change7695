"""Request schemas for the trip-sheet workflow."""
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class BoundarySeed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    slot: int = Field(ge=1, le=99999)
    confirmation_strength: float | None = Field(default=None, ge=0, le=10000)


class CreateTripSheet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Either derive the sheet from an approved run, or supply a dataset plus
    # explicit approved boundaries (the latter also supports offline tests).
    run_id: UUID | None = None
    dataset_id: UUID | None = None
    boundaries: list[BoundarySeed] | None = Field(default=None, max_length=1000)
    window_slots: int = Field(default=9, ge=6, le=12)


class CorrectionEntry(BaseModel):
    """A late correction replacing the row carrying ``slot``."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    slot: int = Field(ge=1, le=99999)
    id: str | None = Field(default=None, min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    shed_air_c: float | None = Field(default=None, ge=-20, le=60)
    shed_rh_pct: float | None = Field(default=None, ge=0, le=100)
    cart_inbound_kg: float | None = Field(default=None, ge=0, le=300)


class CorrectionBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    records: list[CorrectionEntry] = Field(min_length=1, max_length=5000)


class SignInput(BaseModel):
    # The server accumulates and locks the weight; extra client fields (e.g. a
    # fleet-side acknowledged figure) are accepted but never override it.
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    # Used by the body-based /sign alias; the path-based route carries trip_no.
    trip_no: int | None = Field(default=None, ge=1, le=10000)
    note: str | None = Field(default=None, max_length=600)
    signed_weight_kg: float | None = Field(default=None, ge=0, le=10_000_000)
