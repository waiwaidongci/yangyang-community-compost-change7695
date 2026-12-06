"""Trip-sheet partitioning around approved change-point breakpoints.

Business rules (community compost station handoff):

* Approved (holdout-confirmed) breakpoints split the ordered inbound log into
  transport trips.  A breakpoint *slot belongs to the later trip*: if a
  boundary sits at slot ``b``, the earlier trip ends at ``b - 1`` and the
  later trip starts at ``b``.
* Each trip's kg total is the sum of ``cart_inbound_kg`` over its slots and
  is handed to the fleet for sign-off.  A signed trip records a locked
  weight that later re-partitions must reproduce from the corrected readings.
* Late correction records replace the row at their **original slot**; after
  replacement the breakpoints are detected again.  The number of trips and
  their order never change.
* Every boundary may either stay at its current slot or move to one of this
  round's confirmed breakpoints.
* Among partitions whose recomputed signed-trip weights still equal the
  signed amounts, prefer the one using the most of this round's confirmed
  breakpoints; ties are broken by the largest total confirmation strength.
* When no partition reconciles every signed trip, the caller keeps the last
  effective sheet and suspends new sign-offs.

The solver in this module is deliberately framework-free (standard library
only) so the reconciliation logic can be exercised directly by tests.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping, Sequence

#: Two canonical kg totals that differ by at most this are considered equal.
#: Inputs are kilogram readings with at most a few decimals; float noise from
#: summing thousands of rows stays far below 1e-6.
WEIGHT_TOLERANCE = 1e-6

WEIGHT_FIELD = "cart_inbound_kg"


# ---------------------------------------------------------------------------
# Weight ledger
# ---------------------------------------------------------------------------

def canonical_weight(value: Decimal | float | int) -> float:
    """Round an accumulated kilogram total to the project's 6-decimal canon."""
    if isinstance(value, Decimal):
        return round(float(value), 6)
    return round(float(value), 6)


def _as_decimal(value: Any) -> Decimal:
    # ``str`` on a float yields its shortest round-trip representation, which
    # is the decimal reading the caller actually supplied (and what JSON
    # round-tripping preserves).
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


class WeightLedger:
    """Ordered slots with exact-decimal prefix sums for the weight channel."""

    def __init__(self, rows: Sequence[Mapping[str, Any]], field: str = WEIGHT_FIELD):
        self.rows = sorted(rows, key=lambda row: int(row["slot"]))
        if any(int(left["slot"]) == int(right["slot"])
               for left, right in zip(self.rows, self.rows[1:])):
            raise ValueError("Trip slots must be unique within a sheet.")
        self.field = field
        self.slots: list[int] = [int(row["slot"]) for row in self.rows]
        self.index: dict[int, int] = {slot: i for i, slot in enumerate(self.slots)}
        self.prefix: list[Decimal] = [Decimal(0)]
        for row in self.rows:
            self.prefix.append(self.prefix[-1] + _as_decimal(row[field]))

    def segment_decimal(self, lo: int, hi: int) -> Decimal:
        """Sum of weights at zero-based indices ``[lo, hi)``."""
        return self.prefix[hi] - self.prefix[lo]

    def segment_weight(self, lo: int, hi: int) -> float:
        return canonical_weight(self.segment_decimal(lo, hi))

    def total_weight(self) -> float:
        return canonical_weight(self.prefix[-1])


def weights_match(actual: float, expected: float | int | None) -> bool:
    """Equality used for the immutable signed-trip constraint."""
    if expected is None:
        return True
    return abs(float(actual) - float(expected)) <= WEIGHT_TOLERANCE


# ---------------------------------------------------------------------------
# Corrections
# ---------------------------------------------------------------------------

