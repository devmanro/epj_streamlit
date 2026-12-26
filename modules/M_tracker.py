# modules/M_tracker.py

import math
from contextlib import contextmanager
from datetime import date, datetime
from html import escape
from uuid import uuid4

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from assets.constants.constants import (
    COLUMNS,
    CARGO_TYPE_COLORS,
    CLIENT_PALETTE,
)
from infrastructure.database.db_importer import (
    init_database,
    list_vessels,
    load_manifest_for_vessel,
)
from infrastructure.database.models import Removal
from infrastructure.database.session import get_session, resolve_target


# ============================================================
# COLUMN CONSTANTS
# ============================================================

(
    COL_ESCALE,
    COL_NAVIRE,
    COL_DATE,
    COL_BL,
    COL_ARTICLE,
    COL_DESIGNATION,
    COL_QUANTITE,
    COL_TONAGE,
    COL_CLIENT,
    COL_CHASSIS_SERIAL,
    COL_MODELE,
    COL_RESTE_TP,
    COL_PRODUIT,
    COL_TYPE,
    COL_SITUATION,
    COL_OBSERVATION,
    COL_POSITION,
    COL_TRANSIT,
    COL_CLES,
    COL_SURFACE,
    COL_DRB_TYPE,
    COL_DATE_ENLEV,
    COL_CARGO_TYPE,
    COL_IMO_NAVIRE,
) = COLUMNS


# ============================================================
# GENERAL HELPERS
# ============================================================

_NULL_STRINGS = {
    "",
    "-",
    "--",
    "—",
    "n/a",
    "na",
    "nan",
    "none",
    "nat",
    "null",
    "undefined",
    "unknown",
}


def _is_missing(value) -> bool:
    if value is None:
        return True

    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _normalise_nullable_text(value) -> str | None:
    """Return stripped text, or None for empty/null/filler values."""
    if _is_missing(value):
        return None

    result = str(value).strip()
    if result.lower() in _NULL_STRINGS:
        return None

    return result


def _display_value(value, default: str = "—") -> str:
    result = _normalise_nullable_text(value)
    return result if result is not None else default


def _first_value(df: pd.DataFrame, column: str, default="-"):
    """Return the first non-null value in a column."""
    if column not in df.columns:
        return default

    for value in df[column]:
        if not _is_missing(value):
            text_value = _normalise_nullable_text(value)
            if text_value is not None:
                return value

    return default


def assign_client_colors(clients) -> dict:
    return {
        client: CLIENT_PALETTE[i % len(CLIENT_PALETTE)]
        for i, client in enumerate(sorted(set(clients)))
    }


def _cargo_color(cargo_type: str) -> str:
    return CARGO_TYPE_COLORS.get(
        str(cargo_type).lower().strip(),
        "#868E96",
    )


def hex_to_rgba(hex_color: str, alpha: float) -> str:
    color = hex_color.lstrip("#")
    r = int(color[0:2], 16)
    g = int(color[2:4], 16)
    b = int(color[4:6], 16)
    return f"rgba({r},{g},{b},{alpha})"


def darken(hex_color: str, factor: float = 0.55) -> str:
    color = hex_color.lstrip("#")
    r = int(int(color[0:2], 16) * factor)
    g = int(int(color[2:4], 16) * factor)
    b = int(int(color[4:6], 16) * factor)
    return f"#{r:02x}{g:02x}{b:02x}"


# ============================================================
# DATABASE PERSISTENCE FOR LANDED / REMOVAL RECORDS
# ============================================================

@contextmanager
def _removal_session(target: str | None = None):
    """Open a session after ensuring the database schema exists."""
    init_database(target)

    with get_session(target) as session:
        yield session


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    return date.fromisoformat(str(value)[:10])


def _as_datetime(value) -> datetime:
    if isinstance(value, datetime):
        return value

    if not value:
        return datetime.now()

    return datetime.fromisoformat(str(value))


def _removal_to_dict(record: Removal) -> dict:
    """Convert a Removal ORM row to the dict used by this module."""
    return {
        "id": record.id,
        "ship_key": record.ship_key,
        "record_type": record.record_type,
        "client": record.client,
        "bl_number": record.bl_number,
        "qty": float(record.qty or 0),
        "date": record.date.isoformat() if record.date else "",
        "reference": record.reference or "",
        "created": (
            record.created.isoformat(sep=" ")
            if record.created
            else ""
        ),
    }


def load_removals(
    ship_key: str | None = None,
    record_type: str | None = None,
    target: str | None = None,
) -> list[dict]:
    """Load landed/removal records from the selected database."""
    with _removal_session(target) as session:
        query = session.query(Removal)

        if ship_key is not None:
            query = query.filter(Removal.ship_key == ship_key)

        if record_type is not None:
            query = query.filter(Removal.record_type == record_type)

        records = query.order_by(
            Removal.date.desc(),
            Removal.created.desc(),
        ).all()

        return [_removal_to_dict(record) for record in records]


def save_removal(entry: dict, target: str | None = None):
    """Insert a record or update the record with the same ID."""
    with _removal_session(target) as session:
        session.merge(
            Removal(
                id=entry["id"],
                ship_key=entry["ship_key"],
                record_type=entry.get("record_type", "removal"),
                client=str(entry["client"]),
                bl_number=str(entry["bl_number"]),
                qty=float(entry["qty"]),
                date=_as_date(entry["date"]),
                reference=(entry.get("reference") or "").strip(),
                created=_as_datetime(entry.get("created")),
            )
        )


def delete_removal(entry_id: str, target: str | None = None):
    """Delete a landed/removal record by its ID."""
    with _removal_session(target) as session:
        (
            session.query(Removal)
            .filter(Removal.id == entry_id)
            .delete(synchronize_session=False)
        )


