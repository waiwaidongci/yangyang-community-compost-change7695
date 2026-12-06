-- Transport trip sheets derived from approved change-point breakpoints.
-- A sheet keeps the fixed trip count/order of its first approved partition;
-- each correction creates a new version only when the re-partition reconciles
-- every signed trip.  Failed replans keep the current version and suspend
-- new sign-offs.

CREATE TABLE trip_sheets (
    id uuid PRIMARY KEY,
    run_id uuid REFERENCES runs(id),
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    window_slots integer NOT NULL CHECK (window_slots BETWEEN 6 AND 12),
    state text NOT NULL DEFAULT 'active' CHECK (state IN ('active','suspended')),
    current_version integer NOT NULL DEFAULT 1 CHECK (current_version >= 1),
    working_rows jsonb NOT NULL CHECK (jsonb_typeof(working_rows) = 'array'),
    last_outcome jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(last_outcome) = 'object'),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id)
);

CREATE TABLE trip_sheet_versions (
    id uuid PRIMARY KEY,
    sheet_id uuid NOT NULL REFERENCES trip_sheets(id) ON DELETE CASCADE,
    version integer NOT NULL CHECK (version >= 1),
    boundaries jsonb NOT NULL CHECK (jsonb_typeof(boundaries) = 'array'),
    trips jsonb NOT NULL CHECK (jsonb_typeof(trips) = 'array'),
    confirmed jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(confirmed) = 'array'),
    objective jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(objective) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sheet_id, version)
);

CREATE TABLE trip_signoffs (
    id uuid PRIMARY KEY,
    sheet_id uuid NOT NULL REFERENCES trip_sheets(id) ON DELETE CASCADE,
    trip_no integer NOT NULL CHECK (trip_no >= 1),
    signed_weight_kg double precision NOT NULL CHECK (signed_weight_kg >= 0),
    signed_by uuid NOT NULL REFERENCES users(id),
    note text CHECK (note IS NULL OR char_length(note) <= 600),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sheet_id, trip_no)
);

CREATE TABLE trip_correction_events (
    id uuid PRIMARY KEY,
    sheet_id uuid NOT NULL REFERENCES trip_sheets(id) ON DELETE CASCADE,
    seq bigint GENERATED ALWAYS AS IDENTITY,
    records jsonb NOT NULL CHECK (jsonb_typeof(records) = 'array'),
    outcome jsonb NOT NULL CHECK (jsonb_typeof(outcome) = 'object'),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX trip_versions_sheet_version ON trip_sheet_versions (sheet_id, version DESC);
CREATE INDEX trip_signoffs_sheet ON trip_signoffs (sheet_id, trip_no);
CREATE INDEX trip_events_sheet_seq ON trip_correction_events (sheet_id, seq);
