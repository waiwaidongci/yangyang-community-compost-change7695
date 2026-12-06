"""Trip-sheet use cases: create from approved breakpoints, sign trips,
apply late corrections and re-partition under signed-weight constraints."""
from src.database import pool
from src.domain import trips as trip_domain
from src.enums import Verdict
from src.errors import Problem
from src.models import audit, datasets, reviews, runs, trips as trip_model
from src.schemas.trips import CreateTripSheet


# ---------------------------------------------------------------------------
# Read model
# ---------------------------------------------------------------------------

def sheet_view(conn, sheet):
    version = trip_model.latest_version(conn, sheet["id"])
    if version is None:  # pragma: no cover - every sheet is born with v1
        raise Problem(500, "sheet_version_missing", "Trip sheet has no partition version.")
    signoffs = {row["trip_no"]: row for row in trip_model.signoffs(conn, sheet["id"])}
    trips = []
    for trip in version["trips"]:
        signed = signoffs.get(trip["trip_no"])
        trips.append({
            **trip,
            "signed": signed is not None,
            "signed_weight_kg": float(signed["signed_weight_kg"]) if signed else trip.get("signed_weight_kg"),
            "signed_at": signed["created_at"] if signed else None,
            "signed_by": signed["signed_by_name"] if signed else None,
            "signoff_id": signed["id"] if signed else None,
            "sign_note": signed["note"] if signed else None,
        })
    return {
        "id": sheet["id"],
        "run_id": sheet["run_id"],
        "dataset_id": sheet["dataset_id"],
        "window_slots": sheet["window_slots"],
        "state": sheet["state"],
        "version": sheet["current_version"],
        "trip_count": len(trips),
        "signed_count": len(signoffs),
        "signing_paused": sheet["state"] == "suspended",
        "boundaries": version["boundaries"],
        "trips": trips,
        "confirmed_breakpoints": version["confirmed"],
        "objective": version["objective"],
        "last_replan": sheet["last_outcome"],
        "created_by": sheet["created_by"],
        "created_at": sheet["created_at"],
        "updated_at": sheet["updated_at"],
    }


def detail(sheet_id):
    with pool.connection() as conn:
        sheet = trip_model.retrieve(conn, sheet_id)
        if sheet is None:
            raise Problem(404, "trip_sheet_missing", "Trip sheet was not found.")
        return sheet_view(conn, sheet)


def for_run(run_id):
    with pool.connection() as conn:
        sheet = trip_model.get_by_run(conn, run_id)
        if sheet is None:
            raise Problem(404, "trip_sheet_missing", "No trip sheet exists for this run yet.")
        return sheet_view(conn, sheet)


def list_sheets(limit, offset):
    with pool.connection() as conn:
        return trip_model.list_sheets(conn, limit, offset)


def versions(sheet_id):
    with pool.connection() as conn:
        sheet = trip_model.retrieve(conn, sheet_id)
        if sheet is None:
            raise Problem(404, "trip_sheet_missing", "Trip sheet was not found.")
        return trip_model.list_versions(conn, sheet_id)


# ---------------------------------------------------------------------------
# Creation
# ---------------------------------------------------------------------------

def _approved_run(conn, run_id):
    run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    if run["state"] != "succeeded":
        raise Problem(409, "run_not_complete", "Trip sheets require a successful run.")
    review = reviews.retrieve(conn, run_id)
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(409, "release_not_approved", "Trip sheets require reviewer approval of the breakpoints.")
    return run


def _seed_boundaries(seeds):
    """Deduplicate and sort boundary seeds, keeping the strongest strength."""
    strongest: dict[int, float | None] = {}
    for seed in seeds:
        slot = int(seed["slot"])
        strength = seed.get("confirmation_strength")
        if strength is None:
            strongest.setdefault(slot, None)
        elif strongest.get(slot) is None:
            strongest[slot] = float(strength)
        else:
            strongest[slot] = max(float(strongest[slot]), float(strength))
    return sorted(strongest), strongest