# ============================================================
# LOAD MANIFEST FROM THE DATABASE
# ============================================================

def _load_vessel_manifest(vessel: dict, target: str | None = None) -> pd.DataFrame:
    """
    Load manifest rows for one vessel call.

    db_importer.load_manifest_for_vessel() filters by vessel name, so the
    escale is also matched here to select the correct vessel call.
    """
    vessel_name = str(vessel["name"]).strip()

    df = load_manifest_for_vessel(
        vessel_name,
        target=target,
    )

    if df.empty or COL_ESCALE not in df.columns:
        return df

    selected_escale = _normalise_nullable_text(vessel.get("escale"))
    row_escales = df[COL_ESCALE].map(_normalise_nullable_text)

    if selected_escale is None:
        mask = row_escales.isna()
    else:
        mask = row_escales == selected_escale

    return df.loc[mask].reset_index(drop=True)


# ============================================================
# SUMMARY BUILDER
# ============================================================

def get_bl_summary(
    df: pd.DataFrame,
    ship_key: str,
    target: str | None = None,
) -> pd.DataFrame:
    if df.empty or COL_BL not in df.columns:
        return pd.DataFrame()

    work = df.copy()

    # The importer normalises "-" filler strings to NULL. Treat null chassis
    # values as manifest/header rows, just as the previous file-based code
    # treated "-" values.
    if COL_CHASSIS_SERIAL not in work.columns:
        work[COL_CHASSIS_SERIAL] = None

    if COL_CLIENT not in work.columns:
        work[COL_CLIENT] = "UNKNOWN"
    else:
        work[COL_CLIENT] = work[COL_CLIENT].map(
            lambda value: _normalise_nullable_text(value) or "UNKNOWN"
        )

    work[COL_BL] = work[COL_BL].map(_normalise_nullable_text)
    work = work[work[COL_BL].notna()].copy()

    if work.empty:
        return pd.DataFrame()

    for column in (COL_QUANTITE, COL_TONAGE):
        if column not in work.columns:
            work[column] = 0
        work[column] = pd.to_numeric(
            work[column],
            errors="coerce",
        ).fillna(0)

    for column in (COL_TYPE, COL_CARGO_TYPE, COL_DESIGNATION):
        if column not in work.columns:
            work[column] = None

    ship_removals = load_removals(
        ship_key=ship_key,
        target=target,
    )

    landed_map = {}
    removed_map = {}

    for record in ship_removals:
        key = (record["bl_number"], record["client"])

        if record["record_type"] == "landed":
            landed_map[key] = landed_map.get(key, 0) + record["qty"]
        else:
            removed_map[key] = removed_map.get(key, 0) + record["qty"]

    rows = []

    for (bl_number, client), group in work.groupby(
        [COL_BL, COL_CLIENT],
        sort=False,
        dropna=False,
    ):
        header_mask = group[COL_CHASSIS_SERIAL].map(
            lambda value: _normalise_nullable_text(value) is None
        )

        header_rows = group.loc[header_mask]
        vehicle_rows = group.loc[~header_mask]

        # Prefer the null/dash chassis header row when one exists. If there
        # is no header row, use all rows so vehicle-only manifests still get
        # a meaningful manifested quantity.
        qty_rows = header_rows if not header_rows.empty else group
        manifest_qty = qty_rows[COL_QUANTITE].sum()
        manifest_tons = group[COL_TONAGE].sum()

        conditionnement = _first_value(
            header_rows if not header_rows.empty else group,
            COL_TYPE,
        )
        cargo_type = _first_value(
            header_rows if not header_rows.empty else group,
            COL_CARGO_TYPE,
        )
        designation = _first_value(
            header_rows if not header_rows.empty else group,
            COL_DESIGNATION,
        )

        key = (bl_number, client)
        landed_qty = landed_map.get(key, 0)
        removed_qty = removed_map.get(key, 0)
        left_qty = max(0.0, landed_qty - removed_qty)

        rows.append({
            "bl_number": bl_number,
            "client": client,
            "cargo_type": cargo_type,
            "conditionnement": conditionnement,
            "designation": designation,
            "manifest_qty": manifest_qty,
            "manifest_tons": manifest_tons,
            "n_vehicles": len(vehicle_rows),
            "landed_qty": landed_qty,
            "removed_qty": removed_qty,
            "left_qty": left_qty,
            "landed_pct": (
                round(landed_qty / manifest_qty * 100, 1)
                if manifest_qty
                else 0
            ),
            "left_pct": (
                round(left_qty / manifest_qty * 100, 1)
                if manifest_qty
                else 0
            ),
            "removed_pct": (
                round(removed_qty / manifest_qty * 100, 1)
                if manifest_qty
                else 0
            ),
        })

    return pd.DataFrame(rows)


# ============================================================
# CIRCULAR BAR PLOT
# ============================================================

def _bar_path(
    theta_start: float,
    theta_end: float,
    r_inner: float,
    r_outer: float,
    n_pts: int = 80,
) -> str:
    """Return an annular sector as an SVG path. Angles are in degrees."""
    forward_angles = [
        theta_start + (theta_end - theta_start) * i / (n_pts - 1)
        for i in range(n_pts)
    ]
    reverse_angles = forward_angles[::-1]

    def point(angle, radius):
        radians = math.radians(angle)
        return radius * math.cos(radians), radius * math.sin(radians)

    outer_points = [point(angle, r_outer) for angle in forward_angles]
    inner_points = [point(angle, r_inner) for angle in reverse_angles]
    all_points = outer_points + inner_points

    path = f"M {all_points[0][0]:.5f},{all_points[0][1]:.5f} "
    for x, y in all_points[1:]:
        path += f"L {x:.5f},{y:.5f} "
    return path + "Z"


