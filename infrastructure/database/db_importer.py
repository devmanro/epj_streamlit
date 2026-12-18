"""
infrastructure/database/db_importer.py
────────────────────────────────────────
Manifest import pipeline — local (SQLite / PostgreSQL) or Supabase backend.

Features
  ✅  Per-row SAVEPOINT (`with session.begin_nested()`) so one bad row never
      kills the whole batch or rolls back earlier good rows
  ✅  NULL-safe duplicate detection via explicit IS NULL / == conditions
  ✅  "-" filler values normalised to NULL before storage
  ✅  Reliable NaT detection with pd.isnull()
  ✅  N+1 query eliminated in list_vessels()
  ✅  Comprehensive null-string set in _safe_str()
  ✅  No DB work at import time — tables are created lazily, once per target
      (or explicitly via init_database())

Every public function accepts an optional `target` ("local" | "supabase")
that is forwarded to get_session(target) / init_db(target).  When omitted,
the DB_TARGET environment variable is used.

Public API
----------
  init_database(target=None, force=False)                       → None
  import_manifest_to_db(df, vessel_name, escale, imo, ...)      → (inserted, skipped, errors)
  load_all_manifest_lines(target=None)                          → pd.DataFrame
  load_manifest_for_vessel(vessel_name, target=None)            → pd.DataFrame
  list_vessels(target=None)                                     → list[dict]
  delete_vessel(vessel_id, target=None)                         → None
  update_vessel_name(vessel_id, new_name, target=None)          → bool
  replace_vessel_lines(df, vessel_id, target=None)              → (inserted, errors)
  update_changed_manifest_lines(updates, ..., target=None)      → (upd, add, del, errors)
"""

import pandas as pd
from datetime import datetime, timezone
from sqlalchemy import func

from infrastructure.database.session import get_session, init_db, resolve_target
from infrastructure.database.models import Vessel, ManifestLine


# ─────────────────────────────────────────────────────────────────────────────
#  Table initialisation (lazy, guarded, per target)
# ─────────────────────────────────────────────────────────────────────────────

# Targets whose tables have already been created in this process
_initialised_targets: set[str] = set()


def init_database(target: str | None = None, force: bool = False) -> None:
    """
    Create tables for *target* if they have not been created yet in this process.

    Call this explicitly from the admin side-panel (force=True to re-run after
    model changes). Every public function below also calls it lazily, so it
    is safe to never call it by hand.
    """
    key = resolve_target(target)
    if force or key not in _initialised_targets:
        init_db(key)
        _initialised_targets.add(key)


# ─────────────────────────────────────────────────────────────────────────────
#  Constants
# ─────────────────────────────────────────────────────────────────────────────

# Strings that should be treated as NULL in the source data
_NULL_STRINGS = frozenset({
    "", "-", "--", "n/a", "na", "nan", "none",
    "nat", "null", "undefined", "unknown",
})

# Maps Excel / CSV column header → ORM field name
_COL_MAP: dict[str, str] = {
    "B/L":                              "bl_code",
    "ARTICLE":                          "article",
    "CLIENT":                           "client",
    "DESIGNATION":                      "designation",
    "PRODUIT":                          "produit",
    "MODELE":                           "modele",
    "TYPE":                             "type_",
    "CARGO_TYPE":                       "cargo_type",
    "CHASSIS/SERIAL":                   "chassis_serial",
    "QUANTITE":                         "manifested_qty",
    "TONAGE":                           "manifested_tonnage",
    "RESTE T/P":                        "reste_tp",
    "SURFACE":                          "surface",
    "SITUATION":                        "situation",
    "OBSERVATION":                      "observation",
    "POSITION":                         "position",
    "TRANSIT":                          "transit",
    "CLES":                             "cles",
    "DAEMO BREAKER (DRB) TOP BOX TYPE": "daemo_breaker_type",
    "DATE":                             "manifested_date",
    "DATE ENLEV":                       "date_enlevement",
}

_FLOAT_FIELDS = frozenset({
    "manifested_qty", "manifested_tonnage", "reste_tp", "surface",
})
_DATE_FIELDS = frozenset({
    "manifested_date", "date_enlevement",
})




# ─────────────────────────────────────────────────────────────────────────────
#  Type-coercion helpers
# ─────────────────────────────────────────────────────────────────────────────

