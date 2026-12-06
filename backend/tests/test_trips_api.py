"""End-to-end API + transaction tests for the trip-sheet workflow.

These require the PostgreSQL/Redis stack (see tests/conftest.py); they skip
automatically when the services are unavailable.
"""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.models import trips as trip_model
from src.schemas.trips import BoundarySeed, CreateTripSheet, CorrectionEntry
from src.services import trips as trip_service


pytestmark = pytest.mark.usefixtures("services", "client", "accounts", "tokens")


def constant_dataset(client, headers, name=None, n=40, kg=10.0):
    import uuid

    rows = [
        {
            "id": f"tt-{uuid.uuid4().hex[:10]}-{i:03d}",
            "slot": i + 1,
            "shed_air_c": 20.0,
            "shed_rh_pct": 50.0,
            "cart_inbound_kg": kg,
        }
        for i in range(n)
    ]
    payload = {"name": name or f"trip-test-{uuid.uuid4().hex[:12]}.csv", "rows": rows}
    response = client.post("/api/compost-station-shift-log", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["id"], rows


def _create_constant_sheet(client, headers, *, boundaries=(10, 20, 30), n=40,
                           window_slots=6, kg=10.0):
    dataset_id, rows = constant_dataset(client, headers, n=n, kg=kg)
    response = client.post(
        "/api/trip-sheets",
        json={"dataset_id": str(dataset_id), "window_slots": window_slots,
              "boundaries": [{"slot": s} for s in boundaries]},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json(), dataset_id, rows


def test_sheet_readback_and_sign_lifecycle(client, tokens):
    headers = tokens["analyst"]
    sheet, _dataset, _rows = _create_constant_sheet(client, headers)
    sheet_id = sheet["id"]

    assert sheet["state"] == "active"
    assert sheet["version"] == 1
    assert sheet["trip_count"] == 4
    assert sheet["signing_paused"] is False
    assert [b["slot"] for b in sheet["boundaries"]] == [10, 20, 30]
    assert [(t["trip_no"], t["start_slot"], t["end_slot"], t["weight_kg"])
            for t in sheet["trips"]] == [
        (1, 1, 9, 90.0),
        (2, 10, 19, 100.0),
        (3, 20, 29, 100.0),
        (4, 30, 40, 110.0),
    ]

    # Read-back via the canonical endpoint.
    read = client.get(f"/api/trip-sheets/{sheet_id}", headers=tokens["reader"])
    assert read.status_code == 200
    assert read.json()["id"] == sheet_id

    # Fleet signs trip 1; the server-computed accumulation is the locked number.
    signed = client.post(f"/api/trip-sheets/{sheet_id}/trips/1/sign", headers=tokens["analyst"])
    assert signed.status_code == 200, signed.text
    body = signed.json()
    assert body["trips"][0]["signed"] is True
    assert body["trips"][0]["signed_weight_kg"] == 90.0
    assert body["trips"][0]["signed_by"] == "trip_test_analyst"
    assert body["signed_count"] == 1

    # Re-signing the same trip is an idempotent read of the immutable sign-off.
    again = client.post(f"/api/trip-sheets/{sheet_id}/trips/1/sign", headers=tokens["analyst"])
    assert again.status_code == 200
    assert again.json()["signed_count"] == 1

    for no, weight in ((2, 100.0), (3, 100.0)):
        response = client.post(f"/api/trip-sheets/{sheet_id}/trips/{no}/sign", headers=tokens["analyst"])
        assert response.status_code == 200, response.text
        assert response.json()["trips"][no - 1]["signed_weight_kg"] == weight
    assert client.get(f"/api/trip-sheets/{sheet_id}", headers=tokens["analyst"]).json()["signed_count"] == 3

    # Reader cannot create sheets; any authenticated role can read.
    forbidden = client.post("/api/trip-sheets", json={"dataset_id": str(_dataset)},
                            headers=tokens["reader"])
    assert forbidden.status_code == 403


def test_infeasible_correction_keeps_sheet_and_pauses_signing(client, tokens):
    headers = tokens["analyst"]
    sheet, _dataset, _rows = _create_constant_sheet(client, headers)
    sheet_id = sheet["id"]
    client.post(f"/api/trip-sheets/{sheet_id}/trips/1/sign", headers=headers)
    client.post(f"/api/trip-sheets/{sheet_id}/trips/2/sign", headers=headers)
    client.post(f"/api/trip-sheets/{sheet_id}/trips/3/sign", headers=headers)

    # Single-slot spike is invisible to the median windows -> zero confirmed
    # breakpoints, so the only option is staying put; trip 1's signed 90 is
    # no longer reproduced (slot 5 moved 10 -> 300).
    correction = client.post(
        f"/api/trip-sheets/{sheet_id}/corrections",
        json={"records": [{"slot": 5, "cart_inbound_kg": 300.0}]},
        headers=headers,
    )
    assert correction.status_code == 200, correction.text
    outcome = correction.json()
    assert outcome["feasible"] is False
    assert outcome["reason"] == "no_feasible_partition"
    assert outcome["sheet"]["state"] == "suspended"
    assert outcome["sheet"]["version"] == 1
    assert outcome["sheet"]["signing_paused"] is True

    read = client.get(f"/api/trip-sheets/{sheet_id}", headers=headers).json()
    # The original trip sheet is retained with its original weights/sign-offs.
    assert [(t["trip_no"], t["weight_kg"]) for t in read["trips"]] == [
        (1, 90.0), (2, 100.0), (3, 100.0), (4, 110.0)]
    assert read["trips"][0]["signed_weight_kg"] == 90.0
    assert read["last_replan"]["confirmed_breakpoints"] == []

    # New sign-offs are paused while the sheet is suspended.
    paused = client.post(f"/api/trip-sheets/{sheet_id}/trips/4/sign", headers=headers)
    assert paused.status_code == 409
    assert paused.json()["code"] == "signing_paused"

    # A correction restoring the original reading reconciles again and resumes.
    restore = client.post(
        f"/api/trip-sheets/{sheet_id}/correction",
        json={"slot": 5, "cart_inbound_kg": 10.0},  # bare single-record shape
        headers=headers,
    )
    assert restore.status_code == 200, restore.text
    assert restore.json()["feasible"] is True
    new_sheet = restore.json()["sheet"]
    assert new_sheet["state"] == "active"
    assert new_sheet["version"] == 2
    assert [(t["trip_no"], t["weight_kg"]) for t in new_sheet["trips"]] == [
        (1, 90.0), (2, 100.0), (3, 100.0), (4, 110.0)]

    sign4 = client.post(f"/api/trip-sheets/{sheet_id}/trips/4/sign", headers=headers)
    assert sign4.status_code == 200, sign4.text
    assert sign4.json()["signed_count"] == 4

    versions = client.get(f"/api/trip-sheets/{sheet_id}/versions", headers=headers).json()
    assert [v["version"] for v in versions["versions"]] == [1, 2]


def test_correction_validation_errors(client, tokens):
    headers = tokens["analyst"]
    sheet, _d, _r = _create_constant_sheet(client, headers)
    missing_slot = client.post(
        f"/api/trip-sheets/{sheet['id']}/corrections",
        json={"records": [{"slot": 999, "cart_inbound_kg": 1.0}]},
        headers=headers,
    )
    assert missing_slot.status_code == 422
    assert missing_slot.json()["code"] == "invalid_correction"

    bad_range = client.post(
        f"/api/trip-sheets/{sheet['id']}/corrections",
        json={"records": [{"slot": 2, "cart_inbound_kg": 999.0}]},
        headers=headers,
    )
    assert bad_range.status_code == 422


def test_create_requires_source_and_existing_run(client, tokens):
    headers = tokens["analyst"]
    neither = client.post("/api/trip-sheets", json={}, headers=headers)
    assert neither.status_code == 422

    missing_run = client.post(
        "/api/trip-sheets", json={"run_id": "00000000-0000-0000-0000-000000000001"},
        headers=headers,
    )
    assert missing_run.status_code == 404
    assert missing_run.json()["code"] == "run_missing"

    missing_sheet = client.get(
        "/api/runs/00000000-0000-0000-0000-000000000001/trip-sheet", headers=tokens["reader"])
    assert missing_sheet.status_code == 404


def test_run_based_sheet_uses_approved_confirmed_breakpoints(client, tokens):
    from src.domain.fixture import sample_rows
    from src.services.compute import process_one

    rows = sample_rows()
    response = client.post(
        "/api/compost-station-shift-log",
        json={"name": f"trip-run-api-{threading.get_ident()}-{len(rows)}.csv", "rows": rows},
        headers=tokens["analyst"],
    )
    assert response.status_code == 201, response.text
    dataset_id = response.json()["id"]

    submitted = client.post("/api/runs", json={"dataset_id": str(dataset_id)},
                             headers=tokens["analyst"])
    assert submitted.status_code == 202, submitted.text
    run_id = submitted.json()["id"]

    # No worker process in tests; drive the lease worker until this run settles.
    from src.database import pool as _pool
    from src.models import runs as _run_model
    job = None
    for _ in range(20):
        process_one()
        with _pool.connection() as conn:
            job = _run_model.retrieve(conn, run_id)
        if job["state"] in ("succeeded", "failed"):
            break
    assert job["state"] == "succeeded", job.get("failure")

    review = client.put(
        f"/api/runs/{run_id}/review",
        json={"verdict": "approve", "note": "Holdout confirmation share meets the 0.67 gate."},
        headers=tokens["reviewer"],
    )
    assert review.status_code == 200, review.text

    created = client.post(f"/api/runs/{run_id}/trip-sheet", headers=tokens["analyst"])
    assert created.status_code == 201, created.text
    sheet = created.json()
    assert [b["slot"] for b in sheet["boundaries"]] == [46, 89, 136]
    assert sheet["trip_count"] == 4

    read = client.get(f"/api/runs/{run_id}/trip-sheet", headers=tokens["reader"])
    assert read.status_code == 200
    assert read.json()["id"] == sheet["id"]

    # Creating again for the same run returns the same sheet.
    again = client.post(f"/api/runs/{run_id}/trip-sheet", headers=tokens["analyst"])
    assert again.status_code == 201
    assert again.json()["id"] == sheet["id"]


def test_body_sign_alias_extra_fields_list_and_404(client, tokens):
    headers = tokens["analyst"]
    sheet, _d, _r = _create_constant_sheet(client, headers, boundaries=(15,), n=40)
    sid = sheet["id"]

    # Body-based alias with trip_no plus an unrecognized fleet figure.
    body_sign = client.post(
        f"/api/trip-sheets/{sid}/sign",
        json={"trip_no": 1, "note": "fleet confirmed", "signed_weight_kg": 999.0, "extra": "x"},
        headers=headers,
    )
    assert body_sign.status_code == 200, body_sign.text
    # Server accumulation is authoritative: boundary 15 -> trip 1 = slots 1..14.
    assert body_sign.json()["trips"][0]["signed_weight_kg"] == 140.0
    assert body_sign.json()["trips"][0]["sign_note"] == "fleet confirmed"

    missing_trip = client.post(f"/api/trip-sheets/{sid}/sign", json={"note": "no trip"}, headers=headers)
    assert missing_trip.status_code == 422

    not_found = client.get("/api/trip-sheets/00000000-0000-0000-0000-000000000001", headers=tokens["reader"])
    assert not_found.status_code == 404
    assert not_found.json()["code"] == "trip_sheet_missing"

    listed = client.get("/api/trip-sheets?limit=100", headers=tokens["reader"])
    assert listed.status_code == 200
    assert any(item["id"] == sid for item in listed.json())
    # List summaries must not carry the full working-row snapshot.
    assert all("working_rows" not in item for item in listed.json())


def test_concurrent_sign_and_correction_follow_commit_order(accounts):
    """The row lock serializes sign vs correction; both orderings are valid
    per the spec and the final sheet must be internally consistent."""
    from src.database import pool
    from src.services.datasets import ingest
    from src.schemas.datasets import DatasetInput

    rows = [
        {"id": f"race-{i:03d}", "slot": i + 1, "shed_air_c": 20.0,
         "shed_rh_pct": 50.0, "cart_inbound_kg": 10.0}
        for i in range(40)
    ]
    dataset = ingest(DatasetInput(name=f"trip-race-{threading.get_ident()}-{len(rows)}.csv", rows=rows),
                      accounts["analyst_id"])
    sheet = trip_service.create_sheet(
        CreateTripSheet(dataset_id=dataset["id"], window_slots=6,
                         boundaries=[BoundarySeed(slot=20)]),
        accounts["analyst_id"],
    )
    sheet_id = sheet["id"]
    barrier = threading.Barrier(2)
    errors = []

    def sign():
        try:
            barrier.wait(timeout=10)
            return trip_service.sign_trip(sheet_id, 1, accounts["analyst_id"])
        except Exception as exc:  # noqa: BLE001 - recorded for assertion
            errors.append(("sign", exc))
            return None

    def correct():
        try:
            barrier.wait(timeout=10)
            return trip_service.submit_corrections(
                sheet_id, [CorrectionEntry(slot=5, cart_inbound_kg=300.0)],
                accounts["analyst_id"],
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(("correct", exc))
            return None

    with ThreadPoolExecutor(max_workers=2) as pool_exec:
        future_sign = pool_exec.submit(sign)
        future_correct = pool_exec.submit(correct)
        sign_result = future_sign.result(timeout=30)
        correction_result = future_correct.result(timeout=30)

    assert not errors, errors
    assert sign_result is not None and correction_result is not None

    with pool.connection() as conn:
        signoffs = trip_model.signoffs(conn, sheet_id)
    assert len(signoffs) == 1
    locked_weight = float(signoffs[0]["signed_weight_kg"])

    final = trip_service.detail(sheet_id)
    if final["state"] == "suspended":
        # Sign committed first: its original 190 kg is honored and the rejected
        # replan kept version 1.
        assert final["version"] == 1
        assert locked_weight == pytest.approx(190.0, abs=1e-9)
        assert final["trips"][0]["weight_kg"] == 190.0
    else:
        # Correction committed first: the new (feasible) sheet is version 2
        # with the spike absorbed into trip 1, and the sign used that total.
        assert final["version"] == 2
        assert final["state"] == "active"
        assert locked_weight == pytest.approx(480.0, abs=1e-9)
        assert final["trips"][0]["weight_kg"] == 480.0
        assert final["trips"][0]["signed_weight_kg"] == 480.0


def test_concurrent_duplicate_sign_creates_one_signoff(accounts):
    from src.database import pool
    from src.services.datasets import ingest
    from src.schemas.datasets import DatasetInput

    rows = [
        {"id": f"dup-{i:03d}", "slot": i + 1, "shed_air_c": 20.0,
         "shed_rh_pct": 50.0, "cart_inbound_kg": 10.0}
        for i in range(40)
    ]
    dataset = ingest(DatasetInput(name=f"trip-dup-{threading.get_ident()}-{len(rows)}.csv", rows=rows),
                     accounts["analyst_id"])
    sheet = trip_service.create_sheet(
        CreateTripSheet(dataset_id=dataset["id"], window_slots=6,
                         boundaries=[BoundarySeed(slot=15)]),
        accounts["analyst_id"],
    )
    sheet_id = sheet["id"]
    barrier = threading.Barrier(2)

    def do_sign():
        barrier.wait(timeout=10)
        return trip_service.sign_trip(sheet_id, 1, accounts["analyst_id"])

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(do_sign), executor.submit(do_sign)]
        results = [future.result(timeout=30) for future in futures]

    assert all(r is not None for r in results)
    with pool.connection() as conn:
        signoffs = trip_model.signoffs(conn, sheet_id)
    assert len(signoffs) == 1
    # Boundary slot 15 belongs to trip 2; trip 1 covers slots 1..14.
    assert float(signoffs[0]["signed_weight_kg"]) == pytest.approx(140.0, abs=1e-9)