def _label_pos(theta_mid: float, radius: float) -> tuple[float, float]:
    """Convert polar coordinates to paper coordinates."""
    radians = math.radians(theta_mid)
    x = math.cos(radians) * radius
    y = math.sin(radians) * radius
    return 0.5 + x * 0.45, 0.5 + y * 0.45


def build_circular_barplot(
    df: pd.DataFrame,
    ship_name: str,
    show_clients: list[str],
    mode: str = "manifested",
) -> go.Figure:
    """
    Build a circular bar chart with one angular sector per client.

    mode="manifested": inner ring displays removed cargo.
    mode="left": inner ring displays cargo left on port.
    """
    if df.empty:
        return _empty_fig("No manifest data for this ship")

    plot_df = (
        df[df["client"].isin(show_clients)]
        if show_clients
        else df.copy()
    )

    if plot_df.empty:
        return _empty_fig("No data for selected clients")

    agg = plot_df.groupby("client", as_index=False).agg(
        manifest_qty=("manifest_qty", "sum"),
        manifest_tons=("manifest_tons", "sum"),
        landed_qty=("landed_qty", "sum"),
        removed_qty=("removed_qty", "sum"),
        left_qty=("left_qty", "sum"),
        n_bls=("bl_number", "nunique"),
    )

    agg = agg[agg["manifest_qty"] > 0].reset_index(drop=True)

    if agg.empty:
        return _empty_fig("All selected clients have zero manifested qty")

    client_colors = assign_client_colors(agg["client"].tolist())
    total_manifest = agg["manifest_qty"].sum()

    # Concentric ring radii.
    R_CENTRE_MAX = 0.10
    R_IN_INNER = 0.12
    R_IN_OUTER = 0.38
    R_MID_INNER = 0.42
    R_MID_OUTER = 0.68
    R_OUT_INNER = 0.72
    R_OUT_OUTER = 0.98

    GAP_DEG = 1.2
    START_DEG = 90.0

    # Compute one angular sector per client.
    sectors = []
    total_span = 360.0 - GAP_DEG * len(agg)
    cumulative_span = 0.0

    for _, row in agg.iterrows():
        share = row["manifest_qty"] / total_manifest
        span = share * total_span
        theta_start = START_DEG - cumulative_span
        theta_end = START_DEG - cumulative_span - span

        sectors.append({
            "client": row["client"],
            "color": client_colors[row["client"]],
            "t_start": theta_start,
            "t_end": theta_end,
            "t_mid": (theta_start + theta_end) / 2,
            "manifest": row["manifest_qty"],
            "tons": row["manifest_tons"],
            "landed": row["landed_qty"],
            "removed": row["removed_qty"],
            "left": row["left_qty"],
            "n_bls": row["n_bls"],
            "l_pct": (
                round(row["landed_qty"] / row["manifest_qty"] * 100, 1)
                if row["manifest_qty"]
                else 0
            ),
            "rem_pct": (
                round(row["removed_qty"] / row["manifest_qty"] * 100, 1)
                if row["manifest_qty"]
                else 0
            ),
            "lft_pct": (
                round(row["left_qty"] / row["manifest_qty"] * 100, 1)
                if row["manifest_qty"]
                else 0
            ),
        })

        cumulative_span += span + GAP_DEG

    fig = go.Figure()
    shapes = []
    hover_x = []
    hover_y = []
    hover_text = []
    hover_colors = []

    for sector in sectors:
        color = sector["color"]
        theta_start = sector["t_start"]
        theta_end = sector["t_end"]
        theta_mid = sector["t_mid"]

        manifest = sector["manifest"]
        landed = sector["landed"]
        removed = sector["removed"]
        left = sector["left"]

        # Manifest ring.
        shapes.append(dict(
            type="path",
            path=_bar_path(
                theta_end,
                theta_start,
                R_OUT_INNER,
                R_OUT_OUTER,
            ),
            fillcolor=hex_to_rgba(color, 0.18),
            line=dict(color=hex_to_rgba(color, 0.40), width=1),
            xref="x",
            yref="y",
        ))
        shapes.append(dict(
            type="path",
            path=_bar_path(
                theta_end,
                theta_start,
                R_OUT_INNER,
                R_OUT_OUTER,
            ),
            fillcolor=hex_to_rgba(color, 0.85),
            line=dict(color=color, width=1.5),
            xref="x",
            yref="y",
        ))

        # Landed ring background.
        shapes.append(dict(
            type="path",
            path=_bar_path(
                theta_end,
                theta_start,
                R_MID_INNER,
                R_MID_OUTER,
            ),
            fillcolor=hex_to_rgba(color, 0.12),
            line=dict(color="rgba(0,0,0,0)", width=0),
            xref="x",
            yref="y",
        ))

        # Landed fill.
        if landed > 0 and manifest > 0:
            span_total = theta_start - theta_end
            landed_ratio = min(max(landed / manifest, 0), 1)
            landed_end = theta_start - span_total * landed_ratio

            shapes.append(dict(
                type="path",
                path=_bar_path(
                    landed_end,
                    theta_start,
                    R_MID_INNER,
                    R_MID_OUTER,
                ),
                fillcolor=hex_to_rgba(color, 0.80),
                line=dict(color=color, width=1),
                xref="x",
                yref="y",
            ))

        # Inner ring background.
        shapes.append(dict(
            type="path",
            path=_bar_path(
                theta_end,
                theta_start,
                R_IN_INNER,
                R_IN_OUTER,
            ),
            fillcolor=hex_to_rgba(color, 0.08),
            line=dict(color="rgba(0,0,0,0)", width=0),
            xref="x",
            yref="y",
        ))

        inner_value = removed if mode == "manifested" else left

        # Inner ring fill.
        if inner_value > 0 and manifest > 0:
            span_total = theta_start - theta_end
            inner_ratio = min(max(inner_value / manifest, 0), 1)
            inner_end = theta_start - span_total * inner_ratio
            inner_color = "#FF922B" if mode == "manifested" else "#00C9FF"

            shapes.append(dict(
                type="path",
                path=_bar_path(
                    inner_end,
                    theta_start,
                    R_IN_INNER,
                    R_IN_OUTER,
                ),
                fillcolor=hex_to_rgba(inner_color, 0.90),
                line=dict(color=inner_color, width=1),
                xref="x",
                yref="y",
            ))

        # Hover point.
        hover_radius = (R_MID_INNER + R_MID_OUTER) / 2
        hover_x.append(math.cos(math.radians(theta_mid)) * hover_radius)
        hover_y.append(math.sin(math.radians(theta_mid)) * hover_radius)
        hover_colors.append(color)

        if mode == "manifested":
            hover_label = (
                f"<b>{escape(str(sector['client']))}</b><br>"
                f"━━━━━━━━━━━━━━━━━<br>"
                f"📦 Manifest: <b>{manifest:,.0f}</b> colis "
                f"({sector['tons']:,.1f} T)<br>"
                f"BLs: {sector['n_bls']}<br>"
                f"━━━━━━━━━━━━━━━━━<br>"
                f"✅ Landed: <b>{landed:,.0f}</b> "
                f"({sector['l_pct']}%)<br>"
                f"🚛 Removed: <b>{removed:,.0f}</b> "
                f"({sector['rem_pct']}%)<br>"
                f"⏳ Not landed: "
                f"<b>{max(0, manifest - landed):,.0f}</b>"
            )
        else:
            hover_label = (
                f"<b>{escape(str(sector['client']))}</b><br>"
                f"━━━━━━━━━━━━━━━━━<br>"
                f"📦 Manifest: <b>{manifest:,.0f}</b> colis<br>"
                f"BLs: {sector['n_bls']}<br>"
                f"━━━━━━━━━━━━━━━━━<br>"
                f"✅ Landed: <b>{landed:,.0f}</b> "
                f"({sector['l_pct']}%)<br>"
                f"🏗️ On Port: <b>{left:,.0f}</b> "
                f"({sector['lft_pct']}%)<br>"
                f"🚛 Removed: <b>{removed:,.0f}</b> "
                f"({sector['rem_pct']}%)"
            )

        hover_text.append(hover_label)

        # Client label.
        label_radius = R_OUT_OUTER + 0.07
        label_x = math.cos(math.radians(theta_mid)) * label_radius
        label_y = math.sin(math.radians(theta_mid)) * label_radius

        client_name = str(sector["client"])
        short_name = (
            client_name[:10] + "…"
            if len(client_name) > 10
            else client_name
        )
        share_pct = round(manifest / total_manifest * 100, 1)

        angle_text = theta_mid
        if -180 <= angle_text < -90 or 90 < angle_text <= 180:
            angle_text += 180

        if share_pct >= 1.5:
            fig.add_annotation(
                x=label_x,
                y=label_y,
                xref="x",
                yref="y",
                text=(
                    f"<b>{escape(short_name)}</b><br>"
                    f"<span style='color:#888;font-size:9px'>"
                    f"{share_pct}%</span>"
                ),
                showarrow=False,
                font=dict(size=9, color=color, family="Inter"),
                align="center",
                textangle=-angle_text,
            )

    # Invisible scatter points used for hover.
    fig.add_trace(go.Scatter(
        x=hover_x,
        y=hover_y,
        mode="markers",
        marker=dict(
            size=22,
            color=hover_colors,
            opacity=0.0,
            line=dict(width=0),
        ),
        hovertemplate="%{customdata}<extra></extra>",
        customdata=hover_text,
        showlegend=False,
    ))

    fig.update_layout(shapes=shapes)

    total_landed = agg["landed_qty"].sum()
    total_manifest = agg["manifest_qty"].sum()
    total_removed = agg["removed_qty"].sum()
    total_left = agg["left_qty"].sum()
    total_tons = agg["manifest_tons"].sum()

    # Centre disc.
    fig.add_shape(
        type="circle",
        x0=-R_CENTRE_MAX,
        y0=-R_CENTRE_MAX,
        x1=R_CENTRE_MAX,
        y1=R_CENTRE_MAX,
        fillcolor="#0d1117",
        line=dict(color="#FFD700", width=1.5),
        xref="x",
        yref="y",
    )

    if mode == "manifested":
        landed_pct = (
            round(total_landed / total_manifest * 100, 1)
            if total_manifest
            else 0
        )
        centre_lines = [
            (f"{landed_pct}%", "#51CF66", 16, True),
            ("Landed", "#888888", 9, False),
            (f"{total_landed:,.0f} colis", "#AAAAAA", 9, False),
            (f"{total_tons:,.0f} T", "#666666", 8, False),
        ]
    else:
        left_pct = (
            round(total_left / total_manifest * 100, 1)
            if total_manifest
            else 0
        )
        centre_lines = [
            (f"{left_pct}%", "#00C9FF", 16, True),
            ("On Port", "#888888", 9, False),
            (f"{total_left:,.0f} colis", "#AAAAAA", 9, False),
            (f"{total_removed:,.0f} removed", "#FF922B", 8, False),
        ]

    y_offsets = [0.055, 0.015, -0.025, -0.060]

    for (label, color, size, bold), y_offset in zip(
        centre_lines,
        y_offsets,
    ):
        fig.add_annotation(
            x=0,
            y=y_offset,
            xref="x",
            yref="y",
            text=f"<b>{label}</b>" if bold else label,
            showarrow=False,
            font=dict(size=size, color=color, family="Inter"),
            align="center",
        )

    # Ring labels.
    label_angle = START_DEG + 8
    ring_labels = [
        (
            (R_IN_INNER + R_IN_OUTER) / 2,
            "Removed" if mode == "manifested" else "Left",
            "#FF922B" if mode == "manifested" else "#00C9FF",
        ),
        (
            (R_MID_INNER + R_MID_OUTER) / 2,
            "Landed",
            "#51CF66",
        ),
        (
            (R_OUT_INNER + R_OUT_OUTER) / 2,
            "Manifest",
            "#FFD700",
        ),
    ]

    for radius, label, color in ring_labels:
        x = math.cos(math.radians(label_angle)) * radius
        y = math.sin(math.radians(label_angle)) * radius

        fig.add_annotation(
            x=x,
            y=y,
            xref="x",
            yref="y",
            text=f"<b>{label}</b>",
            showarrow=False,
            font=dict(size=8, color=color, family="Inter"),
            bgcolor=hex_to_rgba("#0d1117", 0.7),
            borderpad=2,
            align="center",
        )

    if mode == "manifested":
        legend_items = [
            ("█ Manifest (outer)", "#FFD700"),
            ("█ Landed (middle)", "#51CF66"),
            ("█ Removed (inner)", "#FF922B"),
            ("░ Not yet landed", "#444444"),
        ]
    else:
        legend_items = [
            ("█ Manifest (outer)", "#FFD700"),
            ("█ Landed (middle)", "#51CF66"),
            ("█ On Port (inner)", "#00C9FF"),
            ("░ Not landed", "#444444"),
        ]

    for i, (label, color) in enumerate(legend_items):
        fig.add_annotation(
            x=1.18,
            y=0.92 - i * 0.09,
            xref="paper",
            yref="paper",
            text=f"<span style='color:{color}'>{label}</span>",
            showarrow=False,
            font=dict(size=11, color=color, family="Inter"),
            xanchor="left",
            align="left",
        )

    pad = 1.25
    title_suffix = (
        f" <span style='color:#888;font-size:13px'>"
        f"({len(show_clients)} clients)</span>"
        if show_clients
        else ""
    )

    safe_ship_name = escape(str(ship_name))
    if mode == "manifested":
        title = (
            f"📦 <b>{safe_ship_name}</b> — Manifested vs Landed"
            f"{title_suffix}"
        )
    else:
        title = f"🏗️ <b>{safe_ship_name}</b> — Left on Port{title_suffix}"

    fig.update_layout(
        title=dict(
            text=title,
            font=dict(color="#FFD700", size=18, family="Inter"),
            x=0.5,
            xanchor="center",
        ),
        xaxis=dict(
            visible=False,
            range=[-pad, pad * 1.45],
            scaleanchor="y",
        ),
        yaxis=dict(
            visible=False,
            range=[-pad, pad],
        ),
        paper_bgcolor="#0d1117",
        plot_bgcolor="#0d1117",
        font=dict(color="white", family="Inter"),
        margin=dict(t=80, b=20, l=20, r=180),
        height=700,
        hovermode="closest",
    )

    return fig