def apply_corrections(
    rows: Sequence[Mapping[str, Any]],
    corrections: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Replace rows by their original slot and return a new row list.

    Each correction is keyed by ``slot``.  Provided measurement/id fields
    overwrite the matching row; fields omitted from a correction are kept.
    Corrections targeting an unknown slot are rejected because a late record
    must correct an existing original slot.
    """
    updated = [dict(row) for row in rows]
    by_slot = {int(row["slot"]): row for row in updated}
    for correction in corrections:
        slot = int(correction["slot"])
        if slot not in by_slot:
            raise ValueError(f"Correction references unknown original slot {slot}.")
        target = by_slot[slot]
        for key in ("id", "shed_air_c", "shed_rh_pct", WEIGHT_FIELD):
            if key in correction and correction[key] is not None:
                target[key] = correction[key]
    updated.sort(key=lambda row: int(row["slot"]))
    return updated


def confirmed_map(confirmed: Sequence[Mapping[str, Any]]) -> dict[int, float]:
    """Map confirmed breakpoint slot -> confirmation strength."""
    result: dict[int, float] = {}
    for event in confirmed or ():
        slot = int(event["slot"])
        strength = float(event.get("confirmation_strength") or 0.0)
        # A slot should appear once; keep the strongest report if it repeats.
        result[slot] = max(result.get(slot, 0.0), strength)
    return result


# ---------------------------------------------------------------------------
# Trip construction
# ---------------------------------------------------------------------------

def trip_bounds(slots: Sequence[int], boundaries: Sequence[int]) -> list[dict[str, Any]]:
    """Return per-trip inclusive slot ranges and zero-based index bounds.

    Boundary ``b`` is the first slot of the later trip (breakpoint slot goes
    to the later trip).  With boundaries ``[b1, ..., b_{T-1}]``::

        trip 1 : slots before b1
        trip k : from b_{k-1} (inclusive) to b_k (exclusive)
        trip T : from b_{T-1} (inclusive) through the last slot
    """
    slots = list(slots)
    position = {slot: i for i, slot in enumerate(slots)}
    count = len(boundaries) + 1
    result: list[dict[str, Any]] = []
    for trip_no in range(1, count + 1):
        lo = 0 if trip_no == 1 else position[int(boundaries[trip_no - 2])]
        hi = position[int(boundaries[trip_no - 1])] if trip_no < count else len(slots)
        result.append({
            "trip_no": trip_no,
            "start_slot": slots[lo],
            "end_slot": slots[hi - 1],
            "lo_index": lo,
            "hi_index": hi,
        })
    return result


def trip_ranges(slots: Sequence[int], boundaries: Sequence[int]) -> list[dict[str, int]]:
    """Inclusive ``[start_slot, end_slot]`` ranges for :func:`trip_bounds`."""
    return [
        {"trip_no": item["trip_no"], "start_slot": item["start_slot"], "end_slot": item["end_slot"]}
        for item in trip_bounds(slots, boundaries)
    ]


def build_trips(
    rows: Sequence[Mapping[str, Any]],
    boundaries: Sequence[int],
    signed: Mapping[int, float] | None = None,
) -> list[dict[str, Any]]:
    """Build the ordered trip snapshots (ranges plus accumulated weights)."""
    ledger = WeightLedger(rows)
    bounds = trip_bounds(ledger.slots, list(boundaries))
    trips: list[dict[str, Any]] = []
    for bound in bounds:
        number = bound["trip_no"]
        weight = ledger.segment_weight(bound["lo_index"], bound["hi_index"])
        signed_weight = None if signed is None else signed.get(number)
        trips.append({
            "trip_no": number,
            "start_slot": bound["start_slot"],
            "end_slot": bound["end_slot"],
            "weight_kg": weight,
            "signed_weight_kg": (canonical_weight(signed_weight) if signed_weight is not None else None),
            "signed": signed_weight is not None,
            "reconciles": weights_match(weight, signed_weight),
        })
    return trips


# ---------------------------------------------------------------------------
# Re-partition solver
# ---------------------------------------------------------------------------

def _rank(path: Mapping[str, Any]) -> tuple[Any, ...]:
    """Spec objective, then a deterministic lexicographic slot tie-break."""
    return (
        -int(path["used_confirmed"]),
        -float(path["total_strength"]),
        tuple(int(slot) for slot in path["cuts"]),
    )


def solve_partition(
    *,
    rows: Sequence[Mapping[str, Any]],
    current_boundaries: Sequence[int],
    confirmed: Sequence[Mapping[str, Any]] | Mapping[int, float],
    signed: Mapping[int, float] | None = None,
) -> dict[str, Any]:
    """Find the optimal feasible boundary vector for the corrected log.

    Parameters
    ----------
    rows:
        Current (corrected) observations in any order; sorted internally.
    current_boundaries:
        Slots of the effective sheet's ``T - 1`` boundaries in trip order.
        Each is the "stay in place" option for that boundary.
    confirmed:
        This round's confirmed breakpoints, either records with
        ``slot``/``confirmation_strength`` or a ``slot -> strength`` map.
    signed:
        Mapping of 1-based trip number to the locked signed kg total.
        Only signed trips impose equality constraints.

    Returns a result dict with ``feasible`` and, on success, the chosen
    boundaries, trips and objective statistics.
    """
    signed = dict(signed or {})
    if isinstance(confirmed, Mapping):
        strength_by_slot = {int(k): float(v) for k, v in confirmed.items()}
    else:
        strength_by_slot = confirmed_map(confirmed)

    ledger = WeightLedger(rows)
    slots = ledger.slots
    n = len(slots)
    stays = [int(b) for b in current_boundaries]
    trip_count = len(stays) + 1

    # Validate the fixed trip structure and every candidate slot.
    if any(stays[i] >= stays[i + 1] for i in range(len(stays) - 1)):
        raise ValueError("Current boundaries must be strictly increasing.")
    for slot in stays:
        if slot not in ledger.index:
            raise ValueError(f"Current boundary slot {slot} is absent from the log.")
    for slot in strength_by_slot:
        if slot not in ledger.index:
            raise ValueError(f"Confirmed breakpoint slot {slot} is absent from the log.")

    def trip_weight(lo: int, hi: int) -> float:
        return ledger.segment_weight(lo, hi)

    # One trip only: there are no boundaries to move; reconcile the whole log.
    if trip_count == 1:
        total = ledger.total_weight()
        ok = weights_match(total, signed.get(1))
        trips = [{
            "trip_no": 1,
            "start_slot": slots[0],
            "end_slot": slots[-1],
            "weight_kg": total,
            "signed_weight_kg": canonical_weight(signed[1]) if 1 in signed else None,
            "signed": 1 in signed,
            "reconciles": ok,
        }]
        return {
            "feasible": ok,
            "reason": None if ok else "signed_weight_mismatch",
            "trip_count": 1,
            "boundaries": [],
            "trips": trips if ok else None,
            "used_confirmed_count": 0,
            "total_confirmation_strength": 0.0,
            "moved_boundary_count": 0,
            "confirmed_breakpoints": _confirmed_records(strength_by_slot),
        }

    # Per-boundary options: stay first, then every current confirmed slot.
    options: list[list[int]] = []
    for k, stay in enumerate(stays):
        opts = [stay]
        for slot in sorted(strength_by_slot, key=lambda s: (-strength_by_slot[s], s)):
            if slot != stay and slot not in opts:
                opts.append(slot)
        options.append(opts)

    # DP layers.  A state is (boundary index k, chosen slot index i) and we
    # retain the best partial path reaching it: future constraints depend
    # only on the chosen position, while the objective is additive.
    #
    # State value: {"cuts": [slots...], "positions": [indices...],
    #               "used_confirmed": int, "total_strength": float,
    #               "moved": int}
    layers: list[dict[int, dict[str, Any]]] = []

    for k in range(len(stays)):
        layer: dict[int, dict[str, Any]] = {}
        stay = stays[k]
        for slot in options[k]:
            i = ledger.index[slot]
            uses = slot in strength_by_slot
            contribution_strength = strength_by_slot.get(slot, 0.0) if uses else 0.0
            path: dict[str, Any] | None = None

            if k == 0:
                # Trip 1 spans indices [0, i); its signed total is constrained.
                if 1 in signed and not weights_match(trip_weight(0, i), signed[1]):
                    continue
                path = {
                    "cuts": [slot], "positions": [i],
                    "used_confirmed": int(uses),
                    "total_strength": float(contribution_strength),
                    "moved": int(slot != stay),
                }
            else:
                # Trip k+1 (1-based number k+1) spans [prev_i, i).
                trip_no = k + 1
                for prev_i, prev_path in layers[k - 1].items():
                    if prev_i >= i:
                        continue  # boundaries must stay strictly ordered
                    if trip_no in signed and not weights_match(
                        trip_weight(prev_i, i), signed[trip_no]
                    ):
                        continue
                    candidate = {
                        "cuts": prev_path["cuts"] + [slot],
                        "positions": prev_path["positions"] + [i],
                        "used_confirmed": prev_path["used_confirmed"] + int(uses),
                        "total_strength": prev_path["total_strength"] + contribution_strength,
                        "moved": prev_path["moved"] + int(slot != stay),
                    }
                    if path is None or _rank(candidate) < _rank(path):
                        path = candidate
            if path is not None:
                layer[i] = path
        layers.append(layer)

    # Final trip T spans [last_i, n) and may be signed.
    best: dict[str, Any] | None = None
    last_layer = layers[-1]
    for last_i, path in last_layer.items():
        if trip_count in signed and not weights_match(trip_weight(last_i, n), signed[trip_count]):
            continue
        if best is None or _rank(path) < _rank(best):
            best = path

    confirmed_records = _confirmed_records(strength_by_slot)
    if best is None:
        return {
            "feasible": False,
            "reason": "no_feasible_partition",
            "trip_count": trip_count,
            "boundaries": None,
            "trips": None,
            "used_confirmed_count": 0,
            "total_confirmation_strength": 0.0,
            "moved_boundary_count": 0,
            "confirmed_breakpoints": confirmed_records,
        }

    chosen_slots = best["cuts"]
    trips = build_trips(rows, chosen_slots, signed)
    boundaries = []
    for k, slot in enumerate(chosen_slots):
        stay = stays[k]
        uses = slot in strength_by_slot
        boundaries.append({
            "boundary_no": k + 1,
            "slot": slot,
            "current_slot": stay,
            "starts_trip_no": k + 2,
            "uses_confirmed": bool(uses),
            "moved": bool(slot != stay),
            "confirmation_strength": canonical_weight(strength_by_slot[slot]) if uses else None,
        })
    return {
        "feasible": True,
        "reason": None,
        "trip_count": trip_count,
        "boundaries": boundaries,
        "trips": trips,
        "used_confirmed_count": int(best["used_confirmed"]),
        "total_confirmation_strength": canonical_weight(best["total_strength"]),
        "moved_boundary_count": int(best["moved"]),
        "confirmed_breakpoints": confirmed_records,
    }


def _confirmed_records(confirmed_map: Mapping[int, float]) -> list[dict[str, Any]]:
    return [
        {"slot": slot, "confirmation_strength": canonical_weight(strength)}
        for slot, strength in sorted(confirmed_map.items())
    ]


# ---------------------------------------------------------------------------
# Detection bridge
# ---------------------------------------------------------------------------

def redetect_confirmed(
    rows: Sequence[Mapping[str, Any]], window_slots: int = 9
) -> dict[str, Any]:
    """Run the robust dual-window CUSUM detector and return confirmed slots."""
    from src.domain import algorithm
    from src.domain.contract import Parameters

    result = algorithm.evaluate(list(rows), Parameters(window_slots=window_slots))
    confirmed = [
        {
            "slot": int(event["boundary_slot"]),
            "confirmation_strength": float(event["confirmation_strength"]),
            "dominant_reading": event["dominant_reading"],
        }
        for event in result["diagnostics"]["confirmed_boundaries"]
    ]
    return {"metrics": result["metrics"], "confirmed": confirmed}


def replan_after_corrections(
    *,
    rows: Sequence[Mapping[str, Any]],
    corrections: Sequence[Mapping[str, Any]],
    current_boundaries: Sequence[int],
    signed: Mapping[int, float] | None,
    window_slots: int = 9,
) -> dict[str, Any]:
    """Apply corrections by slot, re-detect and solve the new partition."""
    corrected = apply_corrections(rows, corrections)
    detection = redetect_confirmed(corrected, window_slots)
    plan = solve_partition(
        rows=corrected,
        current_boundaries=current_boundaries,
        confirmed=detection["confirmed"],
        signed=signed,
    )
    plan["detection_metrics"] = detection["metrics"]
    plan["corrected_rows"] = corrected
    return plan


# Alternative entry-point names for the same reconciliation engine.
repartition = solve_partition
partition_trips = solve_partition
reconcile_partition = solve_partition
plan_trip_sheet = build_trips