def create_sheet(data: CreateTripSheet, actor_id):
    with pool.connection() as conn:
        if data.run_id is not None:
            existing = trip_model.get_by_run(conn, data.run_id)
            if existing is not None:
                return sheet_view(conn, existing)
            run = _approved_run(conn, data.run_id)
            dataset = datasets.retrieve(conn, run["dataset_id"])
            if dataset is None:
                raise Problem(404, "dataset_missing", "Observation batch for the run was not found.")
            rows = dataset["rows"]
            window_slots = int(run["parameters"]["window_slots"])
            confirmed = run["report"]["diagnostics"]["confirmed_boundaries"]
            seeds = [
                {"slot": event["boundary_slot"], "confirmation_strength": event["confirmation_strength"]}
                for event in confirmed
            ]
            source = "approved_run"
            run_id = data.run_id
            dataset_id = run["dataset_id"]
        else:
            if data.dataset_id is None:
                raise Problem(422, "missing_source", "Provide run_id or dataset_id to build a trip sheet.")
            dataset = datasets.retrieve(conn, data.dataset_id)
            if dataset is None:
                raise Problem(404, "dataset_missing", "Observation batch was not found.")
            rows = dataset["rows"]
            window_slots = data.window_slots
            run_id = None
            dataset_id = data.dataset_id
            if data.boundaries is not None:
                seeds = [boundary.model_dump() for boundary in data.boundaries]
                source = "explicit_boundaries"
            else:
                detection = trip_domain.redetect_confirmed(rows, window_slots)
                seeds = detection["confirmed"]
                source = "detected_boundaries"

        try:
            boundary_slots, strength_by_slot = _seed_boundaries(seeds)
            # Validate every boundary against the log before writing anything.
            ledger_slots = {int(row["slot"]) for row in rows}
            for slot in boundary_slots:
                if slot not in ledger_slots:
                    raise ValueError(f"Boundary slot {slot} is absent from the observation log.")
            trips = trip_domain.build_trips(rows, boundary_slots)
        except ValueError as error:
            raise Problem(422, "invalid_boundaries", str(error)) from None

        boundary_payload = [
            {
                "boundary_no": index + 1,
                "slot": slot,
                "current_slot": slot,
                "starts_trip_no": index + 2,
                "uses_confirmed": strength_by_slot.get(slot) is not None,
                "moved": False,
                "confirmation_strength": strength_by_slot.get(slot),
            }
            for index, slot in enumerate(boundary_slots)
        ]
        confirmed_payload = [
            {"slot": slot, "confirmation_strength": trip_domain.canonical_weight(strength)}
            for slot, strength in sorted(strength_by_slot.items())
            if strength is not None
        ]
        total_strength = trip_domain.canonical_weight(
            sum(float(value) for value in strength_by_slot.values() if value is not None)
        )
        objective = {
            "feasible": True,
            "kind": "created",
            "source": source,
            "used_confirmed_boundaries": len(confirmed_payload),
            "total_confirmation_strength": total_strength,
            "moved_boundary_count": 0,
            "trip_count": len(trips),
        }
        outcome = {**objective, "confirmed_breakpoints": confirmed_payload}
        sheet = trip_model.insert_sheet(
            conn,
            run_id=run_id,
            dataset_id=dataset_id,
            window_slots=window_slots,
            working_rows=rows,
            outcome=outcome,
            created_by=actor_id,
        )
        if sheet is None:
            # Lost a concurrent create for the same run; read the winner.
            existing = trip_model.get_by_run(conn, data.run_id)
            if existing is not None:
                return sheet_view(conn, existing)
            raise Problem(409, "trip_sheet_exists", "A trip sheet already exists for this run.")
        trip_model.insert_version(
            conn, sheet["id"], 1, boundary_payload, trips, confirmed_payload, objective
        )
        audit.record(
            conn, actor_id, "trip_sheet.created", sheet["id"],
            {"source": source, "trip_count": len(trips), "boundary_slots": boundary_slots},
        )
        return sheet_view(conn, sheet)


# ---------------------------------------------------------------------------
# Fleet sign-off
# ---------------------------------------------------------------------------