# ============================================================
# EMPTY FIGURE
# ============================================================

def _empty_fig(message: str) -> go.Figure:
    fig = go.Figure()
    fig.add_annotation(
        text=message,
        x=0.5,
        y=0.5,
        showarrow=False,
        font=dict(color="#888", size=16, family="Inter"),
    )
    fig.update_layout(
        paper_bgcolor="#0d1117",
        height=520,
        font=dict(color="white", family="Inter"),
    )
    return fig


# ============================================================
# KPI CARDS
# ============================================================

def _kpi_card(label: str, value: str, sub: str, color: str) -> str:
    return f"""
    <div style="
        background:linear-gradient(145deg,#1a1a2e,#1e2a3e);
        border:1px solid #2a3a4e;
        border-top:3px solid {color};
        border-radius:10px;
        padding:12px 14px;
        text-align:center;
        margin-bottom:7px;
    ">
        <div style="font-size:1.4rem;font-weight:700;
                    color:{color};font-family:Inter,sans-serif;
                    line-height:1.15;">{value}</div>
        <div style="font-size:0.71rem;color:#888;margin-top:3px;">
            {label}
        </div>
        <div style="font-size:0.67rem;color:#555;margin-top:2px;">
            {sub}
        </div>
    </div>
    """


def render_kpi_column(df: pd.DataFrame):
    if df.empty:
        return

    total_manifest = df["manifest_qty"].sum()
    total_tons = df["manifest_tons"].sum()
    total_landed = df["landed_qty"].sum()
    total_removed = df["removed_qty"].sum()
    total_left = df["left_qty"].sum()
    num_clients = df["client"].nunique()
    num_bls = df["bl_number"].nunique()

    landed_pct = (
        round(total_landed / total_manifest * 100, 1)
        if total_manifest
        else 0
    )
    left_pct = (
        round(total_left / total_manifest * 100, 1)
        if total_manifest
        else 0
    )

    cards = [
        ("Manifested", f"{total_manifest:,.0f}", "colis total", "#FFD700"),
        ("Weight", f"{total_tons:,.1f}", "tons", "#FFA94D"),
        ("Landed", f"{total_landed:,.0f}", f"{landed_pct}% of manifest", "#51CF66"),
        ("Removed", f"{total_removed:,.0f}", "taken from port", "#FF922B"),
        ("Left on Port", f"{total_left:,.0f}", f"{left_pct}% remains", "#00C9FF"),
        ("Clients", str(num_clients), "consignees", "#CC5DE8"),
        ("Bills of Lading", str(num_bls), "total BLs", "#F06595"),
    ]

    for label, value, sub, color in cards:
        st.markdown(
            _kpi_card(label, value, sub, color),
            unsafe_allow_html=True,
        )


