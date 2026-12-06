"""Compatibility facade for the trip-sheet domain engine.

The canonical implementation lives in :mod:`src.domain.trips`; this module
re-exports its public entry points under the ``trip_sheet`` name used by the
workflow specification.
"""
from src.domain.trips import *  # noqa: F401,F403
from src.domain.trips import (  # noqa: F401
    WEIGHT_TOLERANCE,
    WEIGHT_FIELD,
    WeightLedger,
    apply_corrections,
    build_trips,
    canonical_weight,
    confirmed_map,
    partition_trips,
    reconcile_partition,
    repartition,
    redetect_confirmed,
    replan_after_corrections,
    solve_partition,
    trip_bounds,
    trip_ranges,
    weights_match,
)

# Descriptive alias for the sheet-builder entry point.
plan_trip_sheet = build_trips
