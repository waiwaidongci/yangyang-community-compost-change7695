"""Unit tests for the trip-sheet partition/reconciliation engine."""
import math

import pytest

from src.domain import trips
from src.domain.trip_sheet import repartition, plan_trip_sheet


def row(slot, kg=10.0, **over):
    data = {"id": f"r-{slot}", "slot": slot, "shed_air_c": 20.0,
            "shed_rh_pct": 50.0, "cart_inbound_kg": kg}
    data.update(over)
    return data


def constant_rows(n=12, kg=10.0, start=1):
    return [row(start + i, kg) for i in range(n)]


# ---------------------------------------------------------------------------
# Convention and accumulation
# ---------------------------------------------------------------------------

def test_breakpoint_slot_belongs_to_later_trip():
    rows = constant_rows(180, kg=1.0)
    built = trips.build_trips(rows, [46, 89, 136])
    assert [(t["trip_no"], t["start_slot"], t["end_slot"], t["weight_kg"]) for t in built] == [
        (1, 1, 45, 45.0),
        (2, 46, 88, 43.0),
        (3, 89, 135, 47.0),
        (4, 136, 180, 45.0),
    ]


def test_weight_accumulation_uses_decimal_exact_inputs():
    rows = [row(1, 0.1), row(2, 0.2), row(3, 0.3)]
    built = trips.build_trips(rows, [3])
    # Boundary slot 3 belongs to trip 2; trip 1 covers slots 1-2.
    assert built[0]["weight_kg"] == pytest.approx(0.3, abs=1e-9)
    assert built[1]["weight_kg"] == 0.3


def test_single_trip_covers_every_slot():
    rows = constant_rows(5)
    plan = trips.solve_partition(rows=rows, current_boundaries=[], confirmed=[], signed={1: 50})
    assert plan["feasible"] is True
    assert plan["trip_count"] == 1
    assert plan["trips"][0]["weight_kg"] == 50.0


def test_single_trip_signed_mismatch_is_infeasible():
    plan = trips.solve_partition(rows=constant_rows(5), current_boundaries=[],
                                 confirmed=[], signed={1: 49})
    assert plan["feasible"] is False
    assert plan["reason"] == "signed_weight_mismatch"


# ---------------------------------------------------------------------------
# Corrections
# ---------------------------------------------------------------------------

def test_correction_replaces_by_original_slot():
    rows = constant_rows(6)
    updated = trips.apply_corrections(rows, [{"slot": 3, "cart_inbound_kg": 99.0}])
    assert updated[2]["cart_inbound_kg"] == 99.0
    assert updated[2]["slot"] == 3
    assert rows[2]["cart_inbound_kg"] == 10.0  # original untouched


def test_correction_can_merge_partial_fields_and_preserve_id():
    rows = constant_rows(4)
    updated = trips.apply_corrections(rows, [{"slot": 2, "shed_air_c": 31.5}])
    assert updated[1]["shed_air_c"] == 31.5
    assert updated[1]["cart_inbound_kg"] == 10.0
    assert updated[1]["id"] == "r-2"


def test_correction_unknown_slot_rejected():
    with pytest.raises(ValueError, match="unknown original slot"):
        trips.apply_corrections(constant_rows(3), [{"slot": 99, "cart_inbound_kg": 1}])


# ---------------------------------------------------------------------------
# Solver objectives and constraints
# ---------------------------------------------------------------------------

def base_scenario():
    rows = constant_rows(12)  # slots 1..12, 10 kg each
    confirmed = [
        {"slot": 5, "confirmation_strength": 9.0},
        {"slot": 9, "confirmation_strength": 7.0},
        {"slot": 4, "confirmation_strength": 3.0},
    ]
    return rows, [4, 8], confirmed


def test_stay_partition_reconciles_all_signed_trips():
    rows, cur, confirmed = base_scenario()
    plan = trips.solve_partition(rows=rows, current_boundaries=cur, confirmed=confirmed,
                                 signed={1: 30, 2: 40, 3: 50})
    assert plan["feasible"] is True
    assert [b["slot"] for b in plan["boundaries"]] == [4, 8]
    assert [t["weight_kg"] for t in plan["trips"]] == [30.0, 40.0, 50.0]
    # Boundary 4 is itself a confirmed slot this round -> counts as used.
    assert plan["used_confirmed_count"] == 1
    assert plan["total_confirmation_strength"] == 3.0


def test_move_absorbs_correction_and_maximizes_strength():
    rows, cur, confirmed = base_scenario()
    corrected = [dict(r) for r in rows]
    corrected[3]["cart_inbound_kg"] = 0.0  # slot 4: 10 -> 0
    plan = trips.solve_partition(
        rows=corrected, current_boundaries=cur, confirmed=confirmed,
        signed={1: 30, 2: 40},  # trip 3 unsigned
    )
    assert plan["feasible"] is True
    # Two feasible optima use two confirmed slots: (4,9) strength 10 vs
    # (5,9) strength 16 -> the strength tie-break picks (5,9).
    assert [b["slot"] for b in plan["boundaries"]] == [5, 9]
    assert plan["used_confirmed_count"] == 2
    assert plan["total_confirmation_strength"] == 16.0
    assert plan["moved_boundary_count"] == 2
    assert [(t["trip_no"], t["start_slot"], t["end_slot"], t["weight_kg"]) for t in plan["trips"]] == [
        (1, 1, 4, 30.0),
        (2, 5, 8, 40.0),
        (3, 9, 12, 40.0),
    ]