def render_client_kpi(
    df: pd.DataFrame,
    selected_clients: list[str],
):
    client_df = (
        df[df["client"].isin(selected_clients)]
        if selected_clients
        else df
    )

    if client_df.empty:
        return

    total_manifest = client_df["manifest_qty"].sum()
    total_tons = client_df["manifest_tons"].sum()
    total_landed = client_df["landed_qty"].sum()
    total_removed = client_df["removed_qty"].sum()
    total_left = client_df["left_qty"].sum()

    landed_pct = (
        round(total_landed / total_manifest * 100, 1)
        if total_manifest
        else 0
    )

    cards = [
        ("BLs", str(client_df["bl_number"].nunique()), "filtered BLs", "#F06595"),
        ("Manifested", f"{total_manifest:,.0f}", "colis", "#FFD700"),
        ("Weight", f"{total_tons:,.1f}", "tons", "#FFA94D"),
        ("Landed", f"{total_landed:,.0f}", f"{landed_pct}%", "#51CF66"),
        ("Removed", f"{total_removed:,.0f}", "from port", "#FF922B"),
        ("Left on Port", f"{total_left:,.0f}", "still here", "#00C9FF"),
    ]

    for label, value, sub, color in cards:
        st.markdown(
            _kpi_card(label, value, sub, color),
            unsafe_allow_html=True,
        )