def _safe_float(val) -> float | None:
    """Convert to float; return None for missing / un-parseable values."""
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _safe_str(val) -> str | None:
    """
    Convert to stripped string.
    Returns None for NaN, None, and any value in _NULL_STRINGS (case-insensitive).
    """
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    s = str(val).strip()
    return None if s.lower() in _NULL_STRINGS else s


def _safe_date(val) -> datetime | None:
    """
    Parse to timezone-aware datetime.
    Handles strings, pandas Timestamps, numpy datetime64, and Excel serial numbers.
    """
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass

    try:
        dt = pd.to_datetime(val, errors="coerce", utc=True)
        if pd.isnull(dt):           # correct NaT check (not `is pd.NaT`)
            return None
        return dt.to_pydatetime()   # already UTC-aware because utc=True
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
#  Duplicate-detection helper  (NULL-safe)
# ─────────────────────────────────────────────────────────────────────────────

def _nullable_eq(column, value):
    """
    Return a SQLAlchemy filter clause that correctly handles NULL values.

    SQL: NULL = NULL  →  NULL  (wrong)
    We want:  NULL IS NULL  →  TRUE
    """
    if value is None:
        return column.is_(None)
    return column == value


# ─────────────────────────────────────────────────────────────────────────────
#  MAIN IMPORT FUNCTION
# ─────────────────────────────────────────────────────────────────────────────

def import_manifest_to_db(
    df: pd.DataFrame,
    vessel_name: str,
    escale: str | None = None,
    imo: str | None = None,
    arrival_date: datetime | None = None,
    target: str | None = None,
) -> tuple[int, int, list[str]]:
    """
    Import a manifest DataFrame into the selected database.

    Parameters
    ----------
    df           : pandas DataFrame with manifest rows
    vessel_name  : vessel name (required, e.g. "MING ZHOU 8")
    escale       : escale/stopover reference  (optional)
    imo          : IMO number                 (optional)
    arrival_date : arrival datetime           (optional, defaults to now UTC)
    target       : "local" | "supabase" | None (None → DB_TARGET env var)

    Returns
    -------
    (inserted, skipped, errors)
    """
    if not vessel_name or not vessel_name.strip():
        raise ValueError("vessel_name is required and cannot be empty.")

    init_database(target)

    inserted, skipped = 0, 0
    errors: list[str] = []

    # Normalise column headers
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    with get_session(target) as session:

        # ── 1. Find or create the Vessel record ───────────────────────────
        vessel = (
            session.query(Vessel)
            .filter(
                Vessel.name == vessel_name.strip(),
                _nullable_eq(Vessel.escale, escale),
            )
            .first()
        )

        if vessel is None:
            vessel = Vessel(
                name=vessel_name.strip(),
                escale=escale,
                imo=imo,
                arrival_date=arrival_date or datetime.now(timezone.utc),
            )
            session.add(vessel)
            session.flush()     # acquire vessel.id before the row loop

        # ── 2. Per-row import, each insert inside its own SAVEPOINT ───────
        for idx, row in df.iterrows():
            try:
                # ── Build field dict from column map ──────────────────────
                fields: dict = {}
                for excel_col, orm_field in _COL_MAP.items():
                    if excel_col not in df.columns:
                        continue
                    val = row[excel_col]
                    if orm_field in _FLOAT_FIELDS:
                        fields[orm_field] = _safe_float(val)
                    elif orm_field in _DATE_FIELDS:
                        fields[orm_field] = _safe_date(val)
                    else:
                        fields[orm_field] = _safe_str(val)

                # ── Require B/L code ──────────────────────────────────────
                bl_code = fields.get("bl_code")
                if not bl_code:
                    errors.append(
                        f"Row {idx}: missing or empty B/L code — skipped."
                    )
                    continue

                chassis = fields.get("chassis_serial")
                article = fields.get("article")

                # ── NULL-safe duplicate check ─────────────────────────────
                exists = (
                    session.query(ManifestLine)
                    .filter(
                        ManifestLine.vessel_id == vessel.id,
                        ManifestLine.bl_code   == bl_code,
                        _nullable_eq(ManifestLine.chassis_serial, chassis),
                        _nullable_eq(ManifestLine.article,        article),
                    )
                    .first()
                )
                if exists:
                    skipped += 1
                    continue

                # ── SAVEPOINT — released on success, rolled back (and the
                #    exception re-raised) on failure. Earlier rows are safe.
                with session.begin_nested():
                    session.add(ManifestLine(vessel_id=vessel.id, **fields))
                    session.flush()     # validate constraints NOW
                inserted += 1

            except Exception as exc:
                # The SAVEPOINT has already been rolled back by the context
                # manager; do NOT call session.rollback() here.
                errors.append(f"Row {idx}: {type(exc).__name__}: {exc}")

    return inserted, skipped, errors



