"""Persistence for trip sheets, immutable sign-offs and correction events."""
from uuid import uuid4

from psycopg.types.json import Jsonb


SHEET_COLUMNS = (
    "id, run_id, dataset_id, window_slots, state, current_version, "
    "working_rows, last_outcome, created_by, created_at, updated_at"
)

#: List summaries omit the full working-row snapshot (up to 5000 rows).
SHEET_LIST_COLUMNS = (
    "id, run_id, dataset_id, window_slots, state, current_version, "
    "last_outcome, created_by, created_at, updated_at"
)


def insert_sheet(conn, *, run_id, dataset_id, window_slots, working_rows, outcome, created_by):
    # A run has at most one sheet; concurrent create requests race on the
    # run_id unique index and the loser gets no row back (service re-reads).
    return conn.execute(
        f"""INSERT INTO trip_sheets
            (id, run_id, dataset_id, window_slots, state, current_version,
             working_rows, last_outcome, created_by)
            VALUES (%s, %s, %s, %s, 'active', 1, %s, %s, %s)
            ON CONFLICT (run_id) DO NOTHING
            RETURNING {SHEET_COLUMNS}""",
        (uuid4(), run_id, dataset_id, window_slots, Jsonb(working_rows), Jsonb(outcome), created_by),
    ).fetchone()


def get_by_run(conn, run_id):
    return conn.execute(
        f"SELECT {SHEET_COLUMNS} FROM trip_sheets WHERE run_id=%s", (run_id,)
    ).fetchone()


def retrieve(conn, sheet_id, lock=False):
    statement = f"SELECT {SHEET_COLUMNS} FROM trip_sheets WHERE id=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (sheet_id,)).fetchone()


def latest_version(conn, sheet_id):
    return conn.execute(
        """SELECT id, sheet_id, version, boundaries, trips, confirmed, objective, created_at
           FROM trip_sheet_versions WHERE sheet_id=%s ORDER BY version DESC LIMIT 1""",
        (sheet_id,),
    ).fetchone()


def list_versions(conn, sheet_id):
    return conn.execute(
        """SELECT id, sheet_id, version, boundaries, trips, confirmed, objective, created_at
           FROM trip_sheet_versions WHERE sheet_id=%s ORDER BY version ASC""",
        (sheet_id,),
    ).fetchall()


def insert_version(conn, sheet_id, version, boundaries, trips, confirmed, objective):
    return conn.execute(
        """INSERT INTO trip_sheet_versions
            (id, sheet_id, version, boundaries, trips, confirmed, objective)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id, version""",
        (uuid4(), sheet_id, version, Jsonb(boundaries), Jsonb(trips), Jsonb(confirmed), Jsonb(objective)),
    ).fetchone()


def activate_version(conn, sheet_id, version, working_rows, outcome):
    conn.execute(
        """UPDATE trip_sheets
           SET state='active', current_version=%s, working_rows=%s,
               last_outcome=%s, updated_at=now()
           WHERE id=%s""",
        (version, Jsonb(working_rows), Jsonb(outcome), sheet_id),
    )


def mark_suspended(conn, sheet_id, working_rows, outcome):
    conn.execute(
        """UPDATE trip_sheets
           SET state='suspended', working_rows=%s, last_outcome=%s, updated_at=now()
           WHERE id=%s""",
        (Jsonb(working_rows), Jsonb(outcome), sheet_id),
    )


def signoff_for(conn, sheet_id, trip_no):
    return conn.execute(
        """SELECT s.id, s.sheet_id, s.trip_no, s.signed_weight_kg, s.signed_by,
                  s.note, s.created_at, u.username AS signed_by_name
           FROM trip_signoffs s JOIN users u ON u.id=s.signed_by
           WHERE s.sheet_id=%s AND s.trip_no=%s""",
        (sheet_id, trip_no),
    ).fetchone()


def signoffs(conn, sheet_id):
    return conn.execute(
        """SELECT s.id, s.sheet_id, s.trip_no, s.signed_weight_kg, s.signed_by,
                  s.note, s.created_at, u.username AS signed_by_name
           FROM trip_signoffs s JOIN users u ON u.id=s.signed_by
           WHERE s.sheet_id=%s ORDER BY s.trip_no""",
        (sheet_id,),
    ).fetchall()


def insert_signoff(conn, sheet_id, trip_no, weight, actor_id, note):
    return conn.execute(
        """INSERT INTO trip_signoffs (id, sheet_id, trip_no, signed_weight_kg, signed_by, note)
           VALUES (%s, %s, %s, %s, %s, %s)
           RETURNING id, sheet_id, trip_no, signed_weight_kg, created_at""",
        (uuid4(), sheet_id, trip_no, weight, actor_id, note),
    ).fetchone()


def insert_event(conn, sheet_id, records, outcome, actor_id):
    return conn.execute(
        """INSERT INTO trip_correction_events (id, sheet_id, records, outcome, created_by)
           VALUES (%s, %s, %s, %s, %s)
           RETURNING id, seq, created_at""",
        (uuid4(), sheet_id, Jsonb(records), Jsonb(outcome), actor_id),
    ).fetchone()


def latest_event(conn, sheet_id):
    return conn.execute(
        """SELECT id, seq, records, outcome, created_by, created_at
           FROM trip_correction_events WHERE sheet_id=%s ORDER BY seq DESC LIMIT 1""",
        (sheet_id,),
    ).fetchone()


def list_sheets(conn, limit, offset):
    return conn.execute(
        f"""SELECT {SHEET_LIST_COLUMNS} FROM trip_sheets
            ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s""",
        (limit, offset),
    ).fetchall()