def sign_trip(sheet_id, trip_no, actor_id, note=None):
    with pool.connection() as conn:
        sheet = trip_model.retrieve(conn, sheet_id, lock=True)
        if sheet is None:
            raise Problem(404, "trip_sheet_missing", "Trip sheet was not found.")
        version = trip_model.latest_version(conn, sheet_id)
        trip_count = len(version["trips"])
        if not isinstance(trip_no, int) or trip_no < 1 or trip_no > trip_count:
            raise Problem(404, "trip_missing", f"Trip {trip_no} does not exist on this sheet.")
        existing = trip_model.signoff_for(conn, sheet_id, trip_no)
        if existing is not None:
            # A committed sign-off is immutable and is simply read back.
            return sheet_view(conn, sheet)
        if sheet["state"] == "suspended":
            raise Problem(409, "signing_paused",
                          "The trip sheet is suspended: the latest correction has no reconciled partition.")
        trip = version["trips"][trip_no - 1]
        weight = float(trip["weight_kg"])
        trip_model.insert_signoff(conn, sheet_id, trip_no, weight, actor_id, note)
        audit.record(
            conn, actor_id, "trip_signoff.recorded", sheet_id,
            {"trip_no": trip_no, "signed_weight_kg": weight},
        )
        return sheet_view(conn, sheet)


# ---------------------------------------------------------------------------
# Late corrections and re-partition
# ---------------------------------------------------------------------------

def submit_corrections(sheet_id, entries, actor_id):
    corrections = [entry.model_dump(exclude_none=True) for entry in entries]
    with pool.connection() as conn:
        # Serialize against concurrent sign-offs: whichever transaction takes
        # this row lock first defines the ordering the spec requires.
        sheet = trip_model.retrieve(conn, sheet_id, lock=True)
        if sheet is None:
            raise Problem(404, "trip_sheet_missing", "Trip sheet was not found.")
        version = trip_model.latest_version(conn, sheet_id)
        current_boundaries = [boundary["slot"] for boundary in version["boundaries"]]
        signed = {
            row["trip_no"]: float(row["signed_weight_kg"])
            for row in trip_model.signoffs(conn, sheet_id)
        }
        try:
            plan = trip_domain.replan_after_corrections(
                rows=sheet["working_rows"],
                corrections=corrections,
                current_boundaries=current_boundaries,
                signed=signed,
                window_slots=int(sheet["window_slots"]),
            )
        except ValueError as error:
            raise Problem(422, "invalid_correction", str(error)) from None

        outcome = {
            "feasible": bool(plan["feasible"]),
            "reason": plan["reason"],
            "kind": "correction",
            "trip_count": plan["trip_count"],
            "used_confirmed_boundaries": plan["used_confirmed_count"],
            "total_confirmation_strength": plan["total_confirmation_strength"],
            "moved_boundary_count": plan["moved_boundary_count"],
            "confirmed_breakpoints": plan["confirmed_breakpoints"],
            "detection_metrics": plan.get("detection_metrics"),
        }
        event = trip_model.insert_event(conn, sheet_id, corrections, outcome, actor_id)

        if plan["feasible"]:
            new_version = int(sheet["current_version"]) + 1
            objective = {
                "feasible": True,
                "kind": "correction",
                "used_confirmed_boundaries": plan["used_confirmed_count"],
                "total_confirmation_strength": plan["total_confirmation_strength"],
                "moved_boundary_count": plan["moved_boundary_count"],
                "trip_count": plan["trip_count"],
                "event_id": str(event["id"]),
            }
            trip_model.insert_version(
                conn,
                sheet_id,
                new_version,
                plan["boundaries"],
                plan["trips"],
                plan["confirmed_breakpoints"],
                objective,
            )
            trip_model.activate_version(conn, sheet_id, new_version, plan["corrected_rows"], outcome)
            audit.record(
                conn, actor_id, "trip_sheet.replanned", sheet_id,
                {"version": new_version, "used_confirmed": plan["used_confirmed_count"],
                 "strength": plan["total_confirmation_strength"], "moved": plan["moved_boundary_count"]},
            )
        else:
            # Keep the last effective trip sheet (version and boundaries) but
            # retain the corrected log and pause all new sign-offs.
            trip_model.mark_suspended(conn, sheet_id, plan["corrected_rows"], outcome)
            audit.record(
                conn, actor_id, "trip_sheet.suspended", sheet_id,
                {"reason": plan["reason"], "event_id": str(event["id"])},
            )

        refreshed = trip_model.retrieve(conn, sheet_id)
        view = sheet_view(conn, refreshed)
        return {
            "feasible": bool(plan["feasible"]),
            "reason": plan["reason"],
            "event_id": event["id"],
            "sheet": view,
        }