def sync_manifest_to_db(
    df: pd.DataFrame,
    vessel_name: str | None = None,
    escale: str | None = None,
    imo: str | None = None,
    arrival_date: datetime | None = None,
    target: str | None = None,
) -> tuple[int, int, list[str]]:
    """
    Create a vessel or replace the manifest lines of a vessel matched by
    NAVIRE or ESCALE.

    Returns (inserted, duplicate_rows_skipped, row_errors).
    Placeholder values such as "-" and "UNKNOWN" are not used as identifiers.
    """
    init_database(target)

    df = df.copy()
    df.columns = [str(column).strip() for column in df.columns]

    incoming_name = (
        _safe_str(vessel_name)
        or _first_text_in_column(df, "NAVIRE")
    )
    incoming_escale = (
        _safe_str(escale)
        or _first_text_in_column(df, "ESCALE")
    )
    incoming_imo = (
        _safe_str(imo)
        or _first_text_in_column(df, "IMO_NAVIRE")
    )

    incoming_arrival = _safe_date(arrival_date)
    if incoming_arrival is None and "ARRIVAL_DATE" in df.columns:
        for value in df["ARRIVAL_DATE"]:
            incoming_arrival = _safe_date(value)
            if incoming_arrival is not None:
                break

    # Prepare and de-duplicate the new rows before deleting anything.
    prepared_rows: list[tuple[object, dict]] = []
    errors: list[str] = []
    skipped = 0
    seen_keys: set[tuple] = set()

    for idx, row in df.iterrows():
        fields: dict = {}

        for excel_col, orm_field in _COL_MAP.items():
            if excel_col not in df.columns:
                continue

            value = row[excel_col]
            if orm_field in _FLOAT_FIELDS:
                fields[orm_field] = _safe_float(value)
            elif orm_field in _DATE_FIELDS:
                fields[orm_field] = _safe_date(value)
            else:
                fields[orm_field] = _safe_str(value)

        bl_code = fields.get("bl_code")
        if not bl_code:
            errors.append(f"Row {idx}: missing or empty B/L code — skipped.")
            continue

        row_key = (
            bl_code,
            fields.get("chassis_serial"),
            fields.get("article"),
        )
        if row_key in seen_keys:
            skipped += 1
            continue

        seen_keys.add(row_key)
        prepared_rows.append((idx, fields))

    # Do not wipe an existing manifest for an empty or invalid upload.
    if not prepared_rows:
        return 0, skipped, errors

    inserted = 0

    with get_session(target) as session:
        vessel = _find_vessel_by_name_or_escale(
            session,
            incoming_name,
            incoming_escale,
        )

        if vessel is None:
            vessel = Vessel(
                name=incoming_name or "UNKNOWN",
                escale=incoming_escale,
                imo=incoming_imo,
                arrival_date=incoming_arrival or datetime.now(timezone.utc),
            )
            session.add(vessel)
            session.flush()
        else:
            # Refresh metadata when the uploaded file provides valid values.
            # Missing/placeholder values do not erase existing metadata.
            if incoming_name is not None:
                vessel.name = incoming_name
            if incoming_escale is not None:
                vessel.escale = incoming_escale
            if incoming_imo is not None:
                vessel.imo = incoming_imo
            if incoming_arrival is not None:
                vessel.arrival_date = incoming_arrival

        # The uploaded file is the complete current manifest for this vessel.
        session.query(ManifestLine).filter(
            ManifestLine.vessel_id == vessel.id
        ).delete(synchronize_session=False)
        session.flush()

        # Keep the per-row SAVEPOINT behavior used by the normal importer.
        for idx, fields in prepared_rows:
            try:
                with session.begin_nested():
                    session.add(ManifestLine(vessel_id=vessel.id, **fields))
                    session.flush()
                inserted += 1
            except Exception as exc:
                errors.append(f"Row {idx}: {type(exc).__name__}: {exc}")

    return inserted, skipped, errors