def test_all_signed_makes_same_correction_infeasible():
    rows, cur, confirmed = base_scenario()
    corrected = [dict(r) for r in rows]
    corrected[3]["cart_inbound_kg"] = 0.0
    plan = trips.solve_partition(
        rows=corrected, current_boundaries=cur, confirmed=confirmed,
        signed={1: 30, 2: 40, 3: 50},
    )
    assert plan["feasible"] is False
    assert plan["reason"] == "no_feasible_partition"
    assert plan["boundaries"] is None and plan["trips"] is None
    # The fresh detection set is still reported for the caller.
    assert {c["slot"] for c in plan["confirmed_breakpoints"]} == {4, 5, 9}


def test_equal_strength_sum_tie_uses_lexicographic_order():
    rows = constant_rows(13)  # slots 1..13
    confirmed = [
        {"slot": 4, "confirmation_strength": 1000.0},
        {"slot": 5, "confirmation_strength": 1.0},
        {"slot": 8, "confirmation_strength": 1.0},
        {"slot": 9, "confirmation_strength": 1.0},
    ]
    # Every increasing pair drawn from the confirmed set uses two confirmed
    # boundaries.  The pairs (4,5), (4,8), (4,9) all sum to 1001 (slot 4's
    # strength dominates); the deterministic tie-break picks the lex-smallest.
    plan = trips.solve_partition(rows=rows, current_boundaries=[4, 8],
                                 confirmed=confirmed, signed={})
    assert plan["used_confirmed_count"] == 2
    assert [b["slot"] for b in plan["boundaries"]] == [4, 5]
    assert plan["total_confirmation_strength"] == 1001.0


def test_constraint_pins_boundary_even_when_objective_prefers_other():
    rows = constant_rows(13, kg=1.0)
    confirmed = [{"slot": 4, "confirmation_strength": 1},
                 {"slot": 5, "confirmation_strength": 100},
                 {"slot": 8, "confirmation_strength": 1},
                 {"slot": 9, "confirmation_strength": 100}]
    # Signed trip 1 weighs 4 -> its cut must be at slot 5 (four slots before).
    plan = trips.solve_partition(rows=rows, current_boundaries=[4, 8],
                                 confirmed=confirmed, signed={1: 4})
    assert plan["feasible"] is True
    assert plan["boundaries"][0]["slot"] == 5


def test_strength_tie_uses_lexicographic_determinism():
    rows = constant_rows(11)
    confirmed = [{"slot": 5, "confirmation_strength": 10.0},
                 {"slot": 7, "confirmation_strength": 10.0}]
    plan = trips.solve_partition(rows=rows, current_boundaries=[6],
                                 confirmed=confirmed, signed={})
    assert plan["boundaries"][0]["slot"] == 5  # lex-smallest on tied strength


def test_confirmed_mapping_input_accepted():
    plan = repartition(rows=constant_rows(11), current_boundaries=[6],
                       confirmed={5: 10.0, 7: 20.0}, signed={})
    assert plan["boundaries"][0]["slot"] == 7
    assert plan["total_confirmation_strength"] == 20.0


def test_trip_count_and_order_never_change():
    rows, cur, confirmed = base_scenario()
    plan = trips.solve_partition(rows=rows, current_boundaries=cur, confirmed=confirmed,
                                 signed={})
    assert plan["trip_count"] == 3
    assert [t["trip_no"] for t in plan["trips"]] == [1, 2, 3]
    slots_chosen = [b["slot"] for b in plan["boundaries"]]
    assert slots_chosen == sorted(slots_chosen)
    assert len(slots_chosen) == len(cur)


def test_invalid_current_boundaries_raise():
    with pytest.raises(ValueError):
        trips.solve_partition(rows=constant_rows(10), current_boundaries=[8, 4],
                              confirmed=[], signed={})
    with pytest.raises(ValueError):
        trips.solve_partition(rows=constant_rows(10), current_boundaries=[99],
                              confirmed=[], signed={})
    with pytest.raises(ValueError):
        trips.solve_partition(rows=constant_rows(10), current_boundaries=[4],
                              confirmed=[{"slot": 99, "strength": 1}], signed={})


def test_signed_amount_uses_tolerance_for_float_noise():
    rows = [row(i, 0.1 + 0.2) for i in range(1, 6)]  # float noise
    plan = trips.solve_partition(rows=rows, current_boundaries=[], confirmed=[],
                                 signed={1: 1.5})  # 5 * 0.30000000000000004
    assert plan["feasible"] is True


# ---------------------------------------------------------------------------
# Detection bridge on the deterministic fixture
# ---------------------------------------------------------------------------

def test_replan_on_seed_fixture_structure():
    from src.domain.fixture import sample_rows

    rows = sample_rows()
    original = plan_trip_sheet(rows, [46, 89, 136])
    signed = {t["trip_no"]: t["weight_kg"] for t in original}
    result = trips.replan_after_corrections(
        rows=rows,
        corrections=[{"slot": 10, "cart_inbound_kg": 120.0}],
        current_boundaries=[46, 89, 136],
        signed=signed,
        window_slots=9,
    )
    assert result["trip_count"] == 4
    assert result["reason"] in (None, "no_feasible_partition", "signed_weight_mismatch")
    assert isinstance(result["confirmed_breakpoints"], list)
    if result["feasible"]:
        assert len(result["boundaries"]) == 3
        assert all(b["slot"] in {c["slot"] for c in result["confirmed_breakpoints"]}
                   or not b["uses_confirmed"] for b in result["boundaries"])
        for trip in result["trips"]:
            if trip["signed"]:
                assert trip["reconciles"]
                assert math.isclose(trip["weight_kg"], trip["signed_weight_kg"], abs_tol=1e-6)