# ============================================================
# SHIP BANNER
# ============================================================

def render_ship_banner(df: pd.DataFrame):
    if df.empty:
        return

    row = df.iloc[0]

    ship_name = escape(_display_value(row.get(COL_NAVIRE)))
    escale = escape(_display_value(row.get(COL_ESCALE)))
    manifest_date = escape(_display_value(row.get(COL_DATE)))
    cargo_type = _display_value(row.get(COL_CARGO_TYPE), default="-")
    cargo_color = _cargo_color(cargo_type)

    st.markdown(
        f"""
        <div style="
            background:linear-gradient(135deg,#1a1a2e 0%,#0f2a40 100%);
            border:1px solid #2a3a4e;
            border-left:5px solid #FFD700;
            border-radius:12px;
            padding:1rem 1.8rem;
            margin-bottom:1rem;
            display:flex;
            flex-wrap:wrap;
            gap:2rem;
            align-items:center;
        ">
            <div>
                <div style="font-size:1.6rem;font-weight:700;
                            color:#FFD700;font-family:Inter,sans-serif;">
                    🚢 {ship_name}
                </div>
                <span style="background:{cargo_color}22;color:{cargo_color};
                             padding:2px 12px;border-radius:10px;
                             font-size:0.78rem;font-weight:600;
                             border:1px solid {cargo_color}55;
                             margin-top:6px;display:inline-block;">
                    {escape(cargo_type.upper())}
                </span>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:2.5rem;
                        flex:1;justify-content:flex-end;color:#aaa;">
                <div>
                    <span style="color:#555;font-size:0.72rem;">ESCALE</span>
                    <br>
                    <b style="color:white;font-size:0.95rem;">{escale}</b>
                </div>
                <div>
                    <span style="color:#555;font-size:0.72rem;">
                        DATE MANIFESTE
                    </span>
                    <br>
                    <b style="color:white;font-size:0.95rem;">
                        {manifest_date}
                    </b>
                </div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


# ============================================================
# REMOVAL HISTORY
# ============================================================

def render_removal_history(
    ship_key: str,
    target: str | None = None,
):
    removals = load_removals(
        ship_key=ship_key,
        record_type="removal",
        target=target,
    )

    st.markdown(
        """
        <div style="color:#FFD700;font-weight:700;font-size:1rem;
                    border-bottom:1px solid #333;
                    padding-bottom:6px;margin:20px 0 10px 0;">
            📋 Removal History
        </div>
        """,
        unsafe_allow_html=True,
    )

    if not removals:
        st.markdown(
            """
            <div style="color:#555;text-align:center;padding:1.5rem;
                        border:1px dashed #333;border-radius:8px;
                        font-size:0.88rem;">
                No removals recorded for this ship yet.
            </div>
            """,
            unsafe_allow_html=True,
        )
        return

    df_removals = pd.DataFrame(removals)

    wanted_columns = [
        "date",
        "client",
        "bl_number",
        "qty",
        "reference",
        "created",
    ]
    present_columns = [
        column
        for column in wanted_columns
        if column in df_removals.columns
    ]

    df_removals = df_removals[present_columns].sort_values(
        "date",
        ascending=False,
    )
    df_removals.columns = [
        column.replace("_", " ").title()
        for column in df_removals.columns
    ]

    styled_df = (
        df_removals.style
        .set_properties(**{
            "background-color": "#0d1117",
            "color": "white",
            "border-color": "#1e2a3e",
            "font-size": "0.84rem",
        })
        .apply(
            lambda column: [
                "background-color:#12192a"
                if i % 2 == 0
                else "background-color:#0d1117"
                for i in range(len(column))
            ],
            axis=0,
        )
        .format({"Qty": "{:,.0f}"})
    )

    st.dataframe(
        styled_df,
        use_container_width=True,
        hide_index=True,
        height=240,
    )

    with st.expander("🗑️ Delete a removal record"):
        delete_options = {
            (
                f"{record['date']} | {record['client']} | "
                f"BL {record['bl_number']} | {record['qty']}"
            ): record["id"]
            for record in removals
        }

        chosen = st.selectbox(
            "Select record",
            list(delete_options.keys()),
            key=f"del_rem_{ship_key}",
        )

        if st.button(
            "🗑️ Confirm Delete",
            key=f"del_btn_{ship_key}",
            type="secondary",
        ):
            delete_removal(
                delete_options[chosen],
                target=target,
            )
            st.success("Deleted.")
            st.rerun()


# ============================================================
# LANDED / REMOVAL FORMS
# ============================================================

def render_forms(
    ship_key: str,
    df_summary: pd.DataFrame,
    target: str | None = None,
):
    if df_summary.empty:
        return

    with st.expander("✏️ Record Landed Qty / Port Removal", expanded=False):
        landed_tab, removal_tab = st.tabs([
            "📥 Update Landed Qty",
            "➖ Record Removal",
        ])

        clients = sorted(df_summary["client"].unique().tolist())

        with landed_tab:
            col1, col2 = st.columns(2)

            client = col1.selectbox(
                "Client",
                clients,
                key=f"lnd_cli_{ship_key}",
            )

            bls = sorted(
                df_summary[
                    df_summary["client"] == client
                ]["bl_number"].unique()
            )

            bl_number = col2.selectbox(
                "BL",
                bls,
                key=f"lnd_bl_{ship_key}",
            )

            col3, col4, col5 = st.columns(3)

            qty = col3.number_input(
                "Qty Landed (colis)",
                min_value=0.0,
                step=1.0,
                key=f"lnd_qty_{ship_key}",
            )
            landed_date = col4.date_input(
                "Date",
                value=date.today(),
                key=f"lnd_date_{ship_key}",
            )
            reference = col5.text_input(
                "Reference",
                key=f"lnd_ref_{ship_key}",
            )

            if st.button(
                "💾 Save Landed",
                type="primary",
                use_container_width=True,
                key=f"lnd_save_{ship_key}",
            ):
                if qty <= 0:
                    st.error("Quantity must be > 0")
                else:
                    save_removal(
                        {
                            "id": f"lnd_{uuid4().hex}",
                            "ship_key": ship_key,
                            "record_type": "landed",
                            "client": client,
                            "bl_number": bl_number,
                            "qty": qty,
                            "date": landed_date,
                            "reference": reference.strip(),
                            "created": datetime.now(),
                        },
                        target=target,
                    )
                    st.success(
                        f"✅ {qty:,.0f} colis landed for BL {bl_number}"
                    )
                    st.rerun()

        with removal_tab:
            col1, col2 = st.columns(2)

            removal_client = col1.selectbox(
                "Client",
                clients,
                key=f"rem_cli_{ship_key}",
            )

            removal_bls = sorted(
                df_summary[
                    df_summary["client"] == removal_client
                ]["bl_number"].unique()
            )

            removal_bl = col2.selectbox(
                "BL",
                removal_bls,
                key=f"rem_bl_{ship_key}",
            )

            col3, col4, col5 = st.columns(3)

            removal_qty = col3.number_input(
                "Qty Removed (colis)",
                min_value=0.0,
                step=1.0,
                key=f"rem_qty_{ship_key}",
            )
            removal_date = col4.date_input(
                "Date",
                value=date.today(),
                key=f"rem_date_{ship_key}",
            )
            removal_reference = col5.text_input(
                "Reference",
                key=f"rem_ref_{ship_key}",
            )

            if st.button(
                "💾 Save Removal",
                type="primary",
                use_container_width=True,
                key=f"rem_save_{ship_key}",
            ):
                if removal_qty <= 0:
                    st.error("Quantity must be > 0")
                else:
                    save_removal(
                        {
                            "id": f"rem_{uuid4().hex}",
                            "ship_key": ship_key,
                            "record_type": "removal",
                            "client": removal_client,
                            "bl_number": removal_bl,
                            "qty": removal_qty,
                            "date": removal_date,
                            "reference": removal_reference.strip(),
                            "created": datetime.now(),
                        },
                        target=target,
                    )
                    st.success(
                        f"✅ {removal_qty:,.0f} removed for BL {removal_bl}"
                    )
                    st.rerun()


# ============================================================
# MAIN ENTRY POINT
# ============================================================

def _vessel_label(vessel: dict) -> str:
    parts = [str(vessel["name"])]

    escale = _normalise_nullable_text(vessel.get("escale"))
    if escale:
        parts.append(f"Escale {escale}")

    imo = _normalise_nullable_text(vessel.get("imo"))
    if imo:
        parts.append(f"IMO {imo}")

    parts.append(f"{vessel.get('line_count', 0)} lines")
    return " · ".join(parts)


def manifest_tracker(target: str | None = None):
    """
    Render the manifest tracker using manifest rows already stored in the DB.

    `target=None` uses DB_TARGET from the environment.
    Pass target="local" or target="supabase" to choose explicitly.
    """
    st.markdown(
        """
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap');
        div[data-testid="stTabs"] button {
            color:#ccc !important;
            font-weight:600;
            font-family:Inter,sans-serif;
        }
        div[data-testid="stTabs"] button[aria-selected="true"] {
            color:#FFD700 !important;
            border-bottom:3px solid #FFD700 !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    st.markdown(
        """
        <div style="margin-bottom:1rem;">
            <h2 style="color:#FFD700;font-family:Inter,sans-serif;margin:0;">
                📦 Ship Manifest Tracker
            </h2>
            <p style="color:#888;font-size:0.85rem;margin:4px 0 0 0;">
                Manifested · Landed · Port removals — per ship & Bill of Lading
            </p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    try:
        active_target = resolve_target(target)
        vessels = list_vessels(target=active_target)
    except Exception as exc:
        st.error(f"Could not load vessels from the database: {exc}")
        return

    # A vessel without manifest lines cannot be charted.
    vessels = [
        vessel
        for vessel in vessels
        if int(vessel.get("line_count") or 0) > 0
    ]

    if not vessels:
        st.info(
            "No manifest records found in the selected database. "
            "Import a manifest before opening the tracker."
        )
        return

    vessel_by_id = {vessel["id"]: vessel for vessel in vessels}
    vessel_ids = list(vessel_by_id)
    vessel_labels = {
        vessel_id: _vessel_label(vessel)
        for vessel_id, vessel in vessel_by_id.items()
    }

    with st.sidebar:
        st.markdown(
            """
            <div style="color:#FFD700;font-weight:700;font-size:0.88rem;
                        letter-spacing:0.5px;margin:6px 0 4px 0;">
                📦 MANIFEST TRACKER
            </div>
            """,
            unsafe_allow_html=True,
        )

        st.caption(f"Database: {active_target}")

        if st.session_state.get("manifest_vessel_select") not in vessel_ids:
            st.session_state["manifest_vessel_select"] = vessel_ids[0]

        selected_vessel_id = st.selectbox(
            "Vessel",
            options=vessel_ids,
            format_func=lambda vessel_id: vessel_labels[vessel_id],
            key="manifest_vessel_select",
            label_visibility="collapsed",
        )

        vessel = vessel_by_id[selected_vessel_id]

        try:
            df_raw = _load_vessel_manifest(
                vessel,
                target=active_target,
            )
        except Exception as exc:
            st.error(f"Could not load this vessel's manifest: {exc}")
            return

        if df_raw.empty:
            st.warning("No manifest lines found for this vessel.")
            return

        # Removals are keyed by vessel ID so separate vessel calls do not
        # share landed/removal totals.
        ship_key = f"vessel:{vessel['id']}"

        df_summary = get_bl_summary(
            df_raw,
            ship_key,
            target=active_target,
        )

        if df_summary.empty:
            st.warning("No usable Bill of Lading rows found for this vessel.")
            return

        all_clients = sorted(df_summary["client"].unique().tolist())

        st.markdown(
            """
            <div style="color:#FFD700;font-weight:700;font-size:0.88rem;
                        letter-spacing:0.5px;margin:10px 0 2px 0;">
                🔍 CLIENT FILTER
            </div>
            <div style="color:#555;font-size:0.74rem;margin-bottom:6px;">
                Deselect to hide clients from the chart
            </div>
            """,
            unsafe_allow_html=True,
        )

        selected_clients = st.multiselect(
            "Clients",
            options=all_clients,
            default=all_clients,
            key=f"manifest_client_multisel_{selected_vessel_id}",
            label_visibility="collapsed",
        )

        st.divider()

        if selected_clients and len(selected_clients) < len(all_clients):
            render_client_kpi(df_summary, selected_clients)
        else:
            render_kpi_column(df_summary)

    ship_name = str(vessel["name"])
    render_ship_banner(df_raw)

    # An empty selection means show all clients, matching the original UI.
    show_clients = selected_clients if selected_clients else all_clients

    client_colors = assign_client_colors(all_clients)
    legend_html = (
        "<div style='display:flex;flex-wrap:wrap;"
        "gap:7px;margin-bottom:12px;'>"
    )

    for client in all_clients:
        color = client_colors[client]
        opacity = "1" if client in show_clients else "0.2"
        legend_html += (
            f"<span style='background:{color};color:#000;opacity:{opacity};"
            f"padding:3px 11px;border-radius:12px;"
            f"font-size:0.76rem;font-weight:600;'>"
            f"{escape(str(client))}</span>"
        )

    legend_html += "</div>"
    st.markdown(legend_html, unsafe_allow_html=True)

    tab1, tab2 = st.tabs([
        "📊  Manifested vs Landed",
        "🏗️  Left on Port",
    ])

    with tab1:
        chart_col, kpi_col = st.columns([5, 1], gap="medium")

        with kpi_col:
            st.markdown("<br><br><br>", unsafe_allow_html=True)

            if selected_clients and len(selected_clients) < len(all_clients):
                render_client_kpi(df_summary, selected_clients)
            else:
                render_kpi_column(df_summary)

        with chart_col:
            fig = build_circular_barplot(
                df_summary,
                ship_name,
                show_clients,
                mode="manifested",
            )
            st.plotly_chart(
                fig,
                use_container_width=True,
                config={"displayModeBar": False},
            )

    with tab2:
        chart_col, kpi_col = st.columns([5, 1], gap="medium")

        with kpi_col:
            st.markdown("<br><br><br>", unsafe_allow_html=True)

            if selected_clients and len(selected_clients) < len(all_clients):
                render_client_kpi(df_summary, selected_clients)
            else:
                render_kpi_column(df_summary)

        with chart_col:
            fig = build_circular_barplot(
                df_summary,
                ship_name,
                show_clients,
                mode="left",
            )
            st.plotly_chart(
                fig,
                use_container_width=True,
                config={"displayModeBar": False},
            )

        st.markdown(
            "<hr style='border-color:#1e2a3e;margin:16px 0'>",
            unsafe_allow_html=True,
        )

        render_forms(
            ship_key,
            df_summary,
            target=active_target,
        )
        render_removal_history(
            ship_key,
            target=active_target,
        )