# ─────────────────────────────────────────────────────────────────────────────
#  READ-BACK HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def load_all_manifest_lines(target: str | None = None) -> pd.DataFrame:
    """Return all manifest lines joined with vessel info as a DataFrame."""
    init_database(target)
    with get_session(target) as session:
        rows = (
            session.query(ManifestLine, Vessel)
            .join(Vessel, ManifestLine.vessel_id == Vessel.id)
            .all()
        )
        return _rows_to_df(rows)


def load_manifest_for_vessel(
    vessel_name: str,
    target: str | None = None,
) -> pd.DataFrame:
    """Return all manifest lines for a specific vessel name."""
    init_database(target)
    with get_session(target) as session:
        rows = (
            session.query(ManifestLine, Vessel)
            .join(Vessel, ManifestLine.vessel_id == Vessel.id)
            .filter(Vessel.name == vessel_name.strip())
            .order_by(ManifestLine.id)
            .all()
        )
        return _rows_to_df(rows)


def list_vessels(target: str | None = None) -> list[dict]:
    """
    Return summary info for all vessels.
    Uses a single aggregating query — no N+1 problem.
    """
    init_database(target)
    with get_session(target) as session:
        results = (
            session.query(
                Vessel,
                func.count(ManifestLine.id).label("line_count"),
            )
            .outerjoin(ManifestLine, ManifestLine.vessel_id == Vessel.id)
            .group_by(Vessel.id)
            .order_by(Vessel.arrival_date.desc())
            .all()
        )
        return [
            {
                "id":           v.id,
                "name":         v.name,
                "escale":       v.escale,
                "imo":          v.imo,
                "arrival_date": v.arrival_date,
                "line_count":   count,
            }
            for v, count in results
        ]


def delete_vessel(vessel_id: int, target: str | None = None) -> None:
    """Delete a vessel and all its manifest lines (CASCADE enforced by FK)."""
    init_database(target)
    with get_session(target) as session:
        vessel = session.query(Vessel).filter_by(id=vessel_id).first()
        if vessel:
            session.delete(vessel)
        # commit happens automatically via get_session() context manager


def update_vessel_name(
    vessel_id: int,
    new_name: str,
    target: str | None = None,
) -> bool:
    """
    Rename a vessel record in-place.

    Useful for correcting entries that were stored as "UNKNOWN" when the
    file had no vessel name column.

    Parameters
    ----------
    vessel_id : int   — PK of the Vessel row to update
    new_name  : str   — the replacement name (must be non-empty)
    target    : "local" | "supabase" | None

    Returns
    -------
    True if the vessel was found and renamed, False otherwise.
    """
    new_name = new_name.strip()
    if not new_name:
        return False
    init_database(target)
    with get_session(target) as session:
        vessel = session.query(Vessel).filter_by(id=vessel_id).first()
        if vessel is None:
            return False
        vessel.name = new_name
        return True


def replace_vessel_lines(
    df: pd.DataFrame,
    vessel_id: int,
    target: str | None = None,
) -> tuple[int, list[str]]:
    """
    Replace all manifest lines for *vessel_id* with the rows in *df*.

    Steps:
        1. Delete every existing ManifestLine for the vessel.
        2. Re-insert each row from *df* using the same field mapping as
           import_manifest_to_db().

    Used by the Single File Manager "Save Changes" button so that inline
    edits made in st.data_editor are persisted back to the database.

    Returns
    -------
    (inserted, errors)
    """
    inserted = 0
    errors: list[str] = []

    init_database(target)

    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    with get_session(target) as session:
        # 1. Verify the vessel exists
        vessel = session.query(Vessel).filter_by(id=vessel_id).first()
        if vessel is None:
            return 0, [f"Vessel ID {vessel_id} not found in database."]

        # 2. Delete all existing lines for this vessel
        for line in list(vessel.manifest_lines):
            session.delete(line)
        session.flush()

        # 3. Re-insert rows from df
        for idx, row in df.iterrows():
            try:
                fields = {}
                for excel_col, orm_field in _COL_MAP.items():
                    if excel_col not in df.columns:
                        continue
                    val = row[excel_col]
                    if orm_field in _FLOAT_FIELDS:
                        fields[orm_field] = _safe_float(val)
                    elif orm_field in _DATE_FIELDS:
                        fields[orm_field] = _safe_date(val)
                    else:
                        fields[orm_field] = _safe_str(val)

                # B/L is required; generate a placeholder if truly missing
                if not fields.get("bl_code"):
                    fields["bl_code"] = f"_ROW_{idx}"

                session.add(ManifestLine(vessel_id=vessel.id, **fields))
                inserted += 1

            except Exception as exc:
                errors.append(f"Row {idx}: {exc}")

    return inserted, errors


# ─────────────────────────────────────────────────────────────────────────────
#  INTERNAL: ORM rows → DataFrame
# ─────────────────────────────────────────────────────────────────────────────

def _rows_to_df(rows: list) -> pd.DataFrame:
    """Convert a list of (ManifestLine, Vessel) tuples to a DataFrame."""
    if not rows:
        return pd.DataFrame()

    def _strip_tz(dt):
        if dt is None or pd.isna(dt):
            return None
        if hasattr(dt, "tz_localize") and getattr(dt, "tzinfo", None) is not None:
            return dt.tz_localize(None)
        if hasattr(dt, "replace") and getattr(dt, "tzinfo", None) is not None:
            return dt.replace(tzinfo=None)
        return dt

    records = []
    for line, vessel in rows:
        records.append({
            # ── Vessel ────────────────────────────────────────────────────
            "NAVIRE":        vessel.name,
            "ESCALE":        vessel.escale,
            "IMO_NAVIRE":    vessel.imo,
            "ARRIVAL_DATE":  _strip_tz(vessel.arrival_date),
            # ── Cargo identity ────────────────────────────────────────────
            "B/L":           line.bl_code,
            "ARTICLE":       line.article,
            "CLIENT":        line.client,
            "DESIGNATION":   line.designation,
            "PRODUIT":       line.produit,
            "MODELE":        line.modele,
            "TYPE":          line.type_,
            "CARGO_TYPE":    line.cargo_type,
            "CHASSIS/SERIAL": line.chassis_serial,
            # ── Quantities ────────────────────────────────────────────────
            "QUANTITE":      line.manifested_qty,
            "TONAGE":        line.manifested_tonnage,
            "RESTE T/P":     line.reste_tp,
            "SURFACE":       line.surface,
            # ── Operational ───────────────────────────────────────────────
            "SITUATION":     line.situation,
            "OBSERVATION":   line.observation,
            "POSITION":      line.position,
            "TRANSIT":       line.transit,
            "CLES":          line.cles,
            "DAEMO BREAKER (DRB) TOP BOX TYPE": line.daemo_breaker_type,
            # ── Dates ─────────────────────────────────────────────────────
            "DATE":          _strip_tz(line.manifested_date),
            "DATE ENLEV":    _strip_tz(line.date_enlevement),
            # ── Counters ──────────────────────────────────────────────────
            "landed_qty":    line.landed_qty,
            "received_qty":  line.received_qty,
            # ── DB meta ───────────────────────────────────────────────────
            "_db_id":        line.id,
        })

    return pd.DataFrame(records)


def update_changed_manifest_lines(
    updates: list[dict],
    additions: list[dict] | None = None,
    deletions: list[int] | None = None,
    target: str | None = None,
) -> tuple[int, int, int, list[str]]:
    """
    Update only the changed, added, or deleted manifest lines.

    Parameters
    ----------
    updates   : list of {"_db_id": int, "changes": {col_name: new_val}}
    additions : list of dicts with column names/values for new rows
    deletions : list of integer ManifestLine primary keys to delete
    target    : "local" | "supabase" | None

    Returns
    -------
    (updated_count, added_count, deleted_count, errors)
    """
    updated_count = 0
    added_count = 0
    deleted_count = 0
    errors: list[str] = []

    init_database(target)

    _float_cols = ("manifested_qty", "manifested_tonnage", "reste_tp",
                   "surface", "landed_qty", "received_qty")

    with get_session(target) as session:
        # 1. Process updates
        for item in (updates or []):
            line_id = item.get("_db_id")
            changes = item.get("changes", {})
            if not line_id or not changes:
                continue

            try:
                line = session.query(ManifestLine).filter_by(id=int(line_id)).first()
                if not line:
                    errors.append(f"Line ID {line_id} not found.")
                    continue

                line_updated = False
                for col_name, new_val in changes.items():
                    col_clean = str(col_name).strip()
                    if col_clean == "NAVIRE" and new_val:
                        v_name = str(new_val).strip()
                        vessel = session.query(Vessel).filter_by(name=v_name).first()
                        if not vessel:
                            vessel = Vessel(name=v_name)
                            session.add(vessel)
                            session.flush()
                        line.vessel_id = vessel.id
                        line_updated = True
                    elif col_clean == "ESCALE" and line.vessel:
                        line.vessel.escale = _safe_str(new_val)
                        line_updated = True
                    elif col_clean == "IMO_NAVIRE" and line.vessel:
                        line.vessel.imo = _safe_str(new_val)
                        line_updated = True
                    elif col_clean in _COL_MAP:
                        orm_field = _COL_MAP[col_clean]
                        if orm_field in _float_cols:
                            setattr(line, orm_field, _safe_float(new_val))
                        elif orm_field in _DATE_FIELDS:
                            setattr(line, orm_field, _safe_date(new_val))
                        else:
                            setattr(line, orm_field, _safe_str(new_val))
                        line_updated = True

                if line_updated:
                    updated_count += 1
            except Exception as exc:
                errors.append(f"Update error for line {line_id}: {exc}")

        # 2. Process deletions
        for line_id in (deletions or []):
            try:
                line = session.query(ManifestLine).filter_by(id=int(line_id)).first()
                if line:
                    session.delete(line)
                    deleted_count += 1
            except Exception as exc:
                errors.append(f"Delete error for line {line_id}: {exc}")

        # 3. Process additions
        for row in (additions or []):
            try:
                v_name = _safe_str(row.get("NAVIRE")) or "UNKNOWN"
                vessel = session.query(Vessel).filter_by(name=v_name).first()
                if not vessel:
                    vessel = Vessel(name=v_name)
                    session.add(vessel)
                    session.flush()

                fields = {}
                for excel_col, orm_field in _COL_MAP.items():
                    if excel_col not in row:
                        continue
                    val = row[excel_col]
                    if orm_field in _FLOAT_FIELDS:
                        fields[orm_field] = _safe_float(val)
                    elif orm_field in _DATE_FIELDS:
                        fields[orm_field] = _safe_date(val)
                    else:
                        fields[orm_field] = _safe_str(val)

                if not fields.get("bl_code"):
                    fields["bl_code"] = f"_ADD_{datetime.now(timezone.utc).timestamp()}"

                session.add(ManifestLine(vessel_id=vessel.id, **fields))
                added_count += 1
            except Exception as exc:
                errors.append(f"Addition error for row: {exc}")

    return updated_count, added_count, deleted_count, errors


#------------------------------------------------------------------
def _identity_key(value) -> str | None:
    """Normalise NAVIRE/ESCALE for matching; ignore placeholder values."""
    text = _safe_str(value)
    if text is None:
        return None
    return " ".join(text.split()).casefold()


def _first_text_in_column(df: pd.DataFrame, column: str) -> str | None:
    """Return the first non-empty value in a DataFrame column."""
    if column not in df.columns:
        return None

    for value in df[column]:
        text = _safe_str(value)
        if text is not None:
            return text
    return None


def _find_vessel_by_name_or_escale(
    session,
    vessel_name: str | None,
    escale: str | None,
) -> Vessel | None:
    """Match a vessel by NAVIRE or ESCALE, refusing ambiguous matches."""
    name_key = _identity_key(vessel_name)
    escale_key = _identity_key(escale)

    if name_key is None and escale_key is None:
        return None

    vessels = session.query(Vessel).all()

    name_matches = [
        vessel for vessel in vessels
        if name_key is not None
        and _identity_key(vessel.name) == name_key
    ]
    escale_matches = [
        vessel for vessel in vessels
        if escale_key is not None
        and _identity_key(vessel.escale) == escale_key
    ]

    # When both identifiers match the same record, prefer that exact match.
    if name_key is not None and escale_key is not None:
        escale_ids = {vessel.id for vessel in escale_matches}
        exact_matches = [
            vessel for vessel in name_matches
            if vessel.id in escale_ids
        ]

        if len(exact_matches) == 1:
            return exact_matches[0]
        if len(exact_matches) > 1:
            raise ValueError(
                "More than one vessel has this NAVIRE/ESCALE combination. "
                "No manifest rows were changed."
            )

    matches = {
        vessel.id: vessel
        for vessel in name_matches + escale_matches
    }

    if len(matches) == 1:
        return next(iter(matches.values()))
    if len(matches) > 1:
        raise ValueError(
            "NAVIRE and ESCALE match different vessels, or the match is "
            "ambiguous. No manifest rows were changed."
        )

    return None